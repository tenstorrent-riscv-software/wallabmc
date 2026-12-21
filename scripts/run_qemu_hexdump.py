#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_qemu_hexdump.py [--stress SECONDS] [--seed N] ZEPHYR.ELF

Tests the hexdump shell command of the firmware itself, on QEMU: the
dumps of the SD card and of the boot flash, and "hexdump write" to both.

It wants a qemu_cortex_m3 image built with sim/test-devices, which puts
a test disk between the SD slot and the RAM disk that stands in for the
card, and a test flash in front of the simulated boot flash.
boards/qemu_cortex_m3.md has the build line. That disk is a card of
8 GiB whose first two sectors and last two are the RAM disk's four, and
its "testsd" shell command makes a read or a write slow, a read wrong,
or a read or a write fail. "testnor" makes a read or a write of the
flash slow, or makes one fail.

The script does not take the BMC's word for what a device holds. The RAM
disk and the simulated flash are arrays in the machine's memory: the
script finds them in the ELF file, has QEMU save those bytes, and
compares them with every dump and after every write.

The fixed checks take about four minutes. For each device: dumps and
writes at both of its ends, inside a sector and across two, their limits
and refusals, a job or a host that has the device, reads and writes that
fail, a device that stalls for longer than the command waits, an abort
under a dump and under a write, and a telnet client that hangs up during
a dump. For the card also lines that do not hold the bytes they
announce, lines pasted in one go, and a read that comes back wrong. For
the flash also writes that need an erase, and one that fails after its
erase.

With --stress the UART and the telnet shell then type random dumps and
writes at once for that many seconds, beside probes, holds and host power
changes. Each shell writes to bytes of its own, so it knows what its
dumps must show, and at the end both devices are compared. --seed starts
each shell's random choices as an earlier run did.

It needs qemu-system-arm, and takes a free port of this computer by
itself for the BMC's telnet shell.
"""
import argparse
import json
import os
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

SECTOR = 512
DUMP_MAX = 256
WRITE_MAX = 128
LINE_MAX = 319              # CONFIG_SHELL_CMD_BUFF_SIZE - 1
PEEK_S = 30                 # SD_PEEK_S, NOR_PEEK_S: how long a command waits
STALL_MS = 36000            # a read that outlasts it

ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")
IAC = re.compile(rb"\xff[\xfb-\xfe].", re.S)
# A log message, or the shell saying that it dropped some
LOG = re.compile(r"^(\[\d\d:\d\d:\d\d\.\d{3},\d{3}\] <\w+> |--- \d+ messages dropped ---$)")
HEXLINE = re.compile(r"^(0x[0-9a-f]{8,16}): ((?:[0-9a-f]{2} +)+)\|.*\|$")
# Why a job cannot start: the texts of sd_start_error() in src/sd.c, and
# of nor_start_error()
REFUSALS = ("a job is already running", "host is not off",
            "host power operation in progress")

fails = []
checks = [0]
logs = {}           # errors and warnings that the BMC logged: how often at each shell
lock = threading.Lock()


def check(what, cond, detail=""):
    checks[0] += 1
    print("%s %s" % ("ok  " if cond else "FAIL", what), flush=True)
    if not cond:
        fails.append(what)
        if detail:
            print("     %s" % str(detail)[-900:], flush=True)


def note(counts, what):
    with lock:
        counts[what] = counts.get(what, 0) + 1


def symbol(elf_path, name):
    """The address and the size of a symbol of the image, from the .symtab
    of its ELF file: one of 32 bits with little-endian fields, as an image
    for a Cortex-M is"""
    with open(elf_path, "rb") as f:
        elf = f.read()
    if elf[:6] != b"\x7fELF\x01\x01":
        sys.exit("%s: not a little-endian ELF32 file" % elf_path)
    shoff, = struct.unpack_from("<I", elf, 32)
    shentsize, shnum = struct.unpack_from("<HH", elf, 46)
    sections = [struct.unpack_from("<10I", elf, shoff + i * shentsize) for i in range(shnum)]
    for _, kind, _, _, offset, size, link, _, _, entsize in sections:
        if kind != 2:   # SHT_SYMTAB
            continue
        strings = sections[link][4]     # sh_offset of its string table
        for at in range(offset, offset + size, entsize):
            st_name, st_value, st_size = struct.unpack_from("<3I", elf, at)
            start = strings + st_name
            if elf[start:elf.index(b"\0", start)] == name.encode():
                return st_value, st_size
    sys.exit("%s: no symbol %s: is this the image with sim/test-devices?" % (elf_path, name))


class Device:
    """A device that the command reads and writes. Its bytes are an array
    in the machine's memory."""

    def held(self, mem, off, n):
        """The n bytes at off of a device whose array holds mem"""
        out = bytearray(n)      # zeros, where the array has no bytes
        for i in range(n):
            at = self.at(off + i)
            if at is not None:
                out[i] = mem[at]
        return bytes(out)

    def at(self, off):
        """Where in the array the byte at off is, or None"""
        base = 0
        for start, length in self.areas:
            if start <= off < start + length:
                return base + off - start
            base += length
        return None


class Card(Device):
    """The SD card of the test image: the test disk of sim/test-devices,
    in front of the RAM disk. Its first two sectors are the RAM disk's
    first two, and its last two the RAM disk's last two. The sectors
    between them read as zeros and fail a write."""
    name = "sd"                 # in "hexdump sd"
    what = "card"               # in "beyond the end of the card"
    label = "ramdisk"           # in the BMC's log
    knob = "testsd"             # the shell command of its faults
    array = "disk_buf_0"        # the RAM disk, an array of Zephyr's driver
    # gap-sectors of sim/test-devices/hexdump.overlay, in bytes
    gap = 0x1000000 * SECTOR
    # Where its bytes are that the array holds: (offset, length), in the
    # array's order
    areas = ((0, 2 * SECTOR), (gap + 2 * SECTOR, 2 * SECTOR))
    size = gap + 4 * SECTOR
    # Two places where one of these sectors ends and the next begins
    edges = (SECTOR, gap + 3 * SECTOR)


class Flash(Device):
    """The boot flash of the test image: the test flash of
    sim/test-devices, in front of Zephyr's simulated flash of four
    sectors."""
    name = "nor"
    what = "flash"
    label = "simflash"
    knob = "testnor"
    array = "mock_flash_0"
    areas = ((0, 4 * SECTOR),)
    size = 4 * SECTOR
    edges = (SECTOR, 3 * SECTOR)


class Shell:
    """A shell of the BMC: type a command, get what it printed."""

    def __init__(self, name, prompt, newline):
        self.name = name
        self.prompt = prompt
        self.newline = newline
        self.buf = bytearray()
        self.cv = threading.Condition()
        self.dead = False
        self.busy = False       # inside a command: start() without its result()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while True:
            try:
                data = self.read()
            except OSError:
                data = b""
            with self.cv:
                if not data:
                    self.dead = True
                    self.cv.notify_all()
                    return
                self.buf += data
                self.cv.notify_all()

    def text(self, raw=None):
        raw = IAC.sub(b"", ANSI.sub(b"", bytes(self.buf if raw is None else raw)))
        return raw.replace(b"\r", b"").replace(b"\x00", b"").decode(errors="replace")

    def wait_for(self, want, tmo):
        deadline = time.time() + tmo
        with self.cv:
            while want not in self.text():
                left = deadline - time.time()
                if left <= 0 or self.dead:
                    raise RuntimeError("%s: no %r in %r" % (self.name, want, self.text()[-300:]))
                self.cv.wait(left)

    def _logged(self, lines):
        """Keep the errors and warnings among these lines of the console"""
        for line in lines:
            while line.startswith(self.prompt):
                line = line[len(self.prompt):]
            if LOG.match(line) and ("<err>" in line or "<wrn>" in line):
                msg = line.rstrip().split("> ", 1)[1]
            elif LOG.match(line) and "dropped" in line:
                msg = "(the shell dropped log messages)"
            else:
                continue
            with lock:
                seen = logs.setdefault(msg, {})
                seen[self.name] = seen.get(self.name, 0) + 1

    def start(self, c):
        """Type a command and do not wait for it."""
        with self.cv:
            if self.dead:
                # Say so with its last lines, before they are dropped
                raise RuntimeError("%s: gone before %r: %r" % (self.name, c, self.text()[-400:]))
            # The log lines of the command before, and those behind it. A
            # line that has not ended yet stays, for the next time
            whole = self.buf.rfind(b"\n") + 1
            self._logged(self.text(self.buf[:whole]).split("\n"))
            del self.buf[:whole]
        self.busy = True
        self.write((c + self.newline).encode())

    def result(self, c, tmo=50):
        """The lines that the command printed, once it is over: when the
        prompt has come back. The shell prints log messages only between
        two commands, so what follows that prompt is log lines."""
        # The shell starts a new line where its echo reaches column 80
        typed = re.compile("\n?".join(re.escape(ch) for ch in c) + "\n")
        deadline = time.time() + tmo
        with self.cv:
            while True:
                text = self.text()
                # With its newline: a log line may hold the command's words
                echo = None
                for echo in typed.finditer(text):
                    pass
                # The prompt at the start of a line: the text of a dump can
                # hold the characters of telnet's prompt
                over = text.find("\n" + self.prompt, echo.end() - 1) if echo else -1
                if over >= 0:
                    break
                left = deadline - time.time()
                if left <= 0 or self.dead:
                    raise RuntimeError("%s: %r did not end: %r" % (self.name, c, text[-400:]))
                self.cv.wait(left)
        self.busy = False
        return [line.rstrip() for line in text[echo.end():over].split("\n") if line.rstrip()]

    def cmd(self, c, tmo=50):
        self.start(c)
        return self.result(c, tmo)

    def pasted(self, text, wait, first=None):
        """What the shell printed for lines that it may not echo in full.
        With first, that many characters are typed first, and the rest
        when the shell has echoed them."""
        self.cmd("")
        if first:
            self.write(text[:first].encode())
            # The echo starts a new line at column 80
            tail = text[first - 16:first]
            deadline = time.time() + 20
            with self.cv:
                while tail not in self.text().replace("\n", ""):
                    left = deadline - time.time()
                    if left <= 0 or self.dead:
                        raise RuntimeError("%s: no echo of %r" % (self.name, tail))
                    self.cv.wait(left)
            text = text[first:]
        self.write(text.encode())
        time.sleep(wait)
        # The shell may still hold a line that lost its newline: end it, so
        # that what the line does is among the lines returned
        self.write(self.newline.encode())
        time.sleep(1)
        lines = [line.rstrip() for line in self.text().split("\n")]
        self.cmd("")
        return lines


class Uart(Shell):
    def __init__(self, proc):
        self.proc = proc
        super().__init__("uart", "uart:~$ ", "\n")

    def read(self):
        return os.read(self.proc.stdout.fileno(), 4096)

    def write(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()


class Telnet(Shell):
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock.settimeout(None)
        super().__init__("telnet", "~$ ", "\r\n")
        time.sleep(1)
        self.write(b"\xff\xfd\x01")     # IAC DO ECHO: the shell echoes, as on the UART
        time.sleep(0.5)
        self.write(b"\r\n")
        self.wait_for(self.prompt, 10)

    def read(self):
        return self.sock.recv(4096)

    def write(self, data):
        self.sock.sendall(data)

    def hang_up(self):
        self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()


class Qemu:
    def __init__(self, elf, devices):
        # Where each device's array is in the machine's memory
        self.arrays = {dev.name: symbol(elf, dev.array) for dev in devices}
        for dev in devices:
            # Only an image built with sim/test-devices and its overlay has
            # the shell command of the device's faults
            symbol(elf, "shell_cmd_" + dev.knob)
            if self.arrays[dev.name][1] != sum(length for _, length in dev.areas):
                sys.exit("%s: %s has %d bytes, not what this test wants"
                         % (elf, dev.array, self.arrays[dev.name][1]))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.telnet_port = s.getsockname()[1]
        # QEMU connects its monitor to this socket when it starts
        self.dir = tempfile.TemporaryDirectory()
        mon = socket.socket(socket.AF_UNIX)
        mon.bind(os.path.join(self.dir.name, "monitor"))
        mon.listen(1)
        cmd = ["qemu-system-arm", "-M", "lm3s6965evb", "-nographic", "-kernel", elf,
               "-net", "nic,model=stellaris",
               "-net", "user,hostfwd=tcp:127.0.0.1:%d-:23" % self.telnet_port,
               "-qmp", "unix:" + mon.getsockname()]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
        mon.settimeout(20)
        try:
            conn = mon.accept()[0]
        except socket.timeout:
            self.proc.kill()
            sys.exit("QEMU did not start")
        finally:
            mon.close()
        conn.settimeout(20)
        self.mon = conn.makefile("rw")
        self.monitor("qmp_capabilities")

    def monitor(self, execute, **arguments):
        """Have QEMU run a command of its monitor"""
        self.mon.write(json.dumps({"execute": execute, "arguments": arguments}) + "\n")
        self.mon.flush()
        while True:
            line = self.mon.readline()
            if not line:
                raise RuntimeError("QEMU has gone")
            answer = json.loads(line)
            if "error" in answer:
                raise RuntimeError("QEMU: %s: %s" % (execute, answer["error"]))
            if "return" in answer:      # else its greeting, or an event
                return

    def memory(self, dev):
        """The bytes of a device's array, as QEMU saves them from the
        machine's memory: not the BMC's word for them"""
        path = os.path.join(self.dir.name, dev.name)
        at, size = self.arrays[dev.name]
        self.monitor("pmemsave", val=at, size=size, filename=path)
        with open(path, "rb") as f:
            return f.read()

    def stop(self):
        self.proc.kill()
        self.proc.wait()
        self.dir.cleanup()


def dump_text(off, data):
    """The lines that a dump of data, read at off, prints: the offset, 16
    bytes in two groups, and the same bytes as text"""
    lines = []
    for i in range(0, len(data), 16):
        row = data[i:i + 16]
        hexes = "".join((" " if j == 8 else "") + (" %02x" % row[j] if j < len(row) else "   ")
                        for j in range(16))
        text = "".join((" " if j == 8 else "") + (" " if j >= len(row) else
                                                  chr(row[j]) if 32 <= row[j] < 127 else ".")
                       for j in range(16))
        lines.append("0x%08x:%s |%s|" % (off + i, hexes, text))
    return lines


def parse(lines):
    """The (label, bytes) of every line that is a line of a dump, and the rest."""
    got, rest = [], []
    for line in lines:
        m = HEXLINE.match(line)
        if m:
            got.append((m.group(1), m.group(2).split()))
        else:
            rest.append(line)
    return got, rest


def number(rng, n):
    """A number as the command takes it: decimal, or hexadecimal with 0x."""
    return ("%d", "0x%x", "0x%X", "0X%x")[rng.randrange(4)] % n


def write_line(dev, off, data, rng=None):
    """A write command. With rng its numbers and the blanks between its
    pairs of digits are drawn."""
    pairs = [data[i:i + 1].hex() for i in range(len(data))]
    if not rng:
        return "hexdump write %s 0x%x %d %s" % (dev.name, off, len(data), "".join(pairs))
    for i in rng.sample(range(1, len(pairs)), min(len(pairs) - 1, rng.randrange(20))):
        pairs[i] = " " + pairs[i]
    return "hexdump write %s %s %s %s" % (dev.name, number(rng, off), number(rng, len(data)),
                                          "".join(pairs))


def failure(lines, c):
    """The reason, if the command printed that it failed and nothing else."""
    words = c.split()
    head = " ".join(words[:3 if words[1] == "write" else 2]) + " failed: "
    m = re.fullmatch(re.escape(head) + r"(.*) \(err=-\d+\)", lines[0]) if len(lines) == 1 else None
    return m.group(1) if m else None


def is_dump(lines, dev, off, data):
    """The command printed these bytes, read at off, and nothing else."""
    return lines == ["%s: %u bytes at 0x%x" % (dev.name, len(data), off)] + dump_text(off, data)


def is_write(lines, dev, off, data):
    """The command said that it wrote these bytes at off, showed them, and
    printed nothing else."""
    return lines == (["%s: wrote %u bytes at 0x%x" % (dev.name, len(data), off)] +
                     dump_text(off, data))


class Test:
    def __init__(self, elf, devices):
        self.devices = devices
        self.q = Qemu(elf, devices)
        try:
            self.uart = Uart(self.q.proc)
            self.uart.wait_for("Address: ", 60)
            time.sleep(1.5)
            self.uart.cmd("")
            self.telnet = Telnet(self.q.telnet_port)
            # What each device's array must hold: a model that every write
            # updates. A probe first: a driver may fill its array when it starts
            for dev in devices:
                self.uart.cmd("%s probe" % dev.name)
            self.model = {dev.name: bytearray(self.q.memory(dev)) for dev in devices}
        except BaseException:
            # No BMC, or no telnet: do not leave its QEMU running
            self.q.stop()
            raise

    def same(self):
        """Every device's array holds what the model says"""
        for dev in self.devices:
            mem, model = self.q.memory(dev), self.model[dev.name]
            if mem != bytes(model):
                at = next(i for i in range(len(mem)) if mem[i] != model[i])
                return "the %s's array holds %02x at 0x%x, not %02x" % (dev.what, mem[at], at,
                                                                         model[at])
        return ""

    def put(self, dev, off, data):
        """A write was done: the model has its bytes"""
        at = dev.at(off)
        self.model[dev.name][at:at + len(data)] = data

    def dump(self, what, sh, dev, off, n=None, form="0x%x"):
        """A dump shows what the device holds"""
        c = "hexdump %s " % dev.name + form % off + ("" if n is None else " %d" % n)
        lines = sh.cmd(c)
        want = dev.held(self.q.memory(dev), off, DUMP_MAX if n is None else n)
        check(what, is_dump(lines, dev, off, want), "%s: %r" % (c, lines))

    def write(self, what, sh, dev, off, data, c=None):
        """A write is done, says so, and changes these bytes only"""
        lines = sh.cmd(c or write_line(dev, off, data))
        self.put(dev, off, data)
        check(what, is_write(lines, dev, off, data) and not self.same(),
              "%r %s" % (lines, self.same()))

    def says(self, what, sh, c, *wants):
        """A command prints these texts and no bytes, and every device is
        as it was"""
        lines = sh.cmd(c)
        ok = all(w in "\n".join(lines) for w in wants)
        check(what, ok and not parse(lines)[0] and not self.same(),
              "%s: %r %s" % (c[:70], lines, self.same()))

    def fails_with(self, what, sh, c, reason, wrote=()):
        """A command fails for this reason and prints nothing else. With
        wrote, these (device, offset, bytes) are written all the same."""
        lines = sh.cmd(c)
        for dev, off, data in wrote:
            self.put(dev, off, data)
        check(what, failure(lines, c) == reason and not self.same(),
              "%s: %r %s" % (c[:70], lines, self.same()))

    def logged(self, text=""):
        """The BMC logged this error or warning since the last call. The
        log thread prints up to a second late, and later on a busy
        computer: wait for the line, 8 s at most. A shell drops log lines
        that come while it is inside a command, so both shells are read:
        the one that was idle has them all. Without a text, only forget
        what was logged so far."""
        end = time.time() + 8
        while True:
            time.sleep(1.2)
            # A shell's log lines are read when its next command is typed
            self.uart.cmd("")
            if not (self.telnet.dead or self.telnet.busy):
                self.telnet.cmd("")
            with lock:
                seen = text != "" and any(text in msg for msg in logs)
                if seen or text == "" or time.time() > end:
                    logs.clear()
                    return seen

    def idle(self, dev, tmo=60):
        """Wait until no job has the device: its status as it then is"""
        end = time.time() + tmo
        while True:
            lines = self.uart.cmd("%s status" % dev.name)
            if ": idle" in lines[0] or time.time() > end:
                return lines
            time.sleep(0.5)

    def parser(self, dev, pattern):
        """What the commands make of a line: the same for every device"""
        uart, telnet = self.uart, self.telnet
        name, at = dev.name, dev.areas[-1][0]

        self.says("help names the device and the write", uart, "hexdump",
                  "Show or write bytes of a host device", "%s " % name, "write  : ")
        self.says("help of the dump has its usage", uart, "hexdump %s -h" % name,
                  "Usage: hexdump %s <byte offset> [<bytes>]" % name)
        self.says("help of the write has its usage", uart, "hexdump write %s -h" % name,
                  "Usage: hexdump write %s <byte offset> <count> [<hex digits>]" % name)

        self.dump("dump with a decimal offset and count", uart, dev, 300, 20, form="%d")
        self.dump("dump with 0X and capitals", uart, dev, 0xAB, 16, form="0X%X")
        for c, why in (("010", "a leading 0"), ("1f", "hex without 0x"), ("0 0", "no bytes"),
                       ("0 257", "257 bytes"), ("-1", "a negative offset"),
                       ("0 0x", "an empty 0x"), ("0x10000000000000000", "an offset of 65 bits"),
                       ("0 010", "a leading 0 in its count"),
                       ("0 1f", "hex without 0x in its count")):
            self.says("dump with %s is refused" % why, uart, "hexdump %s %s" % (name, c),
                      "offset and bytes are decimal with no leading 0, or 0x hex; bytes 1 to 256")
        self.says("dump without an offset is refused", uart, "hexdump %s" % name, "%s -" % name)

        self.write("write with blanks between the pairs", uart, dev, 64, b"\x10\x20\x30\x40",
                   c="hexdump write %s 64 4 10 20  30 40 " % name)
        self.write("write with a hexadecimal count and capitals", uart, dev, 80, b"\xab\xcd",
                   c="hexdump write %s 0X50 0x2 ABCD" % name)
        # Bytes whose text is telnet's prompt, at the end of a short line
        # and in front of the gap of a full one
        self.write("write over telnet of bytes that read as its prompt", telnet, dev, 96, b"~$")
        self.dump("dump over telnet with those bytes in its text", telnet, dev, 90, 16)
        # As many blanks between the pairs as the line has room for
        longest = "hexdump write %s %d %d " % (name, at + 200, WRITE_MAX)
        blanks = LINE_MAX - len(longest) - 2 * WRITE_MAX
        longest += " ".join("%02x" % b for b in pattern[300:300 + blanks + 1])
        longest += pattern[300 + blanks + 1:300 + WRITE_MAX].hex()
        self.write("write of 128 bytes with a line of %d characters, the longest"
                   % len(longest), uart, dev, at + 200, pattern[300:428], c=longest)
        # The label and the bytes of a dump's line can be typed back, to undo
        # a change: a line of the bytes that the write before has put there
        label, row = parse(uart.cmd("hexdump %s 0x%x 16" % (name, at + 208)))[0][0]
        self.write("write over the bytes of a dump's line", uart, dev, at + 208, bytes(16))
        self.write("write of that line, label and bytes as shown, puts them back", uart, dev,
                   at + 208, bytes(int(b, 16) for b in row),
                   c="hexdump write %s %s 16 %s" % (name, label, " ".join(row)))
        check("and those were the bytes of the write before",
              bytes(int(b, 16) for b in row) == pattern[308:324], row)

        lines = uart.cmd("hexdump write %s 0 0" % name)
        check("write of no bytes says that nothing is written, and no more",
              lines == ["hexdump write %s: 0 bytes, nothing written" % name] and
              not self.same(), lines)
        check("and is no job", "last job: hexdump ok" in uart.cmd("%s status" % name))
        for c, why, says in (
                ("0 0 00", "no bytes and digits", "more than the 0 bytes announced"),
                ("0 3 1122", "fewer bytes than announced", "bytes announced 3, given 2"),
                ("0 2 112233", "more bytes than announced", "more than the 2 bytes announced"),
                ("0 2 112", "half a byte", "byte 2 of 2 is not two hex digits: '2'"),
                ("0 2 1 122", "a pair that is split", "byte 1 of 2 is not two hex digits"),
                ("0 2 0x1122", "0x before the digits", "is not two hex digits: '0x1122'"),
                ("0 2 11-2", "a sign in a pair", "byte 2 of 2 is not two hex digits: '-2'"),
                ("0 129 " + "5a" * 129, "129 bytes", "count 0 to 128"),
                ("1f 1 ff", "hex without 0x in its offset", "decimal with no leading 0"),
                ("0100 1 00", "a leading 0 in its offset", "decimal with no leading 0"),
                ("0 01 00", "a leading 0 in its count", "decimal with no leading 0")):
            self.says("write with %s is refused" % why, uart,
                      "hexdump write %s %s" % (name, c), says)
        self.says("write without a count is refused", uart, "hexdump write %s 0" % name,
                  "%s -" % name)
        # A longer line: the shell drops what its buffer cannot hold, here
        # from the first digit of a pair on
        cut = "hexdump write %s 0x1000 128 " % name
        cut += " " * ((LINE_MAX - len(cut)) % 3)
        given = (LINE_MAX - len(cut)) // 3
        cut += " ".join("%02x" % b for b in range(128))
        # In two pieces: at once the line is longer than the UART's ring,
        # and its end only arrives if the shell reads as fast as QEMU
        # hands it over
        out = "\n".join(uart.pasted(cut + "\n", 2, first=300))
        check("write whose line the shell cut is refused",
              "bytes announced 128, given %d; a line holds %d characters" % (given, LINE_MAX)
              in out and "wrote" not in out and not self.same(), "%r %s" % (out, self.same()))

        # Lines pasted in one go. Telnet makes the sender wait, so every
        # line arrives. The UART drops what its ring cannot hold while a
        # command runs: whatever the shell then wrote, it said so
        for sh, eol in ((telnet, "\r\n"), (uart, "\n")):
            before = self.q.memory(dev)
            # Other bytes for each shell: a line that is written changes the device
            salt = 0 if sh is telnet else 101
            lines = [(i * 150, bytes((salt + i * 37 + j) & 0xff for j in range(40)))
                     for i in range(6)]
            out = sh.pasted("".join(write_line(dev, off, data) + eol for off, data in lines), 8)
            said = [m for m in (re.match(r"%s: wrote (\d+) bytes at 0x([0-9a-f]+)$" % name, line)
                                for line in out) if m]
            shown = bytes(int(b, 16) for _, row in parse(out)[0] for b in row)
            for m in said:
                n, off = int(m.group(1)), int(m.group(2), 16)
                self.put(dev, off, shown[:n])
                shown = shown[n:]
            after = self.q.memory(dev)
            done = sum(before[off:off + 40] != after[off:off + 40] for off, _ in lines)
            # The first three lines are 318 characters: the UART's ring of 320
            # holds them whatever the timing
            enough = 3 if sh is uart else len(lines)
            check("%d lines pasted at the %s shell: the %s holds what the shell says it wrote, "
                  "%d lines" % (len(lines), sh.name, dev.what, len(said)),
                  not self.same() and not shown and len(said) >= enough and
                  done <= len(said), "%r %s" % (out[-12:], self.same()))

    def device(self, dev, pattern):
        """Dumps of a device and writes to it, and what stands in their way"""
        uart, telnet = self.uart, self.telnet
        name, end = dev.name, dev.size
        beyond = "beyond the end of the %s" % dev.what
        first, last = dev.areas[0][0], dev.areas[-1][0]

        # Fill the device through the command itself, 128 bytes a line:
        # QEMU's copy of the memory says whether each write is right
        for start, length in dev.areas:
            for off in range(start, start + length, WRITE_MAX):
                at = dev.at(off)
                self.write("write of %d bytes to the %s at 0x%x" % (WRITE_MAX, dev.what, off),
                           uart, dev, off, pattern[at:at + WRITE_MAX])

        self.dump("dump of the first 256 bytes of the %s, the default" % dev.what, uart, dev, 0)
        self.dump("dump of one byte", uart, dev, first + SECTOR - 1, 1)
        self.dump("dump across two sectors", uart, dev, last + SECTOR - 7, 23)
        self.dump("dump of the last byte", uart, dev, end - 1, 1)
        self.dump("dump of the last 256 bytes", uart, dev, end - 256)
        self.dump("dump over telnet", telnet, dev, last + 0x100, 256)
        check("%s status names the last job" % name,
              "last job: hexdump ok" in uart.cmd("%s status" % name))
        self.logged("")
        for c, why in (("0x%x 1" % end, "at the end of the %s" % dev.what),
                       ("0x%x" % (end - 255), "that runs past the end"),
                       ("0xffffffffffffffff 2", "at the end of 64 bits")):
            self.fails_with("dump %s is refused" % why, uart, "hexdump %s %s" % (name, c), beyond)
            check("and the BMC's log has why", self.logged("%s: %s" % (dev.label, beyond)))

        self.write("write of one byte", uart, dev, first + 5, b"\xa5")
        self.write("write across two sectors", uart, dev, last + SECTOR - 2, b"\x55\xaa\x01\x02")
        self.write("write of 128 bytes across two sectors", uart, dev, first + SECTOR - 63,
                   pattern[900:900 + WRITE_MAX])
        self.write("write of the last bytes", uart, dev, end - 3, b"\xe1\xe2\xe3")
        self.write("write over telnet", telnet, dev, first + 96, pattern[5:60])
        for c, why in (("0x%x 1 00" % end, "at the end of the %s" % dev.what),
                       ("0x%x 2 0000" % (end - 1), "that runs past the end")):
            self.fails_with("write %s is refused" % why, uart,
                            "hexdump write %s %s" % (name, c), beyond)

        # A job or the host has the device
        uart.cmd("%s hold 20" % name)
        self.fails_with("dump while a hold has the %s is refused" % dev.what, telnet,
                        "hexdump %s 0" % name, "a job is already running")
        self.fails_with("write while a hold has the %s is refused" % dev.what, telnet,
                        "hexdump write %s 0 1 ff" % name, "a job is already running")
        uart.cmd("%s abort" % name)
        self.idle(dev)
        uart.cmd("power on")
        self.fails_with("dump while the host is on is refused", uart, "hexdump %s 0" % name,
                        "host is not off")
        self.fails_with("write while the host is on is refused", uart,
                        "hexdump write %s 0 1 ff" % name, "host is not off")
        uart.cmd("power off")
        self.dump("dump after the host is off again", uart, dev, 0, 16)

        # Reads and writes that fail
        uart.cmd("%s read-fail 1" % dev.knob)
        self.fails_with("dump whose read fails says so", uart, "hexdump %s 0 16" % name,
                        "read failed")
        uart.cmd("%s read-fail 1" % dev.knob)
        self.fails_with("write whose first read fails changes nothing", uart,
                        "hexdump write %s 0x10 2 0000" % name, "read failed")
        uart.cmd("%s write-fail 1" % dev.knob)
        self.fails_with("write whose write fails changes nothing", uart,
                        "hexdump write %s 0x10 2 0000" % name, "write failed")
        uart.cmd("%s write-fail 2" % dev.knob)
        self.fails_with("write whose second sector fails has written the first", uart,
                        "hexdump write %s 0x%x 4 00000000" % (name, dev.edges[0] - 2),
                        "write failed", wrote=[(dev, dev.edges[0] - 2, b"\0\0")])
        uart.cmd("%s write-fail 1" % dev.knob)
        self.fails_with("write whose first sector fails leaves the second", uart,
                        "hexdump write %s 0x%x 4 00000000" % (name, dev.edges[1] - 2),
                        "write failed")
        self.logged("")

        # A slow device, and one that outlasts the command
        uart.cmd("%s slow 3000" % dev.knob)
        began = time.time()
        self.dump("dump of a slow %s waits for it" % dev.what, uart, dev, 0x40, 64)
        check("for as long as the read takes", 2.5 < time.time() - began < 10)
        uart.cmd("%s slow 3000" % dev.knob)
        uart.start("hexdump %s 0x40 64" % name)
        time.sleep(1)
        self.fails_with("a second dump meanwhile is refused", telnet, "hexdump %s 0" % name,
                        "a job is already running")
        telnet.cmd("%s abort" % name)
        lines = uart.result("hexdump %s 0x40 64" % name)
        check("%s abort stops a dump" % name,
              failure(lines, "hexdump %s" % name) == "aborted", lines)

        # An abort while a sector is written: that sector is finished and
        # checked, and no other is begun
        for off, data, done in ((first + 8, b"\x31\x32", 2),
                                (dev.edges[0] - 2, b"\x41\x42\x43\x44", 2)):
            uart.cmd("%s write-slow 3000" % dev.knob)
            c = write_line(dev, off, data)
            uart.start(c)
            time.sleep(1)
            telnet.cmd("%s abort" % name)
            running = "last job: hexdump running" in telnet.cmd("%s status" % name)
            lines = uart.result(c)
            self.put(dev, off, data[:done])
            if len(data) == done:
                check("%s abort while the last sector is written: the write is done" % name,
                      running and is_write(lines, dev, off, data) and not self.same(),
                      "%r %s" % (lines, self.same()))
            else:
                check("%s abort while the first of two sectors is written: that sector is "
                      "finished, the other not begun" % name,
                      failure(lines, c) == "aborted" and not self.same(),
                      "%r %s" % (lines, self.same()))

        uart.cmd("%s slow %d" % (dev.knob, STALL_MS))
        began = time.time()
        uart.start("hexdump %s 0x40 64" % name)
        time.sleep(8)
        early = telnet.cmd("%s status" % name)[0]
        time.sleep(9)
        check("%s status calls a dump stalled after 15 s, not sooner" % name,
              "(stalled)" not in early and "(stalled)" in telnet.cmd("%s status" % name)[0])
        lines = uart.result("hexdump %s 0x40 64" % name)
        check("dump gives up after %d s" % PEEK_S,
              failure(lines, "hexdump %s" % name) == "still running, see %s status" % name and
              PEEK_S - 2 < time.time() - began < PEEK_S + 5,
              "%r after %.0f s" % (lines, time.time() - began))
        self.fails_with("the %s is still taken" % dev.what, uart, "hexdump %s 0" % name,
                        "a job is already running")
        check("until the read returns", "last job: hexdump ok" in self.idle(dev))
        self.dump("the next dump has its own bytes", uart, dev, 0x80, 64)
        self.gives_up(dev)
        self.logged("")

        # A telnet client that hangs up while its dump waits for the device
        uart.cmd("%s slow 3000" % dev.knob)
        telnet.start("hexdump %s 0 16" % name)
        time.sleep(1)
        running = "last job: hexdump running" in uart.cmd("%s status" % name)
        telnet.hang_up()
        self.idle(dev)
        check("a telnet client hangs up while its dump runs", running)
        self.dump("dump at the UART after a telnet client hung up in its own", uart, dev, 0, 64)
        self.telnet = Telnet(self.q.telnet_port)
        self.dump("dump over a new telnet connection", self.telnet, dev, 0, 64)

    def gives_up(self, dev):
        """A write to two sectors whose command stops waiting while the
        device is busy with the first: the job finishes that sector and
        writes no other"""
        uart = self.uart
        off = dev.edges[1] - 2
        uart.cmd("%s write-slow %d" % (dev.knob, STALL_MS))
        c = "hexdump write %s 0x%x 4 00000000" % (dev.name, off)
        began = time.time()
        check("write gives up after %d s" % PEEK_S, failure(uart.cmd(c, tmo=PEEK_S + 20), c) ==
              "still running, see %s status" % dev.name and
              PEEK_S - 2 < time.time() - began < PEEK_S + 5)
        lines = self.idle(dev)
        self.put(dev, off, b"\0\0")
        check("a write that was given up finishes the sector that it was writing, and "
              "writes no other",
              any(line.startswith("last job: failed: given up (err=-") for line in lines) and
              not self.same(), "%r %s" % (lines, self.same()))

    def card(self, dev):
        """What only the card has: sectors beyond 4 GiB, a read-back that
        the test disk can fail, and sectors that take no write"""
        uart = self.uart
        gap, half = dev.gap, 2 * SECTOR

        check("the test disk is a card of 8 GiB and four sectors",
              "card: %d sectors" % (dev.size // SECTOR) in "\n".join(uart.cmd("sd probe")))
        self.dump("dump of 256 bytes that end with the card's first half", uart, dev, half - 256)
        self.dump("dump that runs on into sectors of zeros", uart, dev, half - 8, 16)
        self.dump("dump beyond 4 GiB, with its offsets in full", uart, dev, gap + half, 32)
        self.dump("dump across two sectors beyond 4 GiB", uart, dev, gap + half + 0x1f0, 48)
        self.write("write across two sectors beyond 4 GiB", uart, dev, gap + half + 0x1ff,
                   b"\x71\x72")

        uart.cmd("testsd read-fail 2")
        self.fails_with("dump whose second sector fails shows nothing", uart,
                        "hexdump sd 0x1f0 32", "read failed")
        uart.cmd("testsd read-flip 1")
        lines = uart.cmd("hexdump sd 0x1f0 16")
        want = bytearray(dev.held(self.q.memory(dev), 0x1f0, 16))
        want[15] ^= 0xff
        check("dump shows what the card read as, also when that is wrong",
              is_dump(lines, dev, 0x1f0, bytes(want)), lines)
        # A write reads its sector twice before it changes it
        uart.cmd("testsd read-fail 2")
        self.fails_with("write whose second read fails changes nothing", uart,
                        "hexdump write sd 0x10 2 fffe", "read failed")
        for nth in (1, 2):
            uart.cmd("testsd read-flip %d" % nth)
            self.fails_with("write whose two reads of the sector differ changes nothing "
                            "(read %d is wrong)" % nth, uart,
                            "hexdump write sd 0x10 2 fffe", "unstable read")
            check("and the BMC's log names the sector",
                  self.logged("ramdisk: two reads of sector 0 differ"))
        uart.cmd("testsd read-fail 3")
        self.fails_with("write whose read-back fails says that the sector is written, and it is",
                        uart, "hexdump write sd 0x10 2 fffe", "sector written, read back failed",
                        wrote=[(dev, 0x10, b"\xff\xfe")])
        # An abort while the sector is written does not skip that read-back
        uart.cmd("testsd write-slow 3000")
        uart.cmd("testsd read-fail 3")
        c = "hexdump write sd 0x20 2 a5a6"
        uart.start(c)
        time.sleep(1)
        self.telnet.cmd("sd abort")
        running = "last job: hexdump running" in self.telnet.cmd("sd status")
        lines = uart.result(c)
        self.put(dev, 0x20, b"\xa5\xa6")
        check("sd abort while a sector is written does not skip its read-back",
              running and failure(lines, c) == "sector written, read back failed" and
              not self.same(),
              "%r %s" % (lines, self.same()))
        uart.cmd("testsd read-flip 3")
        self.fails_with("write whose last byte reads back wrong is a verify mismatch", uart,
                        "hexdump write sd 0x1fe 2 fdfc", "verify mismatch",
                        wrote=[(dev, 0x1fe, b"\xfd\xfc")])
        check("and the BMC's log names the sector",
              self.logged("ramdisk: sector 0 read back differently"))
        uart.cmd("testsd read-flip 3")
        self.fails_with("a wrong byte that was not typed is a verify mismatch too", uart,
                        "hexdump write sd 0x3f0 2 0102", "verify mismatch",
                        wrote=[(dev, 0x3f0, b"\x01\x02")])
        self.fails_with("write that runs on into a sector that takes none has written the first",
                        uart, "hexdump write sd 0x3fe 4 b1b2b3b4", "write failed",
                        wrote=[(dev, 0x3fe, b"\xb1\xb2")])
        # Sector 2^32 would be sector 0 again if its number were cut to 32 bits
        self.fails_with("write at 2 TiB is refused, and does not land in sector 0", uart,
                        "hexdump write sd 0x20000000010 2 0000", "beyond the end of the card")
        self.logged("")

    def flash(self, dev, card, pattern):
        """What only the flash has: bits that an erase alone sets, and
        the card's writer as the other borrower of host power"""
        uart, telnet = self.uart, self.telnet

        check("the image has the test flash",
              "write-fail" in "\n".join(uart.cmd("testnor")))
        self.write("write of zeros, with blanks between the pairs", uart, dev, 0x300,
                   bytes(4), c="hexdump write nor 0x300 4 00 00  00 00 ")
        # Offset 4 GiB + 16 would be 16 if it were cut to 32 bits
        self.fails_with("write at 4 GiB is refused, and does not land at the start", uart,
                        "hexdump write nor 0x100000010 2 0000", "beyond the end of the flash")
        self.write("write that puts bits back to 1 keeps the rest of its sector", uart, dev,
                   0x301, b"\xff\x5a")
        self.write("such a write across two sectors keeps the rest of both", uart, dev,
                   dev.edges[0] - 3, b"\xff" * 6)
        self.write("write of the bytes that the flash holds", uart, dev, 0x300, b"\0\xff\x5a")

        # A read-back that fails has no text of its own on the flash. A
        # write inside a sector reads the sector's start, its end and its
        # two pages first: the fifth read is the first of the read-back
        uart.cmd("testnor read-fail 5")
        self.fails_with("write to the flash whose read-back fails says so, and the sector "
                        "is written", uart, "hexdump write nor 0x304 2 0000", "read failed",
                        wrote=[(dev, 0x304, b"\0\0")])

        # The risk of a write that erases: until the sector is written
        # again, the BMC has the only copy of the rest of it
        uart.cmd("testnor write-fail 1")
        blank = dev.edges[0]
        self.fails_with("write that fails after its erase leaves the sector blank", uart,
                        "hexdump write nor 0x300 1 ff", "write failed",
                        wrote=[(dev, blank, b"\xff" * SECTOR)])
        for off in range(blank, blank + SECTOR, WRITE_MAX):
            self.write("write that puts the sector back, at 0x%x" % off, uart, dev, off,
                       pattern[off:off + WRITE_MAX])
        self.logged("")

        # Host power has one borrower: a job of one writer keeps the other out
        uart.cmd("sd hold 20")
        self.fails_with("dump of the flash while a job has the card is refused", telnet,
                        "hexdump nor 0", "host power operation in progress")
        uart.cmd("sd abort")
        self.idle(card)
        uart.cmd("nor hold 20")
        self.fails_with("write to the card while a job has the flash is refused", telnet,
                        "hexdump write sd 0 1 ff", "host power operation in progress")
        uart.cmd("nor abort")
        self.idle(dev)

    def fixed(self):
        pattern = bytes((i * 7 + 3) % 251 for i in range(8 * SECTOR))
        card, flash = self.devices
        self.parser(card, pattern)
        for dev in self.devices:
            self.device(dev, pattern)
        self.card(card)
        self.flash(flash, card, pattern)

    def actor(self, sh, rng, mine, until, counts):
        """Random commands at one shell. mine has, for each device, the
        bytes of its array that only this shell writes: what its dumps show
        of them is known."""
        host_on = 0
        while time.time() < until and not fails:
            dev = rng.choice(self.devices)
            runs, own = mine[dev.name]
            pick = rng.random()
            if host_on:
                host_on -= 1
                if host_on == 0:
                    sh.cmd("power off")
            if pick < 0.45:
                # A dump of any part of the device that its array holds
                start, length = rng.choice(dev.areas)
                off = start + rng.randrange(length)
                n = min(rng.randrange(1, DUMP_MAX + 1), start + length - off)
                c = "hexdump %s %s %s" % (dev.name, number(rng, off), number(rng, n))
                lines = sh.cmd(c)
                if failure(lines, c) in REFUSALS:
                    note(counts, "refused: " + failure(lines, c))
                    time.sleep(0.1)
                    continue
                # What it must show: this shell's own bytes as the model has
                # them, and of the others whatever the dump has
                shown = [int(b, 16) for _, row in parse(lines)[0] for b in row] + [0] * n
                with lock:
                    want = bytes(self.model[dev.name][dev.at(off + i)]
                                 if dev.at(off + i) in own else shown[i] for i in range(n))
                note(counts, "dump")
                if not is_dump(lines, dev, off, want):
                    check("[%s] random dump: %s" % (sh.name, c), False,
                          "%r, wanted %r" % (lines, dump_text(off, want)))
            elif pick < 0.85:
                # A write inside one of this shell's runs of bytes
                first, end = rng.choice(runs)
                off = rng.randrange(first, end)
                data = bytes(rng.randrange(256) for _ in range(rng.randrange(1, end - off + 1)))
                c = write_line(dev, off, data, rng)
                lines = sh.cmd(c)
                if failure(lines, c) in REFUSALS:
                    note(counts, "refused: " + failure(lines, c))
                    time.sleep(0.1)
                    continue
                with lock:
                    self.put(dev, off, data)
                note(counts, "write")
                if not is_write(lines, dev, off, data):
                    check("[%s] random write: %s" % (sh.name, c[:60]), False, lines)
            elif pick < 0.90:
                sh.cmd("%s probe" % dev.name)
            elif pick < 0.94:
                sh.cmd("%s hold 1" % dev.name)
            elif pick < 0.97:
                sh.cmd("%s slow %d" % (dev.knob, rng.randrange(50, 600)))
            elif not host_on:
                # The other shell may have a device: then this is refused
                if not any("failed" in line for line in sh.cmd("power on")):
                    host_on = rng.randrange(1, 4)
        if host_on:
            sh.cmd("power off")

    def stress(self, seconds, seed):
        print("random commands for %d s, seed %d" % (seconds, seed), flush=True)
        # The bytes of each device are shared out in runs of 128, one write
        # at most, set off by 64 so that some lie across two sectors. The
        # turns are such that each shell has one of those on each device.
        # For a shell and a device: its runs, and where their bytes are in
        # the device's array
        mine = [{dev.name: ([], set()) for dev in self.devices} for _ in (0, 1)]
        for dev in self.devices:
            for area, (start, length) in enumerate(dev.areas):
                for k, first in enumerate(range(-64, length, 128)):
                    run = (start + max(first, 0), start + min(first + 128, length))
                    runs, own = mine[(k + k // 4 + area) % 2][dev.name]
                    runs.append(run)
                    own.update(dev.at(off) for off in range(*run))
        counts = {}
        until = time.time() + seconds

        def run(sh, who):
            try:
                self.actor(sh, random.Random(seed * 2 + who), mine[who], until, counts)
            except (RuntimeError, OSError) as e:
                check("[%s] the shell answered every random command" % sh.name, False, e)

        self.logged()
        threads = [threading.Thread(target=run, args=(sh, who))
                   for who, sh in enumerate((self.uart, self.telnet))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        print("  " + ", ".join("%s %d" % kv for kv in sorted(counts.items())), flush=True)
        for sh in (self.uart, self.telnet):
            if not (sh.dead or sh.busy):
                sh.cmd("")
        with lock:
            for msg, seen in sorted(logs.items()):
                print("  the BMC logged %d times: %s" % (max(seen.values()), msg), flush=True)
            logs.clear()
        check("random part: every dump showed its shell's own bytes, %d dumps and %d writes"
              % (counts.get("dump", 0), counts.get("write", 0)),
              counts.get("dump", 0) > 0 and counts.get("write", 0) > 0 and not fails)

    def end(self):
        for dev in self.devices:
            lines = self.idle(dev)
            check("at the end no job has the %s" % dev.what, ": idle" in lines[0], lines)
        check("and every device holds what was written", not self.same(), self.same())
        out = self.uart.cmd("power on") + self.uart.cmd("power state")
        check("and host power on is not locked out", "Host power state: on" in "\n".join(out), out)
        self.uart.cmd("power off")
        seen = 0
        for line in self.uart.cmd("kernel thread stacks"):
            m = re.match(r"\S+ (sd|nor|shell_uart|shell_telnet) .*unused +(\d+)\s+usage +(\d+) "
                         r"/ +(\d+)", line)
            if m:
                print("  stack of %s: %s of %s bytes used" % (m.group(1), m.group(3), m.group(4)),
                      flush=True)
                check("stack of %s has room left" % m.group(1), int(m.group(2)) >= 128, line)
                seen += 1
        check("and the BMC showed the stacks of these threads", seen == len(self.devices) + 2,
              seen)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("elf", metavar="ZEPHYR.ELF", help="the image, built with sim/test-devices")
    ap.add_argument("--stress", type=int, default=0, metavar="SECONDS",
                    help="then random dumps and writes at both shells for that long")
    ap.add_argument("--seed", type=int, default=None, metavar="N",
                    help="start each shell's random choices as the run with that seed did")
    args = ap.parse_args()
    seed = args.seed if args.seed is not None else int(time.time())

    began = time.time()
    test = Test(args.elf, [Card(), Flash()])
    try:
        test.fixed()
        if args.stress and not fails:
            test.stress(args.stress, seed)
        test.end()
    except (RuntimeError, OSError) as e:
        # A shell that did not answer, or a BMC that is gone
        check("the run came to its end", False, "%s\n%s" % (e, test.uart.text()[-600:]))
    finally:
        test.q.stop()

    print("%d checks, %d failed, %.0f s" % (checks[0], len(fails), time.time() - began))
    for what in fails:
        print("FAILED: %s" % what)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
