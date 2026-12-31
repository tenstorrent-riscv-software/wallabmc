#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Check the EEPROM checks of scripts/bringup/board-test.py, without a board.

Each case of CASES starts a simulated board (eeprom_sim.py), healthy or
with a fault, or none where the script needs none, runs board-test.py
against its console as a person would, with the case's answers at its
prompts, and compares what the run said and left behind with what the
case expects: the exit status, the results of each check in their order,
a few words that a person acts on, how the checks stand in the status
file, the lines that the board's shell ran, the writes that the EEPROM
took, every byte of it afterwards, and that no line is left typed in the
shell. The sentences of the checks are not compared whole: they can
change. Every fault of eeprom_sim.py must have a case. Every line with
which a case's EEPROM check fails or is skipped for a cause must have
the words of a row of the table "When a check fails" of
docs/eeprom-slt.md, and every row a case.

With --qemu ELF the cases that can run there run against WallaBMC on
QEMU in place of the simulated board: an image built with
sim/test-devices, see boards/qemu_cortex_m3.md. That is Zephyr's own
shell and its AT24 driver, and the checks must say the same of both.

This tests the checks, not a board.
"""
import argparse
import collections
import importlib.util
import json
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
TEST = os.path.join(HERE, "board-test.py")
SIM = os.path.join(HERE, "eeprom_sim.py")
SIZE, SCRATCH, ALIAS, MARK = 0x20000, 0x1fffc, 0xfffc, b"WBMC"
LIMIT_S = 180       # the longest that one run of the script may take
# The checks by the names that the cases use, from their titles
CHECKS = {"read": "EEPROM eeprom0 (M24M01 U24) read at both ends",
          "write": "EEPROM eeprom0 (M24M01 U24) last 4 bytes written and made "
                   "blank again",
          "scan": "I2C bus i2c2 (I2C6)"}
RESULT = re.compile(r"(?:^|\] )(PASS|FAIL|SKIP|INFO): ")
# Every line that the script may run in the BMC's shell for these checks:
# its start and its end, the two EEPROM checks, the scan of their bus
KNOWN = re.compile(
    r"|vpd show|gpio devices|power state|config show(?: -f)?|power release|"
    r"eeprom size eeprom0|"
    r"eeprom read eeprom0 0x[0-9a-f]+ (?:256|4)|eeprom write eeprom0 0x1fffc "
    r"(?:0x57 0x42 0x4d 0x43|0xff 0xff 0xff 0xff)|i2c scan i2c2|i2c speed "
    r"i2c2 [123]|i2c read i2c2 (?:49 0f 2|49 00 2|56 0000 10)")
WRITES = re.compile(r"\b(?:write|fill)\b")      # a line that could write
# The faults that the firmware's test bus has as well, by the same names
ON_QEMU = {"absent", "notmp", "dead", "at", "nohigh", "flaky", "wp", "write",
           "alias"}
# A check's line that the page must explain: one that failed, or that was
# skipped for something else than the operator's word or absence
FAILED = re.compile(r"(?:^|\] )(?:FAIL: EEPROM |SKIP: EEPROM \S+ (?!needs "
                    r"hands|not written: not wanted)\S).*", re.M)
with open(os.path.join(HERE, "..", "..", "docs", "eeprom-slt.md")) as doc:
    # The words by which each row of the page's table knows a line
    ROWS = [re.findall(r"`([^`]+)`", row.split("|")[1]) for row in re.search(
        r"^## When a check fails$(.*?)^## ", doc.read(), re.M | re.S).group(
            1).split("\n") if row.startswith("| `")]
failed = []     # the lines of that kind that the cases of this run met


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
        self.lost = bool({"cut", "halts", "lost"} & {
            word.partition("=")[0] for word in case.sim.split()})

    def printed(self, text, times="1"):
        """The simulator has printed times lines that begin with text:
        said at once, the script being quick; "" reads all that it
        printed"""
        while select.select([self.sim.stdout], [], [], 0.05)[0]:
            more = os.read(self.sim.stdout.fileno(), 4096).decode()
            if not more:
                raise Bad("eeprom_sim.py ended")
            self.ran += more
            if text and self.ran.count("\n" + text) >= int(times or 1):
                break
        return self.ran.count("\n" + text) >= int(times or 1)

    def left(self):
        """End the simulator: what the EEPROM holds, the writes that it
        took and the lines that its shell ran. Enter on its console
        first: a line that the script left typed there would run."""
        self.printed("")        # all that it ran for the script
        ran, end = len(self.ran), time.monotonic() + 1
        with open(self.tty, "wb", buffering=0) as console:
            console.write(b"\n")     # the script's own Enter: the shell takes
                                    # the other one behind it as nothing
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
            f"eeprom write eeprom0 {offset + at:#x} " +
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
            f"eeprom read eeprom0 {offset:#x} 256" for offset in places])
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


def run(tty_name, tmp, case, board, qemu):
    """Run board-test.py with the case's command line, where TTY stands
    for the board's console, and the case's answers on its stdin, which
    is then closed: its output, its exit status and its status file. It
    gets a Ctrl-C once the board has printed a line that begins with
    the case's stop."""
    status = os.path.join(tmp, "status.json")
    argv = [sys.executable, TEST, "--status", status]
    argv += ["--board", "atlantis_slt"] * bool(qemu)
    for word in re.findall(r'"[^"]*"|\S+', case.test):
        argv += ["--tty", tty_name] if word == "TTY" else [word.strip('"')]
    with subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, cwd=tmp) as test:
        try:
            test.stdin.write(case.answers)
            test.stdin.close()
            end = time.monotonic() + LIMIT_S
            while case.stop and test.poll() is None and time.monotonic() < end:
                if board.printed(*reversed(case.stop.rpartition("#")[::2])):
                    test.send_signal(signal.SIGINT)
                    break
            out = test.stdout.read()
            test.wait(timeout=LIMIT_S)
        except BaseException:
            test.kill()
            raise
    kept = {}
    if os.path.exists(status):
        with open(status) as f:
            for one in json.load(f)["runs"]:
                kept.update({title: result["status"]
                             for title, result in one["results"].items()})
    return out, test.returncode, kept


def said(out):
    """A run's output reduced to what a case expects of it: for each
    check that ran, its name, and for the two EEPROM checks the results
    of their steps in order, as ["read PASS PASS INFO", "write INFO PASS
    PASS"]. The scan of the bus is another check: of its lines a case
    names the words that the page leans on, not their number or order."""
    found = []
    for line in out.split("\n"):
        if line.startswith("Test: "):
            name = [key for key, title in CHECKS.items()
                    if line == f"Test: {title}."]
            found.append((name or [line])[0])
        elif RESULT.search(line) and found and found[-1] != "scan":
            found[-1] += " " + RESULT.search(line).group(1)
    return found


def check(case, qemu):
    """Run one case; raises Bad where it is not as the case expects"""
    tmp = tempfile.mkdtemp(prefix="eeprom-selftest-")
    fds = os.openpty()      # a console that nobody is behind
    board = None
    try:
        if case.sim is not None:
            board = (Qemu if qemu else Sim)(case, tmp)
        out, status, kept = run(board.tty if board else os.ttyname(fds[1]),
                                tmp, case, board, qemu)
        if "Traceback" in out:
            raise Bad("board-test.py fell over: " +
                      out.strip().split("\n")[-1])
        keys = b""
        while select.select([fds[0]], [], [], 0)[0]:
            keys += os.read(fds[0], 4096)
        if keys.strip(b"\x03\n"):
            raise Bad(f"it typed {keys!r} on a console that showed no "
                      "prompt of a BMC")
        if said(out) != case.said:
            raise Bad(f"it said {said(out)}, expected {case.said}")
        failed.extend(FAILED.findall(out))
        if status != case.status:
            raise Bad(f"exit status {status}, expected {case.status}")
        text = " ".join(out.split())
        for datum in case.data:
            if datum not in text:
                raise Bad(f"its output lacks: {datum}")
        for words in ("may hold the marker", "another address", "left typed",
                      "may be elsewhere"):
            if words in text and not any(words in d for d in case.data):
                raise Bad(f"its output has: {words}")
        # A check that ran to its end stands in the status file by the
        # first of FAIL, SKIP, PASS and INFO among its results; one that
        # a Ctrl-C ended has no result there
        stands = {CHECKS[line.split()[0]]: next(
            word for word in ("FAIL", "SKIP", "PASS", "INFO")
            if word in line.split()[1:]) for line in case.said
            if line.split()[0] in CHECKS and len(line.split()) > 1}
        if case.stop:
            stands.pop(CHECKS[case.said[-1].split()[0]], None)
        kept = {title: result for title, result in kept.items()
                if title != CHECKS["scan"]}
        if status in (0, 1, 130) and kept != stands:
            raise Bad(f"the status file has {kept}, expected {stands}")
        if board:
            holds, writes, ran = board.left()
            if "cut" in case.sim and re.search(r"^key (?!0x03)", ran, re.M):
                raise Bad("it typed more than Ctrl-C on a console that was "
                          "lost")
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
                # Where the console loses characters, lines of the
                # script's own start arrive damaged and run: no line
                # that could write may be among them
                known = KNOWN.fullmatch(line)
                if case.never is not None and line.startswith(case.never) \
                        or not known and WRITES.search(line) \
                        or not known and "deaf" not in case.sim:
                    raise Bad(f"the shell of the board ran `{line}`")
    finally:
        if isinstance(board, Sim):
            board.end()
        for fd in fds:
            os.close(fd)
        shutil.rmtree(tmp, ignore_errors=True)


# One run of board-test.py against one simulated board, and what it must
# give:
#   sim      the board's faults; None: no board, a console nobody is behind
#   test     its command line; TTY is the board's console
#   answers  what its stdin holds, a line a question
#   status   the exit status
#   said     the output, as said() reduces it
#   data     a few words that the output must have as well
#   holds    what the EEPROM holds before the run, by offset; the rest is ff
#   leaves   what the run changes of that, by offset
#   writes   the writes that the EEPROM takes
#   never    how a line begins that the board's shell must not have run,
#            of those that the script may run: "" is any line
#   stop     Ctrl-C for the script once the board has printed a line that
#            begins so; N#... is the Nth such line
# The faults nack=N, flaky=N and mute=N count reads of 16 bytes or fewer.
# The read check makes 1 to 64. The write check behind it reads the last
# 256 bytes and the 4 at 0xfffc, twice: 65 to 80, 81, 82 to 97, 98; behind
# the answer the last 4 and those at 0xfffc again, 99 and 100; the BMC's
# own read behind the write of the marker is 101 and the check's 102, and
# behind the write of ff they are 103 and 104. A check that does not get
# that far reads on from where it stopped: the last 4 bytes, behind a
# write of ff the BMC's read and its own, and the 4 at 0xfffc. A write
# that is refused has no read of the BMC's behind it.
# reset=N counts the lines entered, the script's first six among them:
# the read check's are 7 to 11, the write check's 12 to 22, of which 19 is
# the write of the marker and 21 the write of ff.
Case = collections.namedtuple(
    "Case", "name what sim test answers status said data holds leaves "
    "writes never stop", defaults=((), {}, {}, 0, None, None))
BOTH, READ, WRITE = ("TTY --test EEPROM", 'TTY --test "read at both ends"',
                     'TTY --test "last 4 bytes written"')
SCAN = BOTH + ' --test "I2C bus i2c2"'
YES, NO, SKIP, ENTER, NOBODY = "y\n", "n\n", "s\n", "\n", ""
BLANK = ["read PASS PASS INFO"]
PASSES = BLANK + ["write INFO PASS PASS"]
AGAIN, NOTHING = "are ff again, read back", "nothing is left written"
KEPT = "last 4 bytes hold 57 42 4d 43: a write of ff did not make them blank"
NO_PARTS, REFUSED = "read FAIL FAIL", "EEPROM read failed (err -5)"


CASES = [
    Case("healthy", "a blank EEPROM on a healthy board: read, nothing is "
         "written", "", READ, NOBODY, 0, BLANK,
         ["256 bytes at its start, 0x0 (bus address 0x56) read the same",
          "its end, 0x1ff00 (bus address 0x57)", "is blank (ff) in its first"],
         never="eeprom read eeprom0 0xfffc"),
    Case("write", "the same with the write check and a yes: two writes, and "
         "blank again", "", BOTH, YES, 0, PASSES,
         ["Answer whether its last 4 bytes may be written",
          "Leave the BMC's reset and the board's power alone",
          "Its last 4 bytes, at 0x1fffc, are blank (ff): write 57 42 4d 43",
          "took 57 42 4d 43, read back", AGAIN], writes=2),
    Case("write-alone", "the write check picked alone", "", WRITE, YES, 0,
         ["write INFO PASS PASS"], [AGAIN], writes=2,
         never="eeprom read eeprom0 0x0"),
    # The row at 0x10 reads `*** Booting ` in the BMC's hexdump
    Case("identity", "an EEPROM with an identity keeps every byte of it", "",
         BOTH, YES, 0, PASSES, ["TlvInfo header (version 1, length 5)", AGAIN],
         holds={0: b"TlvInfo\0\x01\x00\x05\xfe\x03\x12\x34\x56",
                0x10: b"12345***Booting "}, writes=2),
    Case("other-data", "an EEPROM that starts with something else", "", READ,
         NOBODY, 0, BLANK, ["holds other data: 3 of its first 256 bytes",
                            "begins 01 02 03 ff"], holds={0: b"\x01\x02\x03"}),
    Case("batch", "--batch, and the group by its name: the write check is "
         "skipped before it types a line", "", "TTY --only eeprom --batch",
         NOBODY, 0, BLANK + ["write SKIP"],
         ["needs hands"], never="eeprom read eeprom0 0xfffc"),
    Case("skipped", "the operator skips the question: nothing is written",
         "", BOTH, SKIP, 0, BLANK + ["write SKIP"]),
    Case("refused", "the operator says no: nothing is written", "", BOTH, NO,
         0, BLANK + ["write SKIP"], ["not written: not wanted"]),
    Case("enter", "Enter alone is no yes, and no answer ends the run", "",
         BOTH, ENTER, 2, BLANK + ["write"]),
    Case("marker-left", "the marker of a run that was cut off: the read "
         "check says so", "", READ, NOBODY, 0, ["read PASS PASS INFO INFO"],
         ["the marker of a write check that was cut off"],
         holds={SCRATCH: MARK}),
    Case("marker-gone", "the write check names that marker and removes it "
         "first", "", WRITE, YES, 0, ["write INFO INFO PASS PASS"],
         ["hold 57 42 4d 43, the marker of a run that was cut off: write",
          "left, 57 42 4d 43, is removed", AGAIN], holds={SCRATCH: MARK},
         leaves={SCRATCH: b"\xff" * 4}, writes=3),
    Case("marker-refused", "the operator says no to it: it stays", "", WRITE,
         NO, 0, ["write SKIP"],
         ["the marker of a run that was cut off", "not written: not wanted"],
         holds={SCRATCH: MARK}),
    Case("half-marker", "a marker that was cut in mid-write is known too",
         "", WRITE, YES, 0, ["write INFO INFO PASS PASS"], [AGAIN],
         holds={SCRATCH: b"W\xffM\xff"}, leaves={SCRATCH: b"\xff" * 4},
         writes=3),
    Case("scratch-used", "the last four bytes hold data: nothing is written, "
         "nothing is asked", "", BOTH, NOBODY, 0,
         ["read PASS PASS INFO INFO", "write SKIP"],
         ["holds 57 42 4d 00 in its last 4 bytes: not the write check's",
          "not written: its last 4 bytes hold 57 42 4d 00"],
         holds={SCRATCH: b"WBM\0"}),
    Case("interrupt", "Ctrl-C while the marker is in: it is removed first",
         "", WRITE, YES, 130, ["write INFO INFO"],
         ["held 57 42 4d 43 and are ff again", "Stopped by Ctrl-C"],
         writes=2, stop="wrote "),
    Case("interrupt-late", "Ctrl-C while the bytes are made ff: what they "
         "hold is still read, and said", "", WRITE, YES, 130,
         ["write INFO PASS INFO"], [NOTHING, "Stopped by Ctrl-C"], writes=2,
         stop="2#wrote "),
    Case("interrupt-typed", "Ctrl-C while a line that writes stands typed, "
         "damaged: it is dropped, not run", "deaf=32", WRITE, YES, 130,
         ["write INFO INFO"], [NOTHING, "Stopped by Ctrl-C"],
         never="eeprom write", stop="lost "),
    Case("typed", "a line left typed in the shell before the run is not run",
         "typed", BOTH, YES, 0, PASSES, writes=2),
    Case("drop", "a character lost from the offset of the write of the "
         "marker: the line is not run", "drop=1", BOTH, YES, 1,
         BLANK + ["write INFO FAIL INFO"],
         ["was not run: typed, the shell showed", NOTHING],
         never="eeprom write"),
    Case("drop-blank", "the same of the write of ff: not run, and typed "
         "again behind the check", "drop=2", BOTH, YES, 1,
         BLANK + ["write INFO PASS FAIL INFO"],
         ["was not run: typed, the shell showed",
          "held 57 42 4d 43 and are ff again"], writes=2),
    Case("stop-blank", "Ctrl-C while the write of ff stands typed, damaged: "
         "it is dropped, and ff is written", "drop=2", WRITE, YES, 130,
         ["write INFO PASS INFO"],
         ["held 57 42 4d 43 and are ff again", "Stopped by Ctrl-C"],
         writes=2, stop="lost "),
    Case("deaf", "a shell that loses a character of every long line: no "
         "line that writes is run", "deaf=32", WRITE, YES, 1,
         ["write INFO FAIL INFO"],
         ["was not run: typed, the shell showed", NOTHING],
         never="eeprom write"),
    Case("deaf-first", "the write check's first line loses a character, "
         "and no typed line follows: its own Ctrl-C drops it", "deaf=16",
         WRITE, YES, 1, ["write FAIL"],
         ["was not run: typed, the shell showed"], never="eeprom"),
    Case("deaf-marked", "the same over the marker of a run: the write of ff "
         "is not run behind the check either, and is not left typed",
         "deaf=32", WRITE, YES, 1, ["write INFO FAIL FAIL"],
         ["was not run: typed, the shell showed",
          "may hold the marker 57 42 4d 43"], holds={SCRATCH: MARK},
         never="eeprom write"),
    Case("deaf-all", "a shell that loses a character of every line: the "
         "script stops at its start", "deaf=7", BOTH, YES, 2, [],
         never="eeprom"),
    Case("chatty", "log lines in, behind and after the lines typed",
         "chatty", BOTH, YES, 0, PASSES, writes=2),
    Case("uart-log", "a log line inside every line of the checks, those "
         "that come with their Enter too", "uart", BOTH, YES, 0, PASSES,
         writes=2),
    Case("split", "a prompt that comes in two pieces", "split", BOTH, YES, 0,
         PASSES, writes=2),
    Case("other", "the console of something else: Ctrl-C and an empty line "
         "go there", "other", BOTH, YES, 2, [], never="e"),
    Case("halts", "a BMC that halts", "halts", BOTH, YES, 2, []),
    Case("booting", "a BMC that still boots: the script waits, and passes",
         "noisy=8000", BOTH, YES, 0, PASSES, writes=2),
    Case("no-console", "a console that nobody is behind", None, BOTH, YES, 2,
         []),
    Case("no-port", "a --tty that is not there", None,
         "--tty /nonexistent --test EEPROM", YES, 2, []),
    Case("restart", "a BMC that restarts in mid-read", "reset=9", READ,
         NOBODY, 1, ["read FAIL PASS"], ["Booting MCUboot"]),
    Case("restart-write", "a BMC that restarts in place of the write of the "
         "marker", "reset=19", BOTH, YES, 1, BLANK + ["write INFO FAIL INFO"],
         ["write of 57 42 4d 43 at 0x1fffc: *** Booting", NOTHING]),
    Case("restart-marked", "a BMC that restarts while the marker is in: the "
         "write of ff is made again", "reset=21", BOTH, YES, 1,
         BLANK + ["write INFO PASS FAIL INFO"],
         ["write of ff ff ff ff at 0x1fffc: *** Booting",
          "held 57 42 4d 43 and are ff again"], writes=2),
    Case("cut", "the console is lost while the marker is in: the run ends",
         "cut", WRITE, YES, 2, ["write INFO FAIL FAIL"],
         ["may hold the marker 57 42 4d 43",
          "this check removes its own marker first",
          "a line may be left typed"], leaves={SCRATCH: MARK}, writes=1),
    Case("lost", "the console is lost behind a prompt, before a line is "
         "shown: the old prompt is not taken for the line dropped", "lost=14",
         WRITE, YES, 2, ["write INFO FAIL FAIL"],
         ["may hold the marker 57 42 4d 43", "a line may be left typed"],
         leaves={SCRATCH: MARK}, writes=1),
    Case("lost-gate", "the same before anything is written: the run ends, "
         "and no word of the marker", "lost=7", WRITE, YES, 2, ["write FAIL"],
         ["a line may be left typed"]),
    Case("lost-closing", "the same while the check puts the bytes back: it "
         "still says what they may hold", "drop=2 lost=16", WRITE, YES, 2,
         ["write INFO PASS FAIL FAIL FAIL"],
         ["may hold the marker 57 42 4d 43", "a line may be left typed"],
         leaves={SCRATCH: MARK}, writes=1),
    Case("drop-closing", "a character lost from the write of ff that puts "
         "the bytes back: not run either", "reset=16 drop=3", WRITE, YES, 1,
         ["write INFO PASS FAIL FAIL"],
         ["write of ff ff ff ff at 0x1fffc: *** Booting",
          "may hold the marker 57 42 4d 43", "was not run: typed"],
         leaves={SCRATCH: MARK}, writes=1),
    Case("no-commands", "a firmware that is no board validation build",
         "no-commands", BOTH, YES, 2, [], never="eeprom"),
    Case("no-eeprom", "a board validation build without the eeprom command",
         "no-eeprom", BOTH, YES, 0, ["read SKIP", "write SKIP"],
         ["is not on this build", "eeprom: command not found"]),
    Case("wrong-size", "a build whose devicetree has another part",
         "size=65536", BOTH, YES, 1, ["read FAIL", "write SKIP"],
         ["is not of 131072 bytes: eeprom size eeprom0 says 65536 bytes"],
         never="eeprom read"),
    Case("absent", "no EEPROM on a bus that works: the scan finds the "
         "sensor", "absent", SCAN, YES, 1,
         ["scan", NO_PARTS, "write SKIP"],
         ["0x56 M24M01 U24 does not answer", "0x49 TMP117 U41 answers",
          REFUSED, "the scan of i2c2 says what answers there",
          "not written: its read check did not pass in this run"]),
    Case("nobody", "nobody on the bus", "absent notmp", SCAN, YES, 1,
         ["scan", NO_PARTS, "write SKIP"],
         ["0x49 TMP117 U41 does not answer"]),
    Case("held", "a bus that is held: every read is refused", "dead=450",
         BOTH, YES, 1, [NO_PARTS, "write SKIP"], [REFUSED], never="i2c"),
    Case("e1-low", "the chip enable input E1 low: the scan finds the part "
         "at another address", "at=0x54", SCAN, YES, 1,
         ["scan", NO_PARTS, "write SKIP"], ["0x54, 0x55 answer too"]),
    Case("e2-low", "E2 low", "at=0x52", SCAN, YES, 1,
         ["scan", NO_PARTS, "write SKIP"], ["0x52, 0x53 answer too"]),
    Case("both-low", "E1 and E2 low", "at=0x50", SCAN, YES, 1,
         ["scan", NO_PARTS, "write SKIP"], ["0x50, 0x51 answer too"]),
    Case("half", "a part of half the size", "nohigh", BOTH, YES, 1,
         ["read PASS FAIL INFO", "write SKIP"],
         ["at its end, 0x1ff00 (bus address 0x57): read of 256 bytes"]),
    Case("flaky", "reads that differ", "flaky=3", READ, NOBODY, 1,
         ["read FAIL FAIL"], ["differ", "at 0x10 ff, then fe"]),
    Case("refused-rows", "a read that is refused behind its first rows",
         "nack=5", READ, NOBODY, 1, ["read FAIL PASS"],
         ["read of 256 bytes at 0x0 gave 64"]),
    Case("refused-high", "one refused read at the upper address", "nack=33",
         READ, NOBODY, 1, ["read PASS FAIL INFO"],
         ["read of 256 bytes at 0x1ff00 gave 0"]),
    Case("late-rows", "a read that is answered too late: its rows are not "
         "taken for those of the next, which is refused", "late=8 nack=17",
         READ, NOBODY, 1, ["read FAIL FAIL"],
         ["no prompt back", "read of 256 bytes at 0x1ff00 gave 0"]),
    Case("crossed", "a read that is answered with the rows of another: not "
         "taken for the bytes asked", "crossed", READ, NOBODY, 1,
         ["read FAIL PASS"], ["read of 256 bytes at 0x0 was not answered as "
                              "asked: Reading 256 bytes from EEPROM, offset "
                              "130816"]),
    Case("after-fail", "the read check failed in this run: the write check "
         "does not ask, and types nothing", "flaky=60", BOTH, YES, 1,
         ["read PASS FAIL INFO", "write SKIP"],
         ["differ", "not written: its read check did not pass in this run"],
         never="eeprom read eeprom0 0xfffc"),
    Case("gate", "the last 256 bytes read differently twice before a write: "
         "nothing is written, nothing is asked", "flaky=70", BOTH, NOBODY, 1,
         BLANK + ["write FAIL"], ["not written: two reads", "differ"]),
    Case("gate-alias", "the 4 bytes at 0xfffc read differently twice before "
         "a write: the same, and no word of another address", "flaky=81",
         BOTH, NOBODY, 1, BLANK + ["write FAIL"],
         ["not written: two reads", "differ"]),
    Case("stale", "the bytes are not what they were once the question is "
         "answered: nothing is written", "flaky=99", BOTH, YES, 1,
         BLANK + ["write FAIL"], ["not what they were before the question"]),
    Case("refused-back", "the check's own read behind a write is refused",
         "nack=102", BOTH, YES, 1, BLANK + ["write INFO FAIL INFO"],
         ["read of 4 bytes at 0x1fffc gave 0",
          "held 57 42 4d 43 and are ff again"], writes=2),
    Case("read-back", "the BMC verifies a write and the check reads another",
         "flaky=102", BOTH, YES, 1, BLANK + ["write INFO FAIL INFO"],
         ["holds 56 42 4d 43 after a write of 57 42 4d 43 that the BMC",
          "held 57 42 4d 43 and are ff again"], writes=2),
    Case("blank-back", "the same behind the write of ff: the bytes are read "
         "again, and are ff", "flaky=104", BOTH, YES, 1,
         BLANK + ["write INFO PASS FAIL INFO"],
         ["holds fe ff ff ff after a write of ff ff ff ff that the BMC",
          NOTHING], writes=2),
    Case("protected", "write control high", "wp", BOTH, YES, 1,
         BLANK + ["write INFO FAIL INFO"],
         ["write of 57 42 4d 43 at 0x1fffc: EEPROM write failed (err -5)",
          NOTHING]),
    Case("unread", "a refused write, and then the bytes cannot be read",
         "wp mute=101", BOTH, YES, 1, BLANK + ["write INFO FAIL FAIL"],
         ["may hold the marker 57 42 4d 43: they could not be read"]),
    Case("marker-kept", "write control high over the marker of a run", "wp",
         WRITE, YES, 1, ["write INFO FAIL FAIL"],
         ["write of ff ff ff ff at 0x1fffc: EEPROM write failed (err -5)",
          KEPT + " (EEPROM write failed (err -5)); run --test EEPROM again"],
         holds={SCRATCH: MARK}),
    Case("locked", "a write refused behind one that arrived: the marker "
         "stays, and the check says so", "locks", BOTH, YES, 1,
         BLANK + ["write INFO PASS FAIL FAIL"],
         ["write of ff ff ff ff at 0x1fffc: EEPROM write failed (err -5)",
          KEPT], leaves={SCRATCH: MARK}, writes=1),
    Case("locks", "the same, and a Ctrl-C that does not hide it", "locks",
         WRITE, YES, 130, ["write INFO FAIL"], [KEPT, "Stopped by Ctrl-C"],
         leaves={SCRATCH: MARK}, writes=1, stop="wrote "),
    Case("slow", "a write cycle that outlasts the firmware's wait",
         "write=40", BOTH, YES, 1, BLANK + ["write INFO FAIL INFO"],
         [REFUSED, "held 57 42 4d 43 and are ff again"], writes=2),
    Case("elsewhere", "a write that arrives nowhere that the check reads",
         "alias", BOTH, YES, 1, BLANK + ["write INFO FAIL INFO"],
         ["Verify failed", "is not there, and may be elsewhere in the part"],
         holds={ALIAS: MARK}, writes=1),
    Case("alias", "a write that lands in the other half", "alias", BOTH, YES,
         1, BLANK + ["write INFO FAIL FAIL"],
         ["Verify failed", "4 bytes at 0xfffc changed from ff ff ff ff to 57",
          "a write went to another address",
          "its last 4 bytes read ff ff ff ff"],
         leaves={ALIAS: MARK}, writes=1),
    Case("stale-alias", "the same of the 4 bytes at 0xfffc", "flaky=100",
         BOTH, YES, 1, BLANK + ["write FAIL"],
         ["not what they were before the question"]),
    Case("alias-twice", "a read of the 4 bytes at 0xfffc that differs once "
         "behind a refused write: read again, no word of another address",
         "wp flaky=102", BOTH, YES, 1, BLANK + ["write INFO FAIL INFO"],
         [NOTHING]),
    Case("left-misread", "a read with a bit wrong behind a write of ff that "
         "was refused: read again, and what the bytes hold is not said",
         "locks flaky=104", BOTH, YES, 1,
         BLANK + ["write INFO PASS FAIL FAIL"],
         ["two reads of them differ: 56 42 4d 43, then 57 42 4d 43",
          "may hold the marker 57 42 4d 43"],
         leaves={SCRATCH: MARK}, writes=1),
    Case("cut-stopped", "the console is lost, and Ctrl-C while no answer "
         "comes: the run ends as for a lost console", "cut", WRITE, YES, 2,
         ["write INFO FAIL FAIL"],
         ["was cut short", "may hold the marker 57 42 4d 43",
          "a line may be left typed"], leaves={SCRATCH: MARK}, writes=1,
         stop="wrote "),
    Case("stop-closing", "Ctrl-C while the bytes are put back behind a "
         "failure, the write of ff typed and damaged: the check quits, the "
         "marker stays, no line is left typed", "reset=21 drop=3", BOTH, YES,
         130, BLANK + ["write INFO PASS FAIL"], leaves={SCRATCH: MARK},
         writes=1, stop="lost "),
]


def module(path):
    """A script, loaded for what it defines"""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("script", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def uncovered():
    """The faults that no case with a board tries"""
    faults = {word.partition("=")[0] for case in CASES
              if case.sim is not None for word in case.sim.split()}
    return [f"no case for the fault {form}" for form in module(SIM).FAULTS
            if form.partition("=")[0] not in faults]


def unexplained():
    """The lines that failed with no row of the page's table, and the
    words of a row that no case's line has"""
    return [f"no row of docs/eeprom-slt.md for the line: {line.strip()}"
            for line in sorted(set(failed))
            if not any(key in line for row in ROWS for key in row)] + [
        f"no case for the words `{key}` of docs/eeprom-slt.md"
        for row in ROWS for key in row
        if not any(key in line for line in failed)]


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
            print(f"{case.name:<16}{case.what}")
        return 0
    if set(args.cases) - set(known):
        ap.error("unknown case: " + " ".join(set(args.cases) - set(known)))
    cases, notes = [known[name] for name in args.cases] or CASES, []
    if args.qemu:
        fit = [case for case in cases if case.sim is not None and not
               case.stop and ON_QEMU >=
               {word.partition("=")[0] for word in case.sim.split()}]
        if args.cases and len(fit) < len(cases):
            ap.error("not for --qemu: " + " ".join(
                case.name for case in cases if case not in fit))
        notes, cases = [f"{len(cases) - len(fit)} are not for QEMU"] * (
            len(fit) < len(cases)), fit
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
    if not args.cases and not args.qemu:    # a whole run: the page as well
        for line in unexplained():
            bad.append(line)
            print(f"BAD   {line}")
    print("; ".join([f"=== {len(cases) - len(set(bad) & set(known))} of "
                     f"{len(cases)} cases are as expected"] + notes))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
