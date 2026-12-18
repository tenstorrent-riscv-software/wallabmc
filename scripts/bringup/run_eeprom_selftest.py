#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Check scripts/bringup/test-eeprom.py itself, without a board.

Each case of CASES starts a simulated board (eeprom_sim.py), healthy or
with a fault, or none where the test needs none, runs test-eeprom.py as
a person would, and compares what the run said and left behind with what
the case expects: the exit status, the verdict lines, the names of the
explanations, a few words that a person acts on, the lines that the
board's shell ran, the writes that the EEPROM took, every byte of it
afterwards, and that no line is left typed in the shell. The sentences
of the test are not compared whole: they can change. Every explanation
of test-eeprom.py and every fault of eeprom_sim.py must have a case with
a board.

With --qemu ELF the cases that can run there run against WallaBMC on
QEMU in place of the simulated board: an image built with
sim/test-devices, see boards/qemu_cortex_m3.md. That is Zephyr's own
shell and its AT24 driver, and the test must say the same of both.

This tests the test, not a board. The test needs pyserial for the
console: where it is missing, only the cases without a console are run.
"""
import argparse
import collections
import importlib.util
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tty

HERE = os.path.dirname(os.path.abspath(__file__))
TEST = os.path.join(HERE, "test-eeprom.py")
SIM = os.path.join(HERE, "eeprom_sim.py")
SIZE, SCRATCH, ALIAS, MARK = 0x20000, 0x1fffc, 0xfffc, b"WBMC"
LIMIT_S = 120       # the longest that one run of the test may take
# What said() keeps of a run: the verdict lines, the names of the
# explanations, the check that was not run and the closing word
SAID = re.compile(r"^(?:PASS|FAIL|SKIP|STOP) \S+|^ +What it means \([\w-]+\)|"
                  r"^NOT RUN: \w+|^=== [A-Z]+(?: [A-Z]+)*", re.M)
# Every line that the test may run in the BMC's shell
KNOWN = re.compile(
    r"vpd show|eeprom size eeprom@56|eeprom read eeprom@56 0x[0-9a-f]+ "
    r"(?:256|16|4)|eeprom write eeprom@56 0x1fffc (?:0x57 0x42 0x4d 0x43|"
    r"0xff 0xff 0xff 0xff)|i2c read i2c@40005800 (?:5[420] 0000 1|49 0f 2)")
# The faults that the firmware's test bus has as well, by the same names
ON_QEMU = {"absent", "notmp", "dead", "at", "nohigh", "flaky", "wp", "write",
           "alias"}
with open(os.path.join(HERE, "..", "..", "docs", "eeprom-slt.md")) as doc:
    HEADINGS = re.findall(r"^## (.*)$", doc.read(), re.M)


class Bad(Exception):
    """A case did not go as it expects: what was different"""


def rows(cells):
    """The rows of 16 bytes of cells that are not ff, by offset"""
    return {offset: bytes(cells[offset:offset + 16])
            for offset in range(0, len(cells), 16)
            if cells[offset:offset + 16] != b"\xff" * 16}


class Sim:
    """A simulated board in a process of its own, its EEPROM in a file"""

    def __init__(self, case, tmp):
        self.path = os.path.join(tmp, "eeprom")
        cells = bytearray(b"\xff" * SIZE)
        for offset, data in case.holds.items():
            cells[offset:offset + len(data)] = data
        with open(self.path, "wb") as f:
            f.write(cells)
        self.sim = subprocess.Popen(
            [sys.executable, SIM, "--eeprom", self.path] + case.sim.split(),
            stdout=subprocess.PIPE, bufsize=0)
        try:
            found = re.fullmatch(rb"console (\S+)\n",
                                 self.sim.stdout.readline())
            if not found:
                raise Bad(f"eeprom_sim.py {case.sim} did not start")
        except BaseException:
            self.end()
            raise
        self.tty, self.ran = found.group(1).decode(), "\n"
        self.lost = bool({"cut", "halts"} & set(case.sim.split()))

    def printed(self, text):
        """The simulator has printed a line that begins with text"""
        while select.select([self.sim.stdout], [], [], 0.05)[0]:
            more = os.read(self.sim.stdout.fileno(), 4096).decode()
            if not more:
                raise Bad("eeprom_sim.py ended")
            self.ran += more
        return "\n" + text in self.ran

    def left(self):
        """End the simulator: what the EEPROM holds, the writes that it
        took and the lines that its shell ran. Enter on its console
        first: a line that the test left typed there would run."""
        self.printed("")        # all that it ran for the test
        ran, end = len(self.ran), time.monotonic() + 1
        with open(self.tty, "wb", buffering=0) as console:
            console.write(b"\r")
        while "\nran " not in self.ran[ran - 1:] and time.monotonic() < end:
            self.printed("")
        if ("\nran \n" in self.ran[ran - 1:]) == self.lost:
            raise Bad("Enter on the board's console after the run: " +
                      (self.ran[ran:].strip() or "nothing ran"))
        self.end()
        with open(self.path, "rb") as f:
            return rows(f.read()), self.ran.count("\nwrote "), self.ran[:ran]

    def end(self):
        self.sim.kill()
        self.sim.wait()
        self.sim.stdout.close()


class Qemu:
    """WallaBMC on QEMU with the test bus of sim/test-devices, its console
    on a pseudo-terminal: one for all cases, given its faults in its
    shell with `fakei2c`. What its shell ran is not seen: that, and a
    line left typed, are for the simulated board to show."""
    proc = tty = None

    def __init__(self, case, tmp):
        out = self.type(["fakei2c ok", "fakei2c blank"] + [
            f"eeprom write eeprom@56 {offset + at:#x} " +
            " ".join(f"{byte:#04x}" for byte in data[at:at + 8])
            for offset, data in case.holds.items()
            for at in range(0, len(data), 8)] + ["fakei2c ok"] + [
            "fakei2c " + word.replace("=", " ") for word in case.sim.split()])
        if re.search("unknown fault|not a number|write failed|Verify failed|"
                     "not found", out):
            raise Bad("the firmware did not take what the case sets up")

    @classmethod
    def start(cls, elf):
        cls.proc = subprocess.Popen(
            ["qemu-system-arm", "-M", "lm3s6965evb", "-display", "none",
             "-monitor", "none", "-serial", "pty", "-kernel", elf, "-net",
             "nic,model=stellaris", "-net", "user"], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True)
        first = cls.proc.stdout.readline()
        found = re.search(r"/dev/pts/\d+", first)
        time.sleep(5)       # its boot, and the lines that it logs then
        if not found or cls.proc.poll() is not None:
            cls.proc.kill()
            sys.exit("QEMU did not start with a pseudo-terminal for its "
                     "console: " + (first + cls.proc.communicate()[0]).strip())
        cls.tty = found.group(0)

    def type(self, lines):
        """Type lines in the shell, slowly, and return what it printed"""
        fd = os.open(self.tty, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(fd)
        out = b""
        try:
            for line in [""] + lines:
                for key in (line + "\r").encode():
                    os.write(fd, bytes([key]))
                    time.sleep(0.003)
                while select.select([fd], [], [], 0.3)[0]:
                    out += os.read(fd, 65536)
        finally:
            os.close(fd)
        return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out.decode(
            "ascii", "replace")).replace("\r", "")

    def left(self):
        """What the EEPROM holds: the three pages where a case can leave
        something and the count of pages that are not blank, which
        together are every byte; and the writes that it took"""
        places = (0, ALIAS - ALIAS % 256, SIZE - 256)
        out = self.type(["fakei2c", "fakei2c ok"] + [
            f"eeprom read eeprom@56 {offset:#x} 256" for offset in places])
        found = re.findall(r"^([0-9A-F]{8}): (.{49})\|", out, re.M)
        counts = re.search(r"(\d+) writes, (\d+) pages not blank", out)
        if len(found) != 16 * len(places) or not counts:
            raise Bad("the firmware's shell did not answer afterwards")
        cells = bytearray(b"\xff" * SIZE)
        for offset, text in found:
            cells[int(offset, 16):int(offset, 16) + 16] = bytes.fromhex(text)
        if len({offset // 256 for offset in rows(cells)}) != int(counts[2]):
            raise Bad(f"{counts[2]} pages of the EEPROM are not blank")
        return rows(cells), int(counts[1]), ""


def run(tty_name, tmp, line, stop, board):
    """Run test-eeprom.py with the command line, where TTY stands for the
    board's console and LOGS for a directory: its exit status and what
    it printed. It gets a Ctrl-C once the board has printed a line that
    begins with stop."""
    argv = [sys.executable, TEST]
    for word in line.replace("LOGS", os.path.join(tmp, "logs")).split():
        argv += ["--tty", tty_name] if word == "TTY" else [word]
    with subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            env=dict(os.environ, TMPDIR=tmp)) as test:
        try:
            end = time.monotonic() + LIMIT_S
            while stop and test.poll() is None and time.monotonic() < end:
                if board.printed(stop):
                    test.send_signal(signal.SIGINT)
                    break
            return test.communicate(timeout=LIMIT_S)[0], test.returncode
        except BaseException:
            test.kill()
            raise


def said(out):
    """A run's output reduced to what a case expects of it, as
    ["FAIL read", "(absent)", "NOT RUN: write", "=== FAIL"]"""
    return [line.strip().replace("What it means ", "")
            for line in SAID.findall(out)]


def check(case, qemu):
    """Run one case; raises Bad where it is not as the case expects"""
    tmp = tempfile.mkdtemp(prefix="eeprom-selftest-")
    fds = os.openpty()      # a console that nobody is behind
    board = None
    try:
        if case.sim is not None:
            board = (Qemu if qemu else Sim)(case, tmp)
        out, status = run(board.tty if board else os.ttyname(fds[1]), tmp,
                          case.test, case.stop, board)
        if "Traceback" in out or "fell over" in out:
            raise Bad("test-eeprom.py fell over: " +
                      out.strip().split("\n")[-1])
        keys = b""
        while select.select([fds[0]], [], [], 0)[0]:
            keys += os.read(fds[0], 4096)
        if keys.strip(b"\x15\x0c"):
            raise Bad(f"it typed {keys!r} on a console that showed no "
                      "prompt of a BMC")
        if said(out) != case.said:
            raise Bad(f"it said {said(out)}, expected {case.said}")
        if status != case.status:
            raise Bad(f"exit status {status}, expected {case.status}")
        text = " ".join(out.split())
        for datum in case.data:
            if datum not in text:
                raise Bad(f"its output lacks: {datum}")
        for words in ("typed again", "LEFT TYPED"):
            if words in text and not any(words in d for d in case.data):
                raise Bad(f"its output has: {words}")
        for name in re.findall(r'docs/eeprom-slt\.md, "([^"]+)"', text):
            if name not in HEADINGS:
                raise Bad(f"docs/eeprom-slt.md has no heading \"{name}\"")
        log = re.search(r"^    Log: (.+)$", out, re.M)
        if log:
            with open(log.group(1)) as f:
                if said(f.read()) != case.said or tmp not in log.group(1):
                    raise Bad(f"{log.group(1)} does not say the same")
        if board:
            holds, writes, ran = board.left()
            cells = bytearray(b"\xff" * SIZE)
            for offset, data in {**case.holds, **case.leaves}.items():
                cells[offset:offset + len(data)] = data
            if holds != rows(cells):
                raise Bad(f"the EEPROM was left with {holds}, expected "
                          f"{rows(cells)}")
            if writes != case.writes:
                raise Bad(f"the EEPROM took {writes} writes, expected "
                          f"{case.writes}")
            for line in re.findall(r"^ran (.*)$", ran, re.M):
                if not KNOWN.fullmatch(line) or case.never is not None and \
                        line.startswith(case.never):
                    raise Bad(f"the shell of the board ran `{line}`")
    finally:
        if isinstance(board, Sim):
            board.end()
        for fd in fds:
            os.close(fd)
        shutil.rmtree(tmp, ignore_errors=True)


# One run of test-eeprom.py against one simulated board, and what it must
# give:
#   sim     the board's faults; None: no board, a console nobody is behind
#   test    its command line; TTY is the board's console
#   status  the exit status
#   said    the output, as said() reduces it
#   data    a few words that the output must have as well
#   holds   what the EEPROM holds before the run, by offset; the rest is ff
#   leaves  what the run changes of that, by offset
#   writes  the writes that the EEPROM takes
#   never   how a line begins that the board's shell must not have run,
#           of those that the test may run: "" is any line
#   stop    Ctrl-C for the test once the board has printed this
# The faults nack=N and flaky=N count reads of 16 bytes or fewer: the
# check read makes 1 to 64, the reads before a write are 65 and 66, the
# BMC's own read behind the write of the marker is 67 and the test's 68.
# reset=N counts the lines entered: 5 is the first read at the upper
# address, 11 the write of ff.
Case = collections.namedtuple(
    "Case", "name what sim test status said data holds leaves writes never "
    "stop", defaults=((), {}, {}, 0, None, None))
RO, RW = "TTY", "--write TTY"
READ, BOTH = ["PASS read", "=== PASS"], ["PASS read", "PASS write", "=== PASS"]
NOTHING, BLANK_AGAIN = "Nothing was written.", "read blank again"
NO_PROMPT = ["=== NOT READY", "(console)"]


def no_eeprom(key):
    return ["FAIL read", f"({key})", "NOT RUN: write", "=== FAIL"]


def no_write(key):
    return ["PASS read", "FAIL write", f"({key})", "=== FAIL"]


CASES = [
    Case("healthy", "a blank EEPROM on a healthy board: nothing is written",
         "", RO, 0, READ, ["offset 0 is blank (ff)", NOTHING, "A blank EEPROM",
                           "write path was not checked",
                           "\"What a pass does not show\""]),
    Case("write", "the same with --write: two writes, and blank again", "",
         RW, 0, BOTH, ["took 57 42 4d 43 and then ff", BLANK_AGAIN,
                       "\"What a pass does not show\""], writes=2),
    # The row at 0x10 reads `*** Booting ` in the BMC's hexdump: no restart
    Case("identity", "an EEPROM with an identity keeps every byte of it", "",
         RW + " --log-dir LOGS", 0, BOTH,
         ["TlvInfo header (version 1, length 5)", BLANK_AGAIN,
          "logs/test-eeprom-results.log"],
         holds={0: b"TlvInfo\0\x01\x00\x05\xfe\x03\x12\x34\x56",
                0x10: b"12345***Booting "}, writes=2),
    Case("other-data", "an EEPROM that starts with something else", "", RO, 0,
         READ, ["holds other data: 3 of the first 256", "begins 01 02 03 ff"],
         holds={0: b"\x01\x02\x03"}),
    Case("marker-left", "the marker of a run that was cut off: a note", "",
         RO, 0, READ, ["the marker of a run with --write", NOTHING],
         holds={SCRATCH: MARK}),
    Case("marker-gone", "--write removes that marker first", "", RW, 0, BOTH,
         ["an earlier run was removed", BLANK_AGAIN], holds={SCRATCH: MARK},
         leaves={SCRATCH: b"\xff" * 4}, writes=3),
    Case("half-marker", "a marker that was cut in mid-write is known too",
         "", RW, 0, BOTH, [BLANK_AGAIN], holds={SCRATCH: b"W\xffM\xff"},
         leaves={SCRATCH: b"\xff" * 4}, writes=3),
    Case("scratch-used", "the last four bytes hold data: nothing is written",
         "", RW, 3, ["PASS read", "SKIP write", "=== INCOMPLETE"],
         ["hold 57 42 4d 00", "not ff, and not this test's marker", NOTHING],
         holds={SCRATCH: b"WBM\0"}),
    Case("interrupt", "Ctrl-C while the marker is in: it is removed first",
         "", RW, 130, ["PASS read", "STOP write", "=== INTERRUPTED"],
         [BLANK_AGAIN], writes=2, stop="wrote "),
    Case("stop-read", "Ctrl-C while a line of read stands typed: it is "
         "cleared", "deaf=25", RW, 130,
         ["STOP read", "NOT RUN: write", "=== INTERRUPTED"],
         [NOTHING, "read was interrupted"], never="eeprom read",
         stop="lost "),
    Case("typed", "a line that somebody left typed in the shell is not run",
         "typed", RW, 0, BOTH, writes=2),
    Case("drop", "a character lost from the offset of a write: typed again",
         "drop", RW, 0, BOTH, ["1 line(s) had to be typed again"], writes=2),
    Case("deaf", "a shell that loses a character of every line: none is run",
         "deaf=7", RW, 3, NO_PROMPT,
         ["did not show `vpd show` as it was typed",
          "1 line(s) had to be typed again"], never=""),
    Case("chatty", "log lines in, behind and after every line typed",
         "chatty", RW, 0, BOTH, writes=2),
    Case("split", "a prompt that comes in two pieces", "split", RW, 0, BOTH,
         writes=2),
    Case("other", "the console of something else: only two keys go there",
         "other", RW, 3, NO_PROMPT, ["the console shows `=>`",
                                     "only Ctrl-U and Ctrl-L were typed"],
         never=""),
    Case("halts", "a BMC that halts: what its console shows last", "halts",
         RW, 3, NO_PROMPT, ["the console shows `[00:00:07.120,000] <err> "
                            "wallabmc: Halting system!`"]),
    Case("booting", "a BMC that still boots: the test waits, and passes",
         "noisy=8000", RW, 0, BOTH, writes=2),
    Case("noisy", "a console that does not stop printing: nothing is typed",
         "noisy=60000", RW, 3, NO_PROMPT,
         ["without a pause; nothing was typed"], never=""),
    Case("no-console", "a console that nobody is behind", None, RW, 3,
         NO_PROMPT, ["nothing came", "only Ctrl-U and Ctrl-L were typed"]),
    Case("no-port", "a --tty that is not there", None, "--tty /nonexistent",
         3, NO_PROMPT, ["could not open port"]),
    Case("restart", "a BMC that restarts in mid-run", "reset=5", RW, 1,
         no_eeprom("console"), ["it started or restarted"]),
    Case("restart-marked", "a BMC that restarts while the marker is in",
         "reset=11", RW, 1, no_write("console"),
         ["before `eeprom write eeprom@56 0x1fffc 0xff 0xff 0xff 0xff`",
          "it started or restarted", "EEPROM read blank."], writes=2),
    Case("cut", "the console is lost while the marker is in", "cut", RW, 1,
         no_write("console"),
         ["MAY HOLD THE MARKER 57 42 4d 43", "A LINE MAY BE LEFT TYPED"],
         leaves={SCRATCH: MARK}, writes=1),
    Case("no-commands", "a firmware without the commands", "no-commands", RW,
         3, ["=== NOT READY", "(image)"], ["eeprom: command not found"]),
    Case("no-i2c", "no EEPROM, and a firmware without the i2c command",
         "absent no-i2c", RW, 1, no_eeprom("absent"), ["no `i2c` command"]),
    Case("absent", "no EEPROM on a bus that works", "absent", RW, 1,
         no_eeprom("absent"), ["the temperature sensor at 0x49", NOTHING]),
    Case("nobody", "nobody on the bus", "absent notmp", RW, 1,
         no_eeprom("bus"), ["nothing on the bus answers"]),
    Case("held", "a bus that is held: no i2c line is typed", "dead=450", RW,
         1, no_eeprom("bus"), ["transfers on its bus time out"], never="i2c"),
    Case("e1-low", "the chip enable input E1 low", "at=0x54", RW, 1,
         no_eeprom("strap"), ["answers at 0x54", "E1 (pin 2) reads low"]),
    Case("e2-low", "E2 low, without --write: no word of write", "at=0x52",
         RO, 1, ["FAIL read", "(strap)", "=== FAIL"],
         ["answers at 0x52", "E2 (pin 3) reads low"]),
    Case("both-low", "both chip enable inputs low", "at=0x50", RW, 1,
         no_eeprom("strap"), ["answers at 0x50", "(pins 2 and 3) read low"]),
    Case("half", "a part of half the size", "nohigh", RW, 1,
         no_eeprom("absent"), ["0x56 answers and 0x57 does not"]),
    Case("flaky", "reads that differ", "flaky=3", RW, 1,
         no_eeprom("unstable"), ["differ", "at 0x10 ff, then fe", NOTHING]),
    Case("refused-rows", "a read that is refused behind its first rows",
         "nack=5", RW, 1, no_eeprom("unstable"),
         ["0x56 answered, and then a read at 0x0 failed"]),
    Case("refused-high", "one refused read at the upper address: no small "
         "part", "nack=33", RW, 1, no_eeprom("unstable"),
         ["the next one did not"]),
    Case("gate", "the read before a write differs: nothing is written",
         "flaky=66", RW, 1, no_write("unstable"),
         ["read ff ff ff ff and now fe ff ff ff", NOTHING]),
    Case("refused-back", "the test's own read behind a write is refused",
         "nack=68", RW, 1, no_write("write-failed"),
         ["the read behind a write", "EEPROM read blank."], writes=2),
    Case("read-back", "the BMC verifies a write and the test reads another",
         "flaky=68", RW, 1, no_write("write-failed"),
         ["holds 56 42 4d 43 after a write of 57 42 4d 43 that the BMC",
          "EEPROM read blank."], writes=2),
    Case("protected", "write control high", "wp", RW, 1,
         no_write("protected"),
         ["Now: Nothing was written: the EEPROM refused the data"]),
    Case("unread", "a refused write, and then the bytes cannot be read",
         "wp nack=67", RW, 1, no_write("unstable"),
         ["MAY HOLD THE MARKER 57 42 4d 43: the test could not check"]),
    Case("marker-kept", "write control high over the marker of a run", "wp",
         RW, 1, no_write("protected"),
         ["THE LAST 4 BYTES OF THE EEPROM HOLD 57 42 4d 43: a write of ff"],
         holds={SCRATCH: MARK}),
    Case("locks", "a write refused behind one that arrived, and a Ctrl-C "
         "that does not hide it", "locks", RW, 1, no_write("unstable"),
         ["THE LAST 4 BYTES OF THE EEPROM HOLD 57 42 4d 43: a write of ff"],
         leaves={SCRATCH: MARK}, writes=1, stop="wrote "),
    Case("slow", "a write cycle that outlasts the firmware's wait",
         "write=40", RW, 1, no_write("write-failed"),
         ["EEPROM read failed (err -5)", "EEPROM read blank."], writes=2),
    Case("elsewhere", "a write that arrives nowhere that the test reads",
         "alias", RW, 1, no_write("write-failed"),
         ["is not there: it may be elsewhere in the part"],
         holds={ALIAS: MARK}, writes=1),
    Case("alias", "a write that lands in the other half", "alias", RW, 1,
         no_write("write-failed"),
         ["Verify failed", "4 BYTES AT 0xfffc CHANGED FROM ff ff ff ff TO 57",
          "The last 4 bytes read ff ff ff ff."],
         leaves={ALIAS: MARK}, writes=1),
    Case("explain", "--explain needs no board", None, "--explain", 0,
         ["(console)", "(image)", "(bus)", "(absent)", "(strap)",
          "(unstable)", "(protected)", "(write-failed)"]),
    Case("no-tty", "a command line without --tty", None, "--write", 2, [],
         ["--tty DEV is missing"]),
]


def module(path):
    """A script, loaded for what it defines"""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("script", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def uncovered():
    """The explanations and the faults that no case with a board tries"""
    boards = [case for case in CASES if case.sim is not None]
    names = {name for case in boards for name in case.said}
    faults = {word.partition("=")[0] for case in boards
              for word in case.sim.split()}
    return [f"no case for the explanation {key}"
            for key in module(TEST).EXPLAIN if f"({key})" not in names] + [
        f"no case for the fault {form}" for form in module(SIM).FAULTS
        if form.partition("=")[0] not in faults]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cases", nargs="*", metavar="CASE",
                    help="the cases to run (default: all)")
    ap.add_argument("--list", action="store_true", help="name the cases")
    ap.add_argument("--qemu", metavar="ELF",
                    help="run the cases that it can take against this "
                         "image on QEMU, in place of the simulated board")
    args = ap.parse_args()
    known = {case.name: case for case in CASES}
    if args.list:
        for case in CASES:
            print(f"{case.name:<15}{case.what}")
        return 0
    if set(args.cases) - set(known):
        ap.error("unknown case: " + " ".join(set(args.cases) - set(known)))
    cases, notes = [known[name] for name in args.cases] or CASES, []
    if args.qemu:
        fit = [case for case in cases if case.sim is not None and not
               case.stop and {word.partition("=")[0]
                              for word in case.sim.split()} <= ON_QEMU]
        if args.cases and len(fit) < len(cases):
            ap.error("not for --qemu: " + " ".join(
                case.name for case in cases if case not in fit))
        notes, cases = [f"{len(cases) - len(fit)} are not for QEMU"] * (
            len(fit) < len(cases)), fit
    if importlib.util.find_spec("serial") is None:
        if args.qemu:
            ap.error("--qemu needs pyserial: pip install pyserial")
        fit = [case for case in cases if "tty" not in case.test.lower()]
        notes, cases = [f"{len(cases) - len(fit)} left for want of "
                        "pyserial"] * (len(fit) < len(cases)), fit
    for number in signal.SIGINT, signal.SIGTERM, signal.SIGHUP:
        signal.signal(number, signal.default_int_handler)
    bad = [] if args.cases or args.qemu else uncovered()
    notes += [f"{len(bad)} BAD above for want of a case"] * bool(bad)
    for line in bad:
        print(f"BAD   {line}")
    try:
        if args.qemu:
            Qemu.start(args.qemu)
        for case in cases:
            try:
                check(case, args.qemu)
                print(f"ok    {case.name}: {case.what}", flush=True)
            except (Bad, OSError, subprocess.SubprocessError) as e:
                bad.append(case.name)
                print(f"BAD   {case.name}: {case.what}: {e}", flush=True)
    finally:
        if Qemu.proc:
            Qemu.proc.terminate()
            Qemu.proc.wait()
    print("; ".join([f"=== {len(cases) - len(set(bad) & set(known))} of "
                     f"{len(cases)} cases are as expected"] + notes))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
