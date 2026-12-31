#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A simulated Atlantis board with its identity EEPROM, for trying the
eeprom checks of scripts/bringup/board-test.py without a board: it prints
the name of its console, a pseudo-terminal for that script's --tty, and
then every line that its shell runs.

A fault shows what the checks say about a faulty board: --help names
them. The board is the BMC's shell with the lines that the script types
at its start, `vpd show`, `gpio devices`, `power state`, `config show`,
`config show -f` and `power release`, Zephyr's `eeprom size`, `eeprom
read` and `eeprom write`, and `i2c scan`, `i2c read` and `i2c speed` for the scan of the EEPROM's bus:
no other check of that script finds its commands here. Behind them is a
model of the bus with the EEPROM and the temperature sensor on it, and of
Zephyr's AT24 driver, which tries again for 5 ms while the part writes.
It does not run the firmware: it prints what Zephyr's shell prints for
the same lines, with its colours, its cursor moves and its late log
lines. Every line that its shell runs it prints as `ran LINE`, every
write that its EEPROM takes as `wrote N bytes at OFFSET`, and `lost a
character` where a fault drops one. run_eeprom_selftest.py uses it, and
docs/eeprom-slt.md, "Try it without a board", shows a run by hand.
"""
import argparse
import contextlib
import os
import select
import time
import tty

SIZE = 0x20000
# The two devices, each by its name and by its node label
EEPROM, BUS = ("eeprom@56", "eeprom0"), ("i2c@40005800", "i2c2")
PROMPT = b"\x1b[1;32muart:~$ \x1b[m"
RED, YELLOW, PLAIN = "\x1b[1;31m", "\x1b[1;33m", "\x1b[0m"
LATE_S = 0.9        # the BMC's log thread prints up to a second late
TRIES_S = 0.005     # the AT24 driver tries again for this long

# NAME or NAME=VALUE: its line of --help. The first ones, down to alias,
# the firmware's test bus has too, see boards/qemu_cortex_m3.md.
FAULTS = {
    "absent": "the EEPROM does not answer: not fitted, no supply, a link "
              "to the bus open",
    "notmp": "the temperature sensor does not answer",
    "dead=MS": "a line of the bus is held: every transfer fails after MS "
               "milliseconds",
    "at=ADDR": "the EEPROM answers at ADDR and ADDR + 1: a chip enable "
               "input reads low",
    "nohigh": "nothing answers at the upper address: a part of half the "
              "size",
    "flaky=N": "every Nth read has a bit wrong",
    "wp": "write control is high: the EEPROM does not take data",
    "write=MS": "the EEPROM's write cycle takes MS milliseconds, not 4",
    "alias": "the part ignores the top bit of an address when it writes",
    "nack=N": "the Nth read gets no answer, whatever the driver tries",
    "mute=N": "no read gets an answer from the Nth on",
    "locks": "write control goes high once the EEPROM has taken a write",
    "no-commands": "this firmware is no board validation build: it has no "
                   "gpio, no eeprom and no i2c command",
    "no-eeprom": "a board validation build without the eeprom command",
    "size=BYTES": "the firmware takes the EEPROM for one of BYTES bytes",
    "crossed": "a read of the EEPROM's first bytes is answered with its "
               "last ones, under their own offset: the answer of another line",
    "other": "the console of something else: its prompt is not the BMC's",
    "halts": "the BMC halts at the first key: it logs why, and shows no "
             "prompt again",
    "noisy=MS": "the BMC prints boot lines for MS milliseconds, without a "
                "pause",
    "typed": "somebody left a line that writes typed in the shell",
    "drop=N": "a character of the offset of the Nth write that is typed "
              "is lost: the shell was busy",
    "deaf=N": "the Nth character of every line typed is lost",
    "chatty": "the BMC logs the last line of its boot in the middle of "
              "every line typed without its Enter, a line before an Enter "
              "that comes alone and one behind every answer",
    "uart": "the BMC logs a line in the middle of every line that begins "
            "with eeprom, one that comes with its Enter too: a UART hands "
            "a line over a byte at a time",
    "split": "every prompt comes in two pieces, cut in its colour sequence",
    "reset=N": "the BMC restarts in place of running the Nth line",
    "late=N": "the answer of the Nth line comes 11 seconds late: the "
              "shell was busy",
    "cut": "the console is lost once the EEPROM has taken a write",
    "lost=N": "the console is lost at the first character typed once N "
              "lines have run: the shell has prompted, and shows no more",
}


def fault(word):
    """at=0x54 as ("at", 0x54) and wp as ("wp", True), for the parser"""
    name, eq, value = word.partition("=")
    if not any(form.partition("=")[:2] == (name, eq) for form in FAULTS):
        raise ValueError
    value = int(value, 0) if eq else True
    if value < (name in ("flaky", "nack", "mute", "drop")):
        raise ValueError
    return name, value


def row(offset, data):
    """A line of the shell's hexdump: 16 bytes, or fewer with spaces"""
    cells = [f"{byte:02x} " for byte in data] + ["   "] * 16
    text = "".join(chr(byte) if 32 <= byte < 127 else "."
                   for byte in data).ljust(16)
    return (f"{offset:08X}: {''.join(cells[:8])} {''.join(cells[8:16])}"
            f"|{text[:8]} {text[8:]}|\r\n")


class Board:
    """The bus with its two parts, the AT24 driver, the shell"""

    def __init__(self, faults, path, console):
        self.f, self.path, self.console = faults, path, console
        self.cells = bytearray(b"\xff" * SIZE)
        if path and os.path.exists(path):
            with open(path, "rb") as f:
                self.cells[:] = f.read().ljust(SIZE, b"\xff")[:SIZE]
        self.busy = 0.0         # the part writes until then
        self.reads = self.count = self.lines = self.nl = self.offsets = 0
        self.t0, self.gone = time.monotonic(), False
        self.prompt = b"=> " if "other" in faults else PROMPT
        self.late = []          # (when, line of the log) yet to print
        self.line = b"eeprom write eeprom0 0x0 0x00" * ("typed" in faults)

    # The bus: False is a transfer that nobody acknowledged

    def part(self, addr):
        """Which half of the EEPROM answers at addr: None if none does"""
        at = self.f.get("at", 0x56)
        if "absent" in self.f or time.monotonic() < self.busy:
            return None
        return {at: 0, at + 1: None if "nohigh" in self.f else 1}.get(addr)

    def transfer(self, addr):
        """A transfer to addr gets through to a part"""
        if "dead" in self.f:
            time.sleep(self.f["dead"] / 1000)
            return False
        return self.part(addr) is not None or \
            addr == 0x49 and "notmp" not in self.f

    # Zephyr's AT24 driver: a piece at a time, tried again while the part
    # does not answer, for 5 ms and once more

    def tried(self, addr, what, never=False):
        end = time.monotonic() + TRIES_S
        while True:
            last = time.monotonic() > end
            if not never and self.transfer(addr):
                return True
            if last:
                self.log("err", f"eeprom_at2x: failed to {what} (err -5)")
                return False
            time.sleep(0.001)

    def read(self, offset, count):
        """count bytes from offset, or the driver's error"""
        self.reads += 1
        if not self.tried(0x56 + (offset >> 16), "read EEPROM",
                          self.reads == self.f.get("nack") or
                          self.reads >= self.f.get("mute", self.reads + 1)):
            return -5
        data = bytearray(self.cells[offset:offset + count])
        if self.reads % self.f.get("flaky", self.reads + 1) == 0:
            data[0] ^= 1
        return bytes(data)

    def write(self, offset, data):
        """0, or the driver's error"""
        if offset + len(data) > SIZE:
            return -22
        if not self.tried(0x56 + (offset >> 16), "write to EEPROM"):
            return -5
        if "wp" in self.f:      # the address is acknowledged, the data not
            self.log("err", "eeprom_at2x: failed to write to EEPROM (err -5)")
            return -5
        if "alias" in self.f:
            offset &= 0xffff
        self.cells[offset:offset + len(data)] = data
        self.busy = time.monotonic() + self.f.get("write", 4) / 1000
        print(f"wrote {len(data)} bytes at {offset:#x}", flush=True)
        if self.path:           # what it holds goes to the file of --eeprom
            with open(self.path, "wb") as f:
                f.write(self.cells)
        self.gone = "cut" in self.f
        if "locks" in self.f:
            self.f["wp"] = True
        return 0

    # The shell

    def put(self, text):
        if "split" in self.f and text.endswith(PROMPT):
            cut = len(text) - len(PROMPT) + 3   # inside its colour sequence
            self.console.write(text[:cut])
            time.sleep(0.1)     # longer than a read of the script waits
            text = text[cut:]
        self.console.write(text)

    def error(self, text):
        return [RED + text + "\r\n\x1b[m"]

    def log(self, level, text):
        """A line of the BMC's log: it comes late, see printed()"""
        t = time.monotonic() - self.t0
        colour = {"err": RED, "wrn": YELLOW}.get(level, PLAIN)
        self.late.append((time.monotonic() + LATE_S, (
            f"[{time.strftime('%H:%M:%S', time.gmtime(t))}."
            f"{int(t * 1000) % 1000:03d},000] {colour}<{level}> {text}"
            f"{PLAIN}\r\n").encode()))

    def printed(self, now=False, gap=0):
        """Print the log lines that are due, as Zephyr's shell does:
        over the prompt and what is typed, which it then types again,
        gap seconds later"""
        due = [line for when, line in self.late
               if now or when <= time.monotonic()]
        self.late = self.late[len(due):]
        for line in due * (not self.gone):
            self.put(b"\x1b[%dD\x1b[J" % (8 + len(self.line)) + line +
                     PROMPT)
            time.sleep(gap)
            self.put(self.line)

    def eeprom(self, words):
        """eeprom size|read|write, in the words of Zephyr's eeprom_shell.c"""
        try:
            offset = int(words[2], 0) if words[0] != "size" else 0
            count = int(words[3], 0) if words[0] == "read" else 0
            data = bytes(int(word, 0) for word in words[3:]) \
                if words[0] == "write" else b""
        except (ValueError, IndexError):
            return self.error("Error parsing offset")
        if words[1:2] == [] or words[1] not in EEPROM:
            return self.error("EEPROM device not found")
        if words[0] == "size":
            return [f"{self.f.get('size', SIZE)} bytes\r\n"]
        if words[0] == "read":
            if "crossed" in self.f and not offset:
                offset = SIZE - count
            said = [f"Reading {count} bytes from EEPROM, offset "
                    f"{offset}...\r\n"]
            for at in range(offset, offset + count, 16):
                some = min(16, offset + count - at)
                got = self.read(at, some) if at + some <= SIZE else -22
                if isinstance(got, int):
                    return said + self.error(f"EEPROM read failed (err {got})")
                said.append(row(at, got))
            return said + ["\r\n"]
        said = [f"Writing {len(data)} bytes to EEPROM...\r\n"]
        refused = self.write(offset, data)
        if refused:
            return said + self.error(f"EEPROM write failed (err {refused})")
        back = self.read(offset, len(data))
        said.append("Verifying...\r\n")
        if isinstance(back, int):
            return said + self.error(f"EEPROM read failed (err {back})")
        return said + (["Verify OK\r\n"] if back == data else
                       self.error("Verify failed"))

    def i2c(self, words):
        """i2c scan BUS, i2c speed BUS CODE and i2c read BUS ADDR REGISTER
        COUNT, in the words of i2c_shell.c: the numbers of read are
        hexadecimal"""
        if words[1:2] == [] or words[1] not in BUS:
            return self.error(f"I2C: Device driver {' '.join(words[1:2])} "
                              "not found.")
        if words[0] == "scan":      # every address is asked, 0x04 to 0x77
            said, found = ["     0  1  2  3  4  5  6  7  8  9  a  b  c  d  "
                           "e  f\r\n"], 0
            for high in range(0, 0x80, 16):
                cells = ["   " if not 4 <= addr <= 0x77 else f"{addr:02x} "
                         if self.transfer(addr) else "-- "
                         for addr in range(high, high + 16)]
                found += sum(cell[0] not in " -" for cell in cells)
                said.append(f"{high:02x}: {''.join(cells)}\r\n")
            return said + [f"{found} devices found on {words[1]}\r\n"]
        if words[0] == "speed":     # the MCU's controller takes no 1 MHz
            return [] if words[2:] in (["1"], ["2"]) else self.error(
                f"I2C: Failed to configure device: {words[1]}")
        try:
            addr, count = int(words[2], 16), int(words[4], 16)
        except (ValueError, IndexError):
            addr = count = 0
        if not self.transfer(addr):
            return self.error(f"Failed to read from device: {words[2]}")
        half = self.part(addr)
        if half is None:        # the sensor: its identity, 25 degrees
            return [row(0, {0x0f: b"\x01\x17", 0: b"\x0c\x80"}.get(
                int(words[3], 16), b"\0\0")[:count])]
        at = half * 0x10000 + int(words[3], 16)
        return [row(0, self.cells[at:at + count])]

    def command(self, words):
        """What the shell prints for a line"""
        if words[:2] == ["vpd", "show"]:
            # No board's, and not the firmware's fallback either: the status
            # file of a run against this is then no board's ("SIMULATED")
            return ["BMC UUID: 53494d55-4c41-5445-4400-000000000000\r\n",
                    "BMC version: simulated\r\n",
                    "BMC Zephyr version: simulated\r\n",
                    "BMC board target: atlantis_slt_mcu/stm32f746xx/test\r\n"]
        if words[:2] == ["gpio", "devices"] and "no-commands" not in self.f:
            return ["Device           Other names\r\n",
                    "gpio@40020000    gpioa\r\n"]
        if words[:2] == ["power", "state"]:
            return ["Host power state: off\r\n"]
        if words == ["config", "show"]:  # its line about auto power-on, off
            return ["--- Configuration ---\r\n", "Host auto poweron: 0\r\n",
                    "---------------------\r\n"]
        if words == ["config", "show", "-f"]:  # its line about auto power-on, 0 in its flash
            return ["--- Configuration flash ---\r\n", "host_auto_poweron: 0\r\n",
                    "---------------------------\r\n"]
        if words[:2] == ["power", "release"]:
            return self.error("no rails are held by the shell")
        if words[0] == "eeprom" and words[1:2] and words[1] in (
                "size", "read", "write") and not {
                    "no-commands", "no-eeprom"} & set(self.f):
            return self.eeprom(words[1:])
        if words[0] == "i2c" and "no-commands" not in self.f and (
                words[1:2] == ["read"] and len(words) == 6 or
                words[1:2] in (["scan"], ["speed"])):
            return self.i2c(words[1:])
        return self.error(f"{words[0]}: command not found")

    def shell(self):
        """The BMC's shell on its console, as Zephyr's on a serial port:
        what is typed is echoed, Enter runs the line, Ctrl-U drops it
        and Ctrl-L prints the prompt again"""
        while True:
            if not select.select([self.console], [], [], 0.05)[0]:
                if time.monotonic() - self.t0 < self.f.get("noisy", 0) / 1000:
                    self.put(b"*** Booting MCUboot v2.3.0 ***\r\n" + PROMPT)
                self.printed()
                continue
            keys = self.console.read(256) or b""
            # Zephyr's shell prints a log line when its ring holds no input.
            # A line that comes in one piece with its Enter is in the ring
            # whole on QEMU. A UART hands it over a byte at a time, and a
            # log line can land inside it there: the fault uart
            whole = b"\r" in keys or b"\n" in keys
            for n, key in enumerate(keys):
                if self.gone:   # named, for the self-test: nobody takes it
                    print(f"key {key:#04x} to a lost console", flush=True)
                    continue
                self.nl *= key in b"\r\n"
                if "halts" in self.f:   # as LOG_PANIC() leaves the console
                    self.put(b"\r\n[00:00:07.120,000] " + RED.encode() +
                             b"<err> wallabmc: Halting system!\x1b[0m\r\n")
                    self.gone = True
                elif key == 0x15:
                    self.put(b"\x1b[%dD" % len(self.line) * bool(self.line)
                             + b"\x1b[J")
                    self.line, self.count = b"", 0
                elif key == 0x0c:
                    self.put(b"\x1b[H\x1b[2J" + self.prompt + self.line)
                elif key == 0x03:
                    self.line, self.count = b"", 0
                    self.put(b"\r\n" + self.prompt)
                elif key in b"\r\n":
                    # Either is Enter, and the other one behind it nothing
                    if self.nl in (0, key):
                        self.nl = key
                        self.run(alone=n == 0)
                    continue
                elif self.lines == self.f.get("lost"):
                    print("lost the console", flush=True)
                    self.gone = True
                else:
                    self.count += 1
                    # The key behind the first digits of a write's offset,
                    # in a line that has lost nothing so far
                    offset = self.line.startswith(b"eeprom write ") and \
                        self.line.endswith(b" 0x1f") and \
                        self.count == len(self.line) + 1
                    self.offsets += offset
                    if offset and self.offsets == self.f.get("drop"):
                        print("lost a character", flush=True)
                        self.log("wrn", "shell_uart: RX ring buffer full.")
                    elif self.count != self.f.get("deaf"):
                        self.line += bytes([key])
                        self.put(bytes([key]))
                    else:
                        print("lost a character", flush=True)
                    if self.count == 5 and (
                            "chatty" in self.f and not whole or
                            "uart" in self.f and self.line == b"eepro"):
                        self.log("inf", "wallabmc: BMC boot complete")
                        self.printed(now=True)

    def run(self, alone=True):
        """Enter: run the line that was typed. alone: the Enter came by
        itself, behind a line that stood typed"""
        if "chatty" in self.f and alone:
            self.log("inf", "wallabmc: a line of the log")
            self.printed(now=True, gap=0.1)     # in two reads of the script
        line, self.line, self.count = self.line.decode(), b"", 0
        self.lines += 1
        print(f"ran {line}", flush=True)
        if self.lines == self.f.get("reset"):
            # MCUboot, which checks the image in silence, then the banner
            # with the first prompt, and the log's last line later
            self.t0, self.busy = time.monotonic(), 0.0
            self.put(b"\r\n*** Booting MCUboot v2.3.0 ***\r\n"
                     b"I: Starting bootloader\r\n")
            time.sleep(0.7)
            self.put(b"I: Jumping to the first image slot\r\n\x1b[m\r\n" +
                     PROMPT + b"\r\n        | Welcome to WallaBMC |\r\n" +
                     PROMPT)
            return self.log("inf", "wallabmc: BMC boot complete")
        said = "".join(self.command(line.split()) if line.split() else [])
        if self.lines == self.f.get("late"):
            time.sleep(11)      # longer than the script waits for an answer
        if not self.gone:
            self.put(b"\r\n" + said.encode() + self.prompt)
        if "chatty" in self.f:
            self.log("inf", "wallabmc: a line of the log")
            self.printed(now=True)


def main():
    ap = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__.split("\n\n")[0],
        epilog="A FAULT is one of:\n" + "\n".join(
            f"  {name:<13} {text}" for name, text in FAULTS.items()))
    ap.add_argument("faults", nargs="*", metavar="FAULT", type=fault)
    ap.add_argument("--eeprom", metavar="FILE",
                    help="keep what the EEPROM holds in FILE")
    a = ap.parse_args()
    # A pseudo-terminal that is the BMC's console: the slave end stays open
    master, slave = os.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    try:
        board = Board(dict(a.faults), a.eeprom,
                      open(master, "r+b", buffering=0))
    except OSError as e:
        ap.error(str(e))
    print(f"console {os.ttyname(slave)}", flush=True)
    board.put(board.prompt + board.line)
    with contextlib.suppress(KeyboardInterrupt):
        board.shell()


if __name__ == "__main__":
    main()
