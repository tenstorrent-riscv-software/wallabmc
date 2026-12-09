#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Check that the BMC of an Atlantis SLT board reaches its identity EEPROM.

docs/eeprom-slt.md is the procedure: read it first. The test types
Zephyr's `eeprom` and `i2c` commands in the BMC's shell, on the serial
console that --tty names, and needs nothing else of the board: no network
and no password. It reads 256 bytes at each end of the EEPROM, twice,
which takes both of the part's bus addresses, and says what the EEPROM
holds at its start. Where no EEPROM answers it looks for one at the
addresses that a wrong strap gives, and for the temperature sensor on the
same bus. Nothing is written unless --write is given: then the last four
bytes of the EEPROM, and only where they are blank or hold this test's
marker or a part of it, get the marker and are made blank again. Under a
failure the test says what that means for the board.
"""
import argparse
import os
import re
import signal
import sys
import tempfile
import textwrap
import threading
import time
import traceback

EEPROM, BUS = "eeprom@56", "i2c@40005800"   # their names in the firmware
SIZE = 0x20000      # an M24M01: 64 KiB at 0x56 and 64 KiB at 0x57
ENDS = (0, SIZE - 256)          # what read reads: one place at each address
# The only bytes that are ever written: the last four of the part, at the
# far end of the half that the layout proposed for it keeps in reserve.
# They are one of the part's groups of four bytes and end a page of any
# size. ALIAS is where a write lands that loses the top bit of its address.
SCRATCH, ALIAS = SIZE - 4, 0x10000 - 4
MARK, BLANK = b"WBMC", b"\xff" * 4
WRITES = tuple(f"eeprom write {EEPROM} {SCRATCH:#x} " + " ".join(
    f"{byte:#04x}" for byte in data) for data in (MARK, BLANK))
STRAPS = {0x54: "E1 (pin 2) reads", 0x52: "E2 (pin 3) reads",
          0x50: "E1 and E2 (pins 2 and 3) read"}
PROMPT = "uart:~$ "
CSI = re.compile(r"\x1b\[(\d*)[\d;]*([A-Za-z])")    # colours, cursor moves
LOGGED = re.compile(r"\[\d{2,}:\d\d:\d\d\.\d{3},\d{3}\] <\w+> |"
                    r"--- \d+ messages dropped ---")
# The first lines of a boot. Its last log line is not one: it comes
# seconds after the shell is there, into a run that began in between.
BANNER = "Welcome to WallaBMC"
BOOTED = re.compile(r"\*\*\* Booting |" + BANNER)
ROW = re.compile(r"([0-9A-F]{8}): (.{49})\|")
DUMPED = re.compile(ROW.pattern + r".{17}\|")   # a row and nothing else
REFUSED = re.compile(r"EEPROM (?:read|write) failed \(err -?\d+\)")
POLL_S = 0.01       # between two looks at the console
QUIET_S = 0.5       # a console that prints nothing for this long is idle
BOOT_S = 30         # a port that prints is given this long to pause
ECHO_S = 2          # for the shell to show what was typed
ANSWER_S = 5        # for it to answer: a read on a held bus takes 2 s
LATE_S = 1.2        # the BMC's log thread prints late
HELD_S = 0.8        # a read that takes this long to fail did not start


class Fail(Exception):
    """A check failed or a run cannot start: key is its entry of EXPLAIN"""

    def __init__(self, text, key):
        super().__init__(text)
        self.key = key


class Refused(Fail):
    """`eeprom read` failed: what the BMC said, and after how long"""

    def __init__(self, text, seconds):
        super().__init__(text, "unstable")
        self.seconds = seconds


# What is printed under a failure, by name: what it means, what to check,
# and the heading of docs/eeprom-slt.md that says more, "The circuit"
# unless see names another. The texts name pins and no part of a board
# by its designator: that document has them.
NEED, CIRCUIT = "What you need", "The circuit"
EXPLAIN = {
    "console": dict(
        see=NEED,
        means="The console of --tty does not show the shell of a BMC that "
              "is ready: the port could not be opened, no prompt came, a "
              "line was not shown as it was typed or its answer did not "
              "come whole, the BMC started or restarted, or the port was "
              "lost in mid-run.",
        check=["Is it the BMC's console, at 115200 baud? The board has "
               "other serial ports that look the same.",
               "Has the board its power, and has the BMC booted? A BMC "
               "that has halted prints `Halting system!` and wants its "
               "reset button.",
               "Close other programs that read the same port.",
               "A shell that somebody made narrow with `resize` breaks "
               "what is typed into lines: `resize default` by hand."]),
    "image": dict(
        see=NEED,
        means="The BMC's firmware has no `eeprom` command, or no device "
              f"{EEPROM} of {SIZE} bytes: it was built without the "
              "EEPROM's driver and its shell commands.",
        check=["Build and flash an image that has them: the document "
               "has the line.",
               "`device list tmp117@49` in the BMC's shell, on any image, "
               "says READY if the temperature sensor on the EEPROM's bus "
               "answered when the BMC booted."]),
    "bus": dict(
        means="The EEPROM's bus does not work: transfers time out, or "
              "nothing on it answers, the temperature sensor included. The "
              "cause can be at the EEPROM all the same: a part that holds "
              "a line, or a solder bridge at its pins 5, 6 and 7.",
        check=["The clock (pin 6) and the data line (pin 5) of the EEPROM "
               "at rest: both must be at 3.3 V.",
               "A line at 0 V: a short, or a part that holds it because a "
               "reset of the BMC cut a transfer. Take the board's power "
               "away and put it back: `bmc reboot` does not free it.",
               "Both at 3.3 V: pins 5 and 6 are bridged, with no resistance "
               "between them when the power is off; or the lines do not "
               "reach the MCU, whose own pull-ups keep its pins high; or "
               "neither part has its supply."]),
    "absent": dict(
        means="No EEPROM answers where the firmware looks for it. Where "
              "the line above says that the temperature sensor answers, or "
              "0x56, the bus works, and the fault is between the bus and "
              "the part, or the part.",
        check=["Is the part fitted, pin 1 where it belongs?",
               "There must be 3.3 V on its pin 8 and 0 V on its pin 4.",
               "3.3 V at rest on its pins 6 and 5: a pin without it names "
               "the link between that pin and the bus.",
               "A part that answers at 0x56 and not at 0x57 is not a "
               "1 Mbit part: read its marking."]),
    "strap": dict(
        means="An EEPROM answers, at another address than 0x56: one of its "
              "two chip enable inputs reads low, or both do. An input that "
              "is open reads low. The address is 0x50, plus 4 if E2 is "
              "high, plus 2 if E1 is high.",
        check=["Pin 2 (E1) and pin 3 (E2) of the part: both must be at "
               "3.3 V.",
               "The pull-up of the pin that is not; a solder bridge to "
               "the pin beside it: 3 to 4 puts E2 low, 1 to 2 puts E1 at "
               "half the supply."]),
    "unstable": dict(
        means="The EEPROM answers, and transfers go wrong now and then, as "
              "they do when the signals of the bus are at their limit.",
        check=["The two pull-ups of the bus: with the power off, 4.7K "
               "from each line to pin 8 of the part.",
               "Pins 6 and 5 on a scope: the lines rise from 1 V to 2.3 V "
               "within 300 ns and rest at 3.3 V; and the supply on pin 8.",
               f"By hand, `i2c speed {BUS} 1` in the BMC's shell runs the "
               "bus at 100 kHz until the BMC is reset: a board that passes "
               "then has slow edges."]),
    "protected": dict(
        means="The EEPROM answered reads and refused a write, which is "
              "what the part does while its write control input (pin 7) is "
              "high: it acknowledges its address and not the data.",
        check=["Pin 7 of the part: it must be at 0 V.",
               "A pin 7 that is high has a solder bridge to pin 8 beside "
               "it. An open pin 7 still lets the part write, so a missing "
               "pull-down is not the cause."]),
    "write-failed": dict(
        means="The EEPROM took a write and the data is not there, or the "
              "read behind the write failed, or the bytes did not go "
              "back to ff.",
        check=["The marking of the part first: is it an M24M01?",
               "The supply on its pin 8 during a write, on a scope.",
               "Run again: the same wrong bytes each time are the part, "
               "other bytes each time the signals.",
               "`Verifying...` and then a read that failed, of bytes that "
               "read well later: the part writes for longer than the "
               "5 ms that the firmware waits."]),
}


class Run:
    """What one run knows, and its output: the terminal and the log"""

    def __init__(self, args, logpath):
        self.args, self.logpath = args, logpath
        self.log = open(logpath, "a")
        self.con = None
        self.answered = set()   # the bus addresses that gave data
        self.head = self.tail = b""     # its first 256 bytes, its last 4
        self.now = None         # what the last four bytes hold, if written
        self.asked = False      # Ctrl-C came while it was held back

    def say(self, line):
        """A line for the log and the terminal, where that is still there"""
        self.log.write(line + "\n")
        self.log.flush()
        try:
            print(line, flush=True)
        except OSError:     # nobody reads it any more: the run goes on
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())

    def tell(self, first, text, hang=8):
        """A paragraph: first, text wrapped behind it, the rest hanging"""
        for line in textwrap.wrap(text, 100, initial_indent=first,
                                  subsequent_indent=" " * hang,
                                  break_on_hyphens=False) or [first.rstrip()]:
            self.say(line)


def explain(x, key):
    """Under a failure: the entry key of EXPLAIN"""
    entry = EXPLAIN[key]
    x.tell(f"     What it means ({key}): ", entry["means"], 9)
    x.say("     What to check:")
    for check in entry["check"]:
        x.tell("       - ", check, 9)
    if x.now:
        x.tell("     Now: ", x.now, 9)
    x.say(f"     See: docs/eeprom-slt.md, \"{entry.get('see', CIRCUIT)}\"")


class Console:
    """The BMC's serial console of --tty, kept as a terminal would show
    it: the shell prints a log line over the prompt and what is typed,
    and then types both again. Nothing but clear() and run() writes to
    the port."""

    def __init__(self, port, logpath):
        import serial           # pyserial: --help and --explain need none
        self.port = serial.Serial(      # DTR as a terminal program has it
            port, 115200, timeout=0.05, write_timeout=1, exclusive=True)
        self.log = open(logpath, "ab")
        self.lines, self.line, self.col, self.rest = [], "", 0, ""
        self.heard = time.monotonic()
        self.seen = 0           # the lines that run() has looked at
        self.typed = False      # a line stands in the shell, not yet run
        self.again = 0          # lines that were typed a second time
        self.lost = None        # why nothing more is read or typed
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        """The thread that reads: it ends when the port is lost"""
        while not self.lost:
            try:
                new = self.port.read(4096)
                if new:
                    self.log.write(new)
                    self.log.flush()
                    self.show(self.rest + new.decode("ascii", "replace"))
                    self.heard = time.monotonic()
            except Exception as e:  # unplugged, or a log that cannot grow
                self.lost = str(e) or repr(e)

    def show(self, text):
        """Put text on the line: cursor moves, erasures and characters"""
        at = 0
        while at < len(text):
            m, c = CSI.match(text, at), text[at]
            if c == "\x1b" and not m and len(text) - at < 16:
                break                   # the rest of it is yet to come
            if m and m.group(2) == "D":
                self.col = max(0, self.col - int(m.group(1) or 1))
            elif m and m.group(2) == "H":
                self.col = 0
            elif m and m.group(2) in "JK":
                self.line = self.line[:self.col]
            elif c == "\n":
                self.lines.append(self.line)
                self.line, self.col = "", 0
            elif c == "\r":
                self.col = 0
            elif not m and c >= " ":
                self.line = self.line[:self.col].ljust(self.col) + c + \
                    self.line[self.col + 1:]
                self.col += 1
            at = m.end() if m else at + 1
        self.rest = text[at:]

    def wait(self, shown, seconds):
        """Until shown() holds, for seconds at most: whether it holds"""
        end = time.monotonic() + seconds
        while not shown() and time.monotonic() < end and not self.lost:
            time.sleep(POLL_S)
        return bool(shown())

    def type(self, keys):
        if self.lost:
            raise Fail(f"the console is lost: {self.lost}", "console")
        try:
            self.log.write(b"\n### " + time.strftime("%T").encode() +
                           b" >>> " + keys.replace(b"\x15\x0c", b"Ctrl-U "
                           b"Ctrl-L").replace(b"\r", b"Enter") + b"\n")
            self.log.flush()
            self.port.write(keys)
        except OSError as e:    # unplugged, or it takes no more bytes
            self.lost = str(e)
            raise Fail(f"the console is lost: {e}", "console") from None

    def quiet(self, note=""):
        """Wait until the port prints nothing: a BMC that boots logs"""
        if not self.wait(lambda: time.monotonic() - self.heard >= QUIET_S,
                         BOOT_S) and not self.lost:
            raise Fail(f"the port printed for {BOOT_S} s without a pause" +
                       note, "console")

    def clear(self):
        """The prompt on an empty line. Ctrl-U drops what is typed there
        and Ctrl-L has the shell print its prompt again: neither runs a
        line, in this shell or in another."""
        for seconds in (3, 5):
            mark = time.monotonic()
            self.type(b"\x15\x0c")
            if self.wait(lambda: self.heard > mark and self.line == PROMPT,
                         seconds):
                self.typed = False
                return
        shown = [text.strip() for text in self.lines[self.seen:] + [self.line]
                 if text.strip()]
        raise Fail("no new prompt of the BMC's shell: " + (
            f"the console shows `{shown[-1]}`" if shown else "nothing came") +
            "; only Ctrl-U and Ctrl-L were typed" * (not self.seen), "console")

    def run(self, line):
        """Type line in the BMC's shell, and Enter only once the shell
        shows it as it was typed: a character that the shell loses turns
        an offset into another one. Returns what the shell printed and
        the seconds that it took."""
        if len(line) > 60 or not line.isprintable() or \
                line.startswith("eeprom write") and line not in WRITES:
            raise ValueError(line)      # no line of this test: never typed
        for again in (False, True):
            if self.line != PROMPT or again:
                self.clear()
            self.again += again
            self.typed = True
            self.type(line.encode())
            if self.wait(lambda: self.line == PROMPT + line, ECHO_S):
                break
        else:
            self.clear()
            raise Fail(f"the shell did not show `{line}` as it was typed; "
                       "it was not run", "console")
        mark, began = len(self.lines), time.monotonic()
        self.type(b"\r")
        # Answered: the line as the shell ran it, and a prompt behind what
        # it printed. A log line in between brings a prompt of its own.
        done = self.wait(lambda: PROMPT + line in self.lines[mark:] and
                         self.line == PROMPT, ANSWER_S)
        seconds, self.typed = time.monotonic() - began, not done
        # Not in the rows of a hexdump: they show what the part holds as
        # text, which can read as a boot line
        if any(BOOTED.search(text) for text in self.lines[self.seen:]
               if not DUMPED.fullmatch(text)):
            # The rest of these lines, not to meet them again: the boot
            # loader's come first, and the banner after a pause
            self.wait(lambda: any(BANNER in text for text in
                                  self.lines[self.seen:]), ANSWER_S)
            self.quiet()
            self.seen = len(self.lines)
            raise Fail(f"the BMC printed its boot lines before `{line}` or "
                       "while it ran: it started or restarted", "console")
        if not done:
            why = self.lost or f"no answer of the shell within {ANSWER_S} s"
            self.lost = self.lost or f"`{line}` was not answered"
            raise Fail(f"`{line}`: {why}", "console")
        self.seen = len(self.lines)
        out = [text.rstrip() for text in
               self.lines[self.lines.index(PROMPT + line, mark) + 1:]
               if text.strip() and not text.startswith(PROMPT)
               and not LOGGED.search(text)]
        if any(REFUSED.search(text) for text in out):
            time.sleep(LATE_S)  # the driver's own error line comes late
        return out, seconds


def read(x, offset, count):
    """count bytes of the EEPROM from offset, as `eeprom read` prints
    them: a row for every 16, each with its offset"""
    out, seconds = x.con.run(f"eeprom read {EEPROM} {offset:#x} {count}")
    data = bytearray()
    for text in out:
        row = ROW.match(text)
        if row and int(row.group(1), 16) == offset + len(data):
            try:
                data += bytes.fromhex(row.group(2))
            except ValueError:  # garbled on the console: the count says so
                break
    if data:
        x.answered.add(0x56 + (offset >> 16))
    refused = [text for text in out if REFUSED.search(text)]
    if refused:
        raise Refused(refused[0], seconds)
    if len(data) != count:
        raise Fail(f"`eeprom read` of {count} bytes at {offset:#x} gave "
                   f"{len(data)}: the BMC says: {'; '.join(out[-2:])}",
                   "console")
    return bytes(data)


def answers(x, addr, register="0000", count=1):
    """Does a part at addr answer an ordinary read: None without `i2c`"""
    out, _ = x.con.run(f"i2c read {BUS} {addr:x} {register} {count}")
    if any("command not found" in text for text in out):
        return None
    return any(ROW.match(text) for text in out)


def find(x, e, offset):
    """No EEPROM answered the first read at offset: why, as a Fail"""
    try:
        read(x, offset, 16)
        return Fail(f"a read of the EEPROM failed and the next one did "
                    f"not: {e}", "unstable")
    except Refused as again:
        if min(e.seconds, again.seconds) >= HELD_S:
            return Fail(f"two reads of the EEPROM took {e.seconds:.1f} s "
                        f"and {again.seconds:.1f} s to fail: transfers on "
                        f"its bus time out; {e}", "bus")
    if offset:
        return Fail(f"0x56 answers and 0x57 does not: {e}", "absent")
    for addr, pins in STRAPS.items():
        there = answers(x, addr)
        if there:
            return Fail(f"an EEPROM answers at {addr:#x}, not at 0x56: "
                        f"{pins} low", "strap")
        if there is None:
            return Fail("nothing answers at 0x56; the firmware has no `i2c` "
                        "command, so the test cannot tell a part that is "
                        "missing from a wrong strap or a dead bus. `device "
                        "list tmp117@49` says whether the sensor on that bus "
                        "answered when the BMC booted", "absent")
    if answers(x, 0x49, "0f", 2):
        return Fail("nothing answers at 0x56; the temperature sensor at "
                    "0x49, on the same bus, does", "absent")
    return Fail("nothing on the bus answers, the temperature sensor at "
                "0x49 included", "bus")


def check_read(x):
    """Read 256 bytes at each end of the EEPROM, twice"""
    got = []
    for offset in ENDS:
        addr = 0x56 + (offset >> 16)
        try:
            got.append(read(x, offset, 256))
            again = read(x, offset, 256)
        except Refused as e:
            if addr in x.answered:
                raise Fail(f"0x{addr:x} answered, and then a read at "
                           f"{offset:#x} failed: {e}", "unstable") from None
            raise find(x, e, offset) from None
        if again != got[-1]:
            at = next(n for n in range(256) if again[n] != got[-1][n])
            raise Fail(f"two reads of 256 bytes at {offset:#x} differ, with "
                       f"nothing written between them: at {offset + at:#x} "
                       f"{got[-1][at]:02x}, then {again[at]:02x}", "unstable")
    x.head, x.tail = got[0], got[1][-4:]
    if x.tail != BLANK:
        x.tell("  note  ", "the last 4 bytes of the EEPROM hold "
               f"{x.tail.hex(' ')}: " + (
                   "the marker of a run with --write that was cut off, "
                   "which the next such run removes" if marked(x.tail) else
                   "not ff, and not this test's marker"))
    return ("0x56 and 0x57 answer; 256 bytes at each end read the same "
            "twice; offset 0 " + holds(x.head))


def holds(head):
    """What the EEPROM holds at its start, in words"""
    if head.startswith(b"TlvInfo\0"):
        return ("begins with a TlvInfo header (version "
                f"{head[8]}, length {int.from_bytes(head[9:11], 'big')})")
    if head == b"\xff" * 256:
        return "is blank (ff)"
    return (f"holds other data: {256 - head.count(0xff)} of the first 256 "
            f"bytes are not ff; it begins {head[:8].hex(' ')}")


def marked(data):
    """Is data the marker, or what a write of it that was cut leaves"""
    return data != BLANK and all(byte in (0xff, mark)
                                 for byte, mark in zip(data, MARK))


def write(x, data):
    """Write data, the marker or ff, to the last four bytes; and read
    them back, which the BMC's own `Verify OK` does not replace"""
    out, _ = x.con.run(WRITES[data == BLANK])
    if "Verify OK" not in out:
        raise Fail(f"the write of {data.hex(' ')} at {SCRATCH:#x}: the BMC "
                   f"says: {'; '.join(out[1:])}", "protected" if any(
                       "write failed" in text for text in out) else
                   "write-failed")
    try:
        got = read(x, SCRATCH, 4)
    except Refused as e:
        raise Fail(f"the read behind a write: {e}", "write-failed") from None
    if got != data:
        raise Fail(f"{SCRATCH:#x} holds {got.hex(' ')} after a write of "
                   f"{data.hex(' ')} that the BMC verified", "write-failed")


MAY_HOLD = ("THE LAST 4 BYTES OF THE EEPROM MAY HOLD THE MARKER "
            f"{MARK.hex(' ')}: ")
AGAIN = "Run again with --write: it first tries to remove its own marker."


def check_write(x):
    """Write the marker to the last four bytes of the EEPROM, read it
    back, write ff, read that back"""
    before, held = read(x, ALIAS, 4), read(x, SCRATCH, 4)
    if held != x.tail:
        raise Fail(f"the last 4 bytes read {x.tail.hex(' ')} and now "
                   f"{held.hex(' ')}, with nothing written between",
                   "unstable")
    if held != BLANK and not marked(held):
        return None, (f"the last 4 bytes of the EEPROM hold {held.hex(' ')}: "
                      "not blank and not this test's marker; nothing was "
                      "written. docs/eeprom-slt.md, \"Step 2: write and put "
                      "back\", has the line that makes them blank")
    # An old marker is made blank first, so that the new one is a change
    steps = (BLANK,) * (held != BLANK) + (MARK, BLANK)
    held_back = signal.signal(signal.SIGINT,
                              lambda *_: setattr(x, "asked", True))
    took, x.now = 0, MAY_HOLD + "the run did not get to its end. " + AGAIN
    try:
        for data in steps:
            write(x, data)
            took += 1
        x.now = ("The last 4 bytes of the EEPROM read blank again. Nothing "
                 "else was written.")
    except Exception as e:      # whatever it is: what is there now?
        x.now = aftermath(x, e, before, held, took)
        raise
    finally:
        signal.signal(signal.SIGINT, held_back)
    return (f"the last 4 bytes took {MARK.hex(' ')} and then ff, each "
            "read back" + ", after the marker of an earlier run was "
            "removed" * (held != BLANK)), None


def aftermath(x, e, before, held, took):
    """After a write failed with e, behind took that did not: what the
    EEPROM holds now, from reads and not from what the test meant to
    do. A refusal counts as write control only while no write arrived."""
    key = getattr(e, "key", None)
    try:
        first = now = read(x, SCRATCH, 4)
        if now != BLANK:
            x.con.run(WRITES[1])
            now = read(x, SCRATCH, 4)
        after = read(x, ALIAS, 4)
        if after != before:     # twice, before it is said in capitals
            after = read(x, ALIAS, 4)
    except Exception:
        if key == "protected":
            e.key = "unstable"  # nothing is known of the bytes
        return MAY_HOLD + "the test could not check them. " + AGAIN
    if key == "protected" and (took or after != before or
                               not first == held == now):
        key = e.key = "unstable"    # one write arrived, one was refused
    if after != before:
        return (f"4 BYTES AT {ALIAS:#x} CHANGED FROM {before.hex(' ')} TO "
                f"{after.hex(' ')}: THE WRITE WENT TO ANOTHER ADDRESS. The "
                f"test does not touch them. The last 4 bytes read "
                f"{now.hex(' ')}.")
    if now != BLANK:
        return (f"THE LAST 4 BYTES OF THE EEPROM HOLD {now.hex(' ')}: a "
                "write of ff did not make them blank. ") + (
            AGAIN if marked(now) else "They are not this test's marker: "
            "another run will not write there.")
    if key == "protected":
        return "Nothing was written: the EEPROM refused the data."
    return "The last 4 bytes of the EEPROM read blank." + (
        " But the marker that was sent is not there: it may be elsewhere "
        "in the part.") * (key == "write-failed" and first == BLANK and
                           took == (held != BLANK))


def look(x):
    """Is the console the shell of a BMC, and has its firmware the
    command and the device"""
    try:
        x.con = Console(x.args.tty, os.path.join(
            os.path.dirname(x.logpath), "test-eeprom-console.log"))
    except (ImportError, AttributeError, TypeError):
        # None, another module of that name, or one too old for the lock
        raise Fail("--tty needs pyserial: pip install pyserial, or the "
                   "package python3-serial", None) from None
    except OSError as e:
        raise Fail(str(e), "console") from None
    x.con.quiet("; nothing was typed there")
    x.con.clear()
    x.con.quiet()       # a BMC that boots prints behind its first prompt
    x.con.seen = len(x.con.lines) or 1  # what it printed before: its boot
    x.say(f"  ok    the BMC's shell answers on {x.args.tty}")
    vpd = dict(text.split(": ", 1) for text in x.con.run("vpd show")[0]
               if ": " in text)
    x.say(f"  ok    firmware {vpd['BMC version']}, " +
          vpd.get("BMC board target", "of no board that it names")
          if "BMC version" in vpd else "  note  no version from `vpd show`")
    out, _ = x.con.run(f"eeprom size {EEPROM}")
    if out != [f"{SIZE} bytes"]:
        raise Fail(f"`eeprom size {EEPROM}`: the BMC says: " +
                   "; ".join(out), "image")
    x.say(f"  ok    the image has the eeprom command and a device {EEPROM} "
          f"of {SIZE} bytes")


def checks(x, done):
    """read, and write where it is asked for: a (verdict, name) each"""
    for name, check in [("read", lambda: (check_read(x), None))] + [
            ("write", lambda: check_write(x))] * x.args.write:
        began, key = time.monotonic(), None
        try:
            detail, skipped = check()
            verdict = "SKIP" if skipped else "PASS"
        except Fail as e:
            verdict, detail, key = "FAIL", str(e), e.key
        except KeyboardInterrupt:
            verdict, detail = "STOP", "interrupted"
        if x.asked and not key:     # a failure is not hidden behind it
            verdict, detail = "STOP", "interrupted; " + detail
        x.tell(f"{verdict} {name:<16} {time.monotonic() - began:6.1f} s  ",
               detail or skipped, 32)
        done.append((verdict, name))
        if key:
            explain(x, key)
        if verdict != "PASS":
            break
    if x.args.write and ("PASS", "read") not in done[-2:]:
        x.say("NOT RUN: write (read " + ("failed)" if done[0][0] == "FAIL"
                                         else "was interrupted)"))


def finish(x, done, began, ready):
    """The closing block, down to what was written: the exit status"""
    verdicts = [verdict for verdict, _ in done]
    if x.con and x.con.typed and not x.con.lost:
        try:
            x.con.clear()       # no line is left standing in the shell
        except (Fail, KeyboardInterrupt):
            pass
    cut = "STOP" in verdicts
    if ready:
        x.say("=== " + (f"INTERRUPTED during {done[-1][1]}" if cut else
                        "FAIL" if "FAIL" in verdicts else "INCOMPLETE"
                        if "SKIP" in verdicts else "PASS") + ": " +
              f"{' '.join(n for v, n in done if v == 'FAIL')} failed; " *
              ("FAIL" in verdicts) + f"{verdicts.count('PASS')} passed" +
              ", write skipped" * ("SKIP" in verdicts) +
              f", in {round(time.monotonic() - began)} s")
    x.tell("    ", x.now or "Nothing was written.")
    if verdicts == ["PASS"]:
        x.tell("    ", "The write path was not checked (write control, the "
               "write cycle): run again with --write." + " A blank EEPROM "
               "shows that it answers, not that data comes back right." *
               (x.head == b"\xff" * 256))
    if set(verdicts) == {"PASS"}:
        x.tell("    ", "A pass does not show everything: docs/eeprom-slt.md, "
               "\"What a pass does not show\".")
    if x.con and x.con.again:
        x.tell("    ", f"{x.con.again} line(s) had to be typed again: the "
               "console lost, mixed or held back characters.")
    if x.con and x.con.typed:
        x.tell("    ", "A LINE MAY BE LEFT TYPED IN THE BMC'S SHELL: the "
               "first key there must be Ctrl-C, not Enter.")
    x.say(f"    Log: {x.logpath}")
    return 130 if cut else 1 if "FAIL" in verdicts else \
        3 if not ready or "SKIP" in verdicts else 0


def main():
    ap = argparse.ArgumentParser(
        allow_abbrev=False, description=__doc__.split("\n\n")[0] +
        " docs/eeprom-slt.md has the procedure.")
    ap.add_argument("--explain", action="store_true",
                    help="print what is said under each kind of failure, "
                         "and exit")
    ap.add_argument("--write", action="store_true",
                    help="also check that a write holds: the last 4 bytes "
                         "of the EEPROM, only where they are blank or hold "
                         "this test's marker or a part of it, get the "
                         "marker and are made blank again")
    ap.add_argument("--tty", metavar="DEV",
                    help="the BMC's serial console, which every run needs")
    ap.add_argument("--log-dir", metavar="DIR",
                    help="where the logs are kept (default: a new directory)")
    args = ap.parse_args()
    if args.explain:
        x = Run(args, os.devnull)
        for name in EXPLAIN:
            explain(x, name)
            x.say("")
        return 0
    if not args.tty:
        ap.error("--tty DEV is missing, the BMC's serial console: the test "
                 "types its commands in the BMC's shell there")
    try:
        log_dir = args.log_dir or tempfile.mkdtemp(
            prefix=time.strftime("test-eeprom-%Y%m%d-%H%M%S-"))
        os.makedirs(log_dir, exist_ok=True)
        x = Run(args, os.path.join(log_dir, "test-eeprom-results.log"))
    except OSError as e:
        ap.error(f"the logs: {e}")
    x.say(f"=== {time.strftime('%F %T')} test-eeprom {args.tty}, the "
          "identity EEPROM of an Atlantis SLT board: read" +
          " and write" * args.write)
    x.say(f"    Log: {x.logpath}")
    done, ready, began = [], True, time.monotonic()
    try:
        x.say("First, a look that writes nothing:")
        look(x)
        checks(x, done)
    except Fail as e:
        ready = False
        x.tell("=== NOT READY: ", str(e))
        if e.key:
            explain(x, e.key)
    except KeyboardInterrupt:
        x.say("")
        done.append(("STOP", "the look"))
    except Exception:           # not a fault of any board
        x.log.write(traceback.format_exc())
        x.say("FAIL: the test itself fell over; the log has where")
        done.append(("FAIL", "the test"))
    return finish(x, done, began, ready)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
