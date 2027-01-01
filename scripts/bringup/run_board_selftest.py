#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_board_selftest.py [--jobs N] [CASE ...]

Self-test of the sd and nor groups of scripts/bringup/board-test.py: checks
the script itself, without a board. It does not test the firmware:
docs/sd-card.md, "Testing the card writer", and docs/nor.md, "Testing the
flash writer", list what does. Each case starts a simulated board
(scripts/bringup/sd_sim.py or nor_sim.py), healthy or with a fault, runs
board-test.py against it, its console as --tty, and checks what the script did: its exit status, its result lines, what
the status file keeps, and what the simulated board did and holds
afterwards. Some cases have an operator at a terminal, who answers the
script's questions and takes the card out and puts it back; in the others
nobody is at the bench. Twelve cases need no simulated board: they check
the checks' headings, the command line, and the script's own tables
against the tree: that every explanation a line names is one test-sd.py
or test-nor.py has, and that what the script looks for in the shell's
answers is what src/sd.c, src/nor.c and src/board_test.c print; that
the power check finds the sequencer's steps in a console's log; that the
TJ_MAX trip's drive is asked off until that is confirmed, in the power
check and on the scope; how the HSE check judges a measurement and what
the LSE check makes of it; the PMIC registers' decoders; that an I2C
target whose registering got no answer is unregistered; that a log line behind
a command's answer is no part of it; and what a shell that is opened
again must do to be taken. A few of the others are
about what the script does around every check: a word that comes with
its Enter, keys typed before a prompt is up, a shell that has to be
opened again and may then be another BMC's.

    run_board_selftest.py           under two minutes
    run_board_selftest.py --list
    run_board_selftest.py sd nor-verify

The simulated boards have a console and HTTP and no websocket, so every
case drives the shell over the console: nothing here runs the script over
the network alone. A pass says that the script reports what the simulated
board does: it says nothing about a real board, and the simulated one is
written from the same reading of the firmware as the script. Needs
Python 3.11 or later, as board-test.py does.
"""
import argparse
import asyncio
import concurrent.futures
import contextlib
import importlib.util
import io
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True  # the case tables loads board-test.py: no __pycache__ beside the scripts
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TEST = os.path.join(HERE, "board-test.py")
RESULT = ("PASS: ", "FAIL: ", "SKIP: ", "INFO: ")
CARD = "SD slot S2 card "
FLASH = "boot flash U19 "
ANSWERS = "May the BMC"     # the start of the question a writer's first job of a run waits for


class Bad(Exception):
    """A case did not go as it must: what was wrong, and what the script
    had printed"""

    def __init__(self, text, out=""):
        super().__init__(text)
        self.out = out


class Sim:
    """A simulated board in a process of its own: kind is sd or nor"""

    def __init__(self, kind, *faults, options=()):
        self.dir = tempfile.mkdtemp(prefix="board-selftest-")
        argv = [sys.executable, os.path.join(HERE, f"{kind}_sim.py"), "--http", "0"]
        # No time at all for the card or the flash, unless a case says how fast
        argv += [] if "--rate" in options else ["--rate", "0"]
        self.p = subprocess.Popen(argv + list(options) + list(faults), stdout=subprocess.PIPE, text=True)
        # Its console, then its address
        self.tty = self.p.stdout.readline().split()[1]
        self.url = re.search(r"http://[\d.:]+", self.p.stdout.readline()).group(0)

    def state(self):
        for last in (False, False, False, True):
            try:
                with urllib.request.urlopen(self.url + "/sim/state", timeout=10) as r:
                    return json.load(r)
            except OSError:     # a BMC that has just reset answers nothing for 3 s
                if last:
                    raise
                time.sleep(1.5)

    def card(self, present):
        req = urllib.request.Request(self.url + "/sim/card", data=json.dumps({"present": present}).encode())
        try:
            urllib.request.urlopen(req, timeout=10).close()
        except OSError:     # a BMC that resets as the card goes in answers nothing
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.p.kill()
        self.p.wait()
        self.p.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class Result:
    def __init__(self, status, out, runs):
        self.status = status
        self.out = out
        # A result line follows a prompt on its line where stdin is no terminal: the answer has no echo
        self.lines = [line for line in re.sub(r"\] (?=(?:PASS|FAIL|SKIP|INFO): )", "]\n", out).splitlines()
                      if line.startswith(RESULT)]
        self.runs = runs    # of the status file, as the run left it

    def count(self, start):
        return sum(line.startswith(start) for line in self.lines)

    def kept(self, title):
        """The check's result in the last run of the status file, or None"""
        return self.runs[-1]["results"].get(title, {}).get("status") if self.runs else None

    def want(self, status, *words, **counts):
        """Check the exit status, words that must be in the result lines,
        and how many of them are a PASS, a FAIL, a SKIP"""
        if self.status != status:
            raise Bad(f"exit status {self.status}, expected {status}", self.out)
        said = "\n".join(self.lines)
        for word in words:
            if word not in said:
                raise Bad(f"the result lines lack {word!r}", self.out)
        for kind, n in counts.items():
            if self.count(kind + ": ") != n:
                raise Bad(f"{self.count(kind + ': ')} {kind} lines, expected {n}", self.out)
        return self


def run(sim, *args, answers=None, feed=None, interrupt=None, timeout=180):
    """Run board-test.py on the simulated board's console. answers: somebody at a terminal, as (words of a prompt, what is
    typed at it), what is typed being a key, a word, a tuple of keys
    pressed one after the other with the answer last, or a function that
    acts on the board and returns one; a prompt that none fits is skipped.
    A word goes with its Enter in one write, and the keys that a string
    has behind its answer go with it: they are typed ahead of the next
    prompt.
    Without answers nobody is there: stdin is no terminal, and feed is
    what it gives. interrupt: a function that says when the run gets a
    Ctrl-C."""
    status = os.path.join(sim.dir, "status.json")
    argv = [sys.executable, "-B", TEST, "--tty", sim.tty, "--status", status]
    master = None
    if answers is not None:
        master, slave = pty.openpty()
        p = subprocess.Popen(argv + list(args), stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=True)
        os.close(slave)
    else:
        p = subprocess.Popen(argv + list(args), stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        if feed:
            p.stdin.write(feed.encode())
            p.stdin.close()
    fd = p.stdout.fileno()
    raw, seen, end = b"", 0, time.monotonic() + timeout
    try:
        while True:
            if time.monotonic() > end:
                raise Bad(f"the script did not end in {timeout} s", raw.decode(errors="replace"))
            if sim.p.poll() is not None:    # its console's name is nobody's now: the script must not wait for it
                raise Bad("the simulated board ended under the script", raw.decode(errors="replace"))
            if interrupt and interrupt(raw.decode(errors="replace")):
                os.killpg(p.pid, signal.SIGINT)
                interrupt = None
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            piece = os.read(fd, 65536)
            if not piece:
                break
            raw += piece
            # A prompt ends in a bracket and a space, with no line end; the two questions at the
            # end of a run are answered with Enter: keep it, and no note on it
            tail = raw[seen:].decode(errors="replace")
            m = re.search(r"(>> .*\[[^\]]*\]|Keep [^\n]*\?[^\n]*\]|A note on this run[^\n]*:) $", tail)
            if master is not None and m:
                seen = len(raw)
                typed = next((reply for words, reply in answers if words in m.group(1)),
                             "\n" if not m.group(1).startswith(">>") else "s")
                typed = typed() if callable(typed) else typed
                time.sleep(0.2)     # the script is at its prompt by then
                *keys, typed = (typed,) if isinstance(typed, str) else typed
                for key in keys:    # each a read of its own to the script
                    os.write(master, key.encode())
                    time.sleep(0.5)
                if "[type " in m.group(1):
                    typed = typed.rstrip("\n") + "\n"     # a word and its Enter, in one write
                os.write(master, typed.encode())
        p.wait(timeout=max(1, end - time.monotonic()))
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        p.stdout.close()
        if master is not None:
            os.close(master)
    runs = []
    if os.path.exists(status):
        with open(status) as f:
            runs = json.load(f)["runs"]
    return Result(p.returncode, raw.decode(errors="replace").replace("\r\n", "\n"), runs)


def board_test():
    """board-test.py as a module, for its own tables"""
    spec = importlib.util.spec_from_file_location("board_test", TEST)
    module = importlib.util.module_from_spec(spec)
    sys.modules["board_test"] = module      # its dataclasses look their module up
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------- cases

def c_list():
    """the five checks have their headings, after the power group and before reset"""
    with tempfile.TemporaryDirectory(prefix="board-selftest-") as tmp:
        r = subprocess.run([sys.executable, "-B", TEST, "--list", "--board", "atlantis_slt", "--status",
                            os.path.join(tmp, "none.json")], capture_output=True, text=True, timeout=60)
    titles = [line[6:-1] for line in r.stdout.splitlines() if line.startswith("Test: ")]
    want = ["host rails on and off", "host rails on the scope", CARD + "probed", CARD + "detect, the card out and in",
            CARD + "written and read back", FLASH + "probed", FLASH + "written and read back, every sector",
            "reset button B3"]
    if r.returncode or titles[-len(want):] != want:
        raise Bad(f"the table ends with {titles[-len(want):]}", r.stdout + r.stderr)


def c_tables():
    """what the script names and looks for is in the tree: the two tests'
    explanations and test data, the shell's lines of src/sd.c and
    src/nor.c"""
    bt = board_test()
    with open(TEST) as f:
        source = f.read()
    for name, attrs in (("test-sd", "test_data ERRORS TURNED_DOWN ADVICE"),
                        ("test-nor", "ERRORS TURNED_DOWN REFUSALS ADVICE")):
        kit = bt.kit(name)
        for attr in attrs.split():
            if not hasattr(kit, attr):
                raise Bad(f"board-test.py takes {attr} from {name}.py, which has none")
        # The names in the script's lines, a line's literals joined, and those its tables lead to
        joined = re.sub(r'"\s*\n\s*f?"', "", source)
        for key in re.findall(rf"(?:{name}|test-{{cmd}})\.py --explain ([\w-]+)", joined) + \
                list({**kit.TURNED_DOWN, **kit.ERRORS}.values()):
            if key not in kit.ADVICE:
                raise Bad(f"board-test.py names `{name}.py --explain {key}`, and there is no such explanation")
        with open(os.path.join(ROOT, "docs", f"{name[5:]}-slt.md")) as f:
            page = f.read()
        for section in re.findall(rf'docs/(?:{name[5:]}|{{cmd}})-slt\.md, \\?"([^"\\]+)', joined):
            if f"# {section}\n" not in page:
                raise Bad(f"board-test.py names the section {section!r} of docs/{name[5:]}-slt.md, which has none")
    for words in bt.DATA_ERRORS:
        if words not in bt.kit("test-sd").ERRORS:
            raise Bad(f"board-test.py takes {words!r} for an error of the data, and test-sd.py knows no such error")
    for url, want in (("http://localhost:8480", "127.0.0.1:8480"), ("http://192.0.2.7", "192.0.2.7"),
                      ("https://localhost", "localhost")):
        if bt.one_address(urllib.parse.urlsplit(url)).netloc != want:
            raise Bad(f"{url} is taken as {bt.one_address(urllib.parse.urlsplit(url)).netloc}, not as {want}")
    # A line as the firmware prints it, made from its format string, must be one the script reads
    for path, form, regex in (
            ("src/sd.c", "%s: %s%s, host %s", bt.STATUS), ("src/nor.c", "%s: %s%s, host %s", bt.STATUS),
            ("src/sd.c", "card: %llu sectors (%llu MiB)", bt.FOUND),
            ("src/nor.c", "flash: %s, %llu sectors (%llu MiB)", bt.FOUND),
            ("src/sd.c", "sd probe failed: %s (err=%d)", bt.NOT_DONE),
            ("src/nor.c", "nor probe failed: %s (err=%d)", bt.NOT_DONE),
            ("src/sd.c", "last job: failed: %s (err=%d)", bt.NOT_DONE),
            ("src/nor.c", "last job: failed: %s (err=%d)", bt.NOT_DONE),
            ("src/sd.c", "card detect %d, as the job read it", bt.DETECT),
            ("src/sd.c", "last job: none", re.compile("^last job: none$")),
            ("src/nor.c", "last job: none", re.compile("^last job: none$")),
            ("src/sd.c", "sd probe still running, see sd status", re.compile("still running")),
            ("src/nor.c", "nor probe still running, see nor status", re.compile("still running")),
            ("src/sd.c", "last job: ok, %llu bytes, crc32 %08x", re.compile("^last job: ok, .*crc32 1$")),
            ("src/nor.c", "last job: ok, %llu bytes, crc32 %08x, at 0x%llx, ", re.compile("^last job: ok, .*crc32 1,")),
            ("src/nor.c", "%u sectors written, %u unchanged", bt.SECTORS),
            ("src/sd.c", "sd fill failed: %s (err=%d)", bt.FILL_FAILED),
            ("src/nor.c", "nor fill failed: %s (err=%d)", bt.FILL_FAILED),
            ("src/nor.c", "last job: failed: %s (err=%d), after %llu of %llu ", bt.FILL_FAILED),
            ("src/sd.c", "%s: writing %llu bytes of test data", re.compile("bytes of test data")),
            ("src/sd.c", "sd fill still starting, see sd status", re.compile("still starting")),
            ("src/nor.c", "nor fill still starting, see nor status", re.compile("still starting"))):
        with open(os.path.join(ROOT, path)) as f:
            if form not in f.read():
                raise Bad(f"{path} no longer has {form!r}, which board-test.py reads")
        sample = re.sub(r"%(llu|llx|08x|u|d)", "1", form).replace("%s", "word")
        if not regex.search(sample):
            raise Bad(f"board-test.py does not read {sample!r}, as {path} prints it")
    if not bt.STATUS.match("S2: writing (stalled), host off") or not bt.SECTORS.search("ok, 1 bytes, crc32 0, at 0x0, 1 sectors written, 2 unchanged"):
        raise Bad("board-test.py does not read a stalled job, or nor status's counts")
    m = bt.FILL_FAILED.match("failed: write failed (err=-5), after 4096 of 8192 bytes")
    if not m or m.groups() != ("write failed", "after 4096 of 8192 bytes"):
        raise Bad("board-test.py does not read a failed job's words and how far it got")


def c_power_steps():
    """the power check finds the sequencer's steps in a console's log as
    Zephyr's shell prints it: a debug line has its function joined to
    the module, and the prompt stands twice or more where one batch of
    the deferred log ends and the next begins, whether the log comes
    behind the command's prompt or in one read with it; and steps in
    another order than the board's are a FAIL"""
    bt = board_test()
    power = next(c for c in bt.ATLANTIS_SLT if isinstance(c, bt.Power))
    prompt, erase = "\x1b[1;32muart:~$ \x1b[m", "\x1b[8D\x1b[J"

    def log(level, text):
        return f"{erase}[00:00:03.165,000] \x1b[0m<{level}> wallabmc_power{text}\x1b[0m\r\n{prompt}"

    class Console:
        """A link that plays a console: a line typed brings its echo and the prompt, and the log
        of a power on comes behind that as the deferred log does, in two batches with the prompt
        printed again between them; with late, in a read of its own"""
        name = "a console"

        def __init__(self, steps, again, late):
            self.due, self.logs, self.late = [], [], late
            steps = [log("dbg", f".rail_on: {step} on") for step in steps]
            self.batches = ("".join(steps[:8]) + (erase + prompt) * again + "".join(steps[8:])
                            + log("inf", ": System Power State changed to: ON") + erase + prompt)

        async def send(self, text):
            answer = text.rstrip("\n") + "\r\n" + prompt
            if text != "power on\n":
                self.due.append(answer)
            elif self.late:
                self.due += [answer, self.batches]      # flush() reads the log
            else:
                self.due.append(answer + self.batches)  # run() does

        async def recv(self, timeout):
            if not self.due:
                raise asyncio.TimeoutError
            return self.due.pop(0)

    def power_on(steps, again, late):
        said = []
        tester = bt.Tester(bt.Shell(Console(steps, again, late)), lambda *line: said.append(bt.report_text(*line)), None)

        async def check():
            logs = await tester.power_logs(power, "power on")
            if logs is not None:
                tester.power_steps(power, logs)
        asyncio.run(check())
        return said

    for again, late in ((1, True), (1, False), (2, True), (2, False)):
        said = power_on(power.steps, again, late)
        if len(said) != 2 or not said[1].startswith(f"PASS: host power on logged its {len(power.steps)} steps in order"):
            raise Bad(f"of a good sequence's log, {again + 1} prompts between its batches, the power check says {said}")
    said = power_on(power.steps[1::-1] + power.steps[2:], 1, True)
    if len(said) != 2 or not said[1].startswith("FAIL: host power on logged the steps "):
        raise Bad(f"of a log with two steps the other way round the power check says {said}")


def c_power_trip():
    """the TJ_MAX trip's drive is asked off however the trip ended, a
    shell error or a Ctrl-C in it too, and asked again until it is
    confirmed: the check returns only then; a Ctrl-C, stdin closed or a
    SIGINT from elsewhere (the task cancelled) at the prompt raises, with a FAIL that says what may be left there; the
    same when the grounding prompt is skipped or ended by Ctrl-C, as the
    ground may be on; --batch asks nothing and skips it"""
    bt = board_test()
    power = next(c for c in bt.ATLANTIS_SLT if isinstance(c, bt.Power))

    def trip(answers, off=True, cut=None, ground="y"):
        """power_fault() with the trip's own reads played: (what it returned or raised, the
        removal prompts asked, the result lines, whether the power state was read again)"""
        said, asked, again, left = [], [], [], list(answers)

        async def ask(text, question=False, word=""):
            if not text.startswith(("Take the ground or the 1.8 V off", "The run does not go on")):
                if ground is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return ground  # the grounding
            asked.append(text)
            answer = left.pop(0)
            if answer in (KeyboardInterrupt, EOFError, asyncio.CancelledError):
                raise answer
            return answer

        async def driven(c, what):
            if cut is not None:
                raise cut
            return off

        async def released(c, what):
            again.append(what)
            return True
        tester = bt.Tester(None, lambda *line: said.append(bt.report_text(*line)), None if ground is None else ask)
        tester.power_driven, tester.power_released = driven, released
        try:
            got = asyncio.run(tester.power_fault(power))
        except (KeyboardInterrupt, EOFError, asyncio.CancelledError, bt.CheckError) as e:
            got = type(e)
        if left:
            raise Bad(f"of the answers {answers}, {left} were not asked for: {asked}")
        return got, len(asked), said, bool(again)

    gone = "FAIL: host TJ_MAX_3V3 trip not confirmed taken off U61 pin 7"
    for answers, off, cut, ground, want in (
            (["y"], True, None, "y", (True, 1, [], False)),
            (["y"], False, None, "y", (True, 1, [], True)),  # not tripped: the release can trip it
            (["s", "s", "y"], True, None, "y", (True, 3, [], False)),
            (["s", KeyboardInterrupt], True, None, "y", (KeyboardInterrupt, 2, [gone], False)),
            ([EOFError], True, None, "y", (EOFError, 1, [gone], False)),
            ([asyncio.CancelledError], True, None, "y", (asyncio.CancelledError, 1, [gone], False)),  # a SIGINT
            (["y"], True, bt.CheckError("power state: no answer"), "y", (bt.CheckError, 1, [], False)),
            (["s", "y"], True, KeyboardInterrupt(), "y", (KeyboardInterrupt, 2, [], False)),
            (["y"], True, None, "s", (False, 1, ["SKIP: host TJ_MAX_3V3 trip."], False)),  # the ground perhaps on
            (["y"], True, None, KeyboardInterrupt, (KeyboardInterrupt, 1, [], False)),
            ([], True, None, None, (False, 0, ["SKIP: host TJ_MAX_3V3 trip needs hands."], False))):
        got, n, said, again = trip(answers, off, cut, ground)
        if (got, n, [line[:len(gone)] for line in said], again) != want:
            raise Bad(f"of the answers {answers}, the trip {'cut by ' + repr(cut) if cut else 'off' if off else 'not off'}: "
                      f"returned {got}, {n} prompts, {said}, the power state read again: {again}")


def c_scope_trip():
    """the scope check's trip has its drive asked off however the trip
    ended: tripped, the grounding prompt skipped or ended by Ctrl-C, the
    pin not reading 0, the re-arm skipped; nothing is asked when the
    pass ends before the grounding"""
    bt = board_test()
    scope = next(c for c in bt.ATLANTIS_SLT if isinstance(c, bt.Scope))

    def trip(move="y", ground="y", level=0, rearm="y"):
        """scope_pass() with the shell, the scope and the trip played: (what it returned or
        raised, the removal prompts asked, the result lines)"""
        said, asked = [], []

        async def ask(text, question=False, word=""):
            if text.startswith(("Take the ground or the 1.8 V off", "The run does not go on")):
                asked.append(text)
                return "y"
            answer = {"Move channel 1": move, "Ground ": ground, "Re-arm the scope, single": rearm}
            answer = next((a for start, a in answer.items() if text.startswith(start)), "y")
            if answer is KeyboardInterrupt:
                raise KeyboardInterrupt
            return answer

        class Shell:
            async def get(self, pin):
                return level

            async def value(self, cmd):
                return "Host power state: on"

            def take_logs(self):
                return []

        async def logs(c, cmd):
            return []

        async def volts(what, net, nominal, tolerance):
            return nominal

        async def seen(kind, what, question):
            return True

        async def note(what, when):
            pass

        async def tripped(c):
            return True
        tester = bt.Tester(Shell(), lambda *line: said.append(bt.report_text(*line)), ask)
        tester.power_logs, tester.scope_volts, tester.seen = logs, volts, seen
        tester.scope_note, tester.power_trip = note, tripped
        try:
            got = asyncio.run(tester.scope_pass(scope, list(scope.probes[:2]), 1))
        except KeyboardInterrupt:
            got = KeyboardInterrupt
        return got, len(asked), said

    for how, want in (({}, (True, 1)), ({"move": "s"}, (False, 0)), ({"ground": "s"}, (False, 1)),
                      ({"ground": KeyboardInterrupt}, (KeyboardInterrupt, 1)), ({"level": 1}, (False, 1)),
                      ({"rearm": "s"}, (False, 1))):
        got, n, said = trip(**how)
        if (got, n) != want:
            raise Bad(f"the scope's trip with {how or 'every answer y'} returned {got}, the drive asked off {n} times; "
                      f"wanted {want}", "\n".join(said))


def c_hse():
    """the hse check judges HSE only where its bound cannot change the
    verdict, either way; takes HSE's error out of the LSE check's only
    when it is known well enough, and the LSE check says which; and
    suggests the console only off it"""
    bt = board_test()
    bt.ntp_said = lambda: ""
    hse = bt.Hse("HSE", 50)

    def measure(ppm, trip, tty=False):
        """the hse check over 1000 s, each uptime read taking trip s: (its result, hse_ppm)"""
        said = []

        class Shell:
            link = bt.TtyLink.__new__(bt.TtyLink) if tty else object()
        tester = bt.Tester(Shell(), lambda *line: said.append(bt.report_text(*line)), None, hse_wait=1)
        reads = [(1000.0, 0.0, trip), (1000.0 + 1000 * (1 + ppm * 1e-6), 1000.0, trip)]

        async def uptime_read():
            return reads.pop(0)

        async def uptime():
            return 1000.5
        tester.uptime_read, tester.uptime = uptime_read, uptime
        with contextlib.redirect_stdout(io.StringIO()):  # its progress lines
            asyncio.run(tester.hse(hse))
        return said, tester

    # trip 0.003 s: a bound of 5 ppm; 0.058 s: 60 ppm, past the 50 itself
    for ppm, trip, want, known in ((10, 0.003, "PASS", True), (-48, 0.003, "SKIP", True), (53, 0.003, "SKIP", True),
                                   (70, 0.003, "FAIL", True), (0, 0.058, "SKIP", False), (200, 0.058, "FAIL", False)):
        said, tester = measure(ppm, trip)
        if len(said) != 1 or not said[0].startswith(want) or (tester.hse_ppm is not None) != known:
            raise Bad(f"HSE at {ppm:+} ppm with a bound of {(trip + 0.002) * 1000:g}: {said}, "
                      f"its error {'taken' if tester.hse_ppm is not None else 'not taken'} out of LSE's")
        if not tester.hse_measured:
            raise Bad(f"HSE at {ppm:+} ppm is not marked as measured")
    for tty in (False, True):
        said, _ = measure(0, 0.058, tty)
        if ("with --tty" in said[0]) == tty:
            raise Bad(f"over {'the console' if tty else 'the network'}, the too uncertain result says {said}")

    lse = next(c for c in bt.ATLANTIS_SLT if isinstance(c, bt.Lse))  # 100 ppm
    # HSE's error, its +/- and whether it was measured; LSE's against HSE; the verdict and its words.
    # HSE's +/- is LSE's too once taken out: judged only where it cannot change the verdict.
    for hse_ppm, within, measured, ppm, want, words in (
            (None, 0.0, False, 0.3, "PASS", "HSE itself was not measured"),
            (None, 0.0, True, 0.3, "PASS", "not known closely enough"),
            (2.0, 0.0, True, 0.3, "PASS", "taken out: 2.3 +/- 0.0 ppm fast"),
            (0.0, 40.0, True, 50.0, "PASS", "Within the 100 ppm limit"),
            (0.0, 40.0, True, 80.0, "SKIP", "Too near the 100 ppm limit"),
            (0.0, 40.0, True, -150.0, "FAIL", "Outside the 100 ppm limit")):
        lines = ["RTC clock: LSI", "LSE: started in 312 ms, drive low",
                 f"LSE: 32768.010 Hz, {ppm:+.1f} ppm, against HSE, TIM5 at 108000000 Hz"]

        class Shell:
            async def run(self, cmd, timeout=None):
                return lines
        said = []
        tester = bt.Tester(Shell(), lambda *line: said.append(bt.report_text(*line)), None)
        tester.hse_ppm, tester.hse_within, tester.hse_measured = hse_ppm, within, measured
        asyncio.run(tester.lse(lse))
        if len(said) != 2 or not said[0].startswith("PASS") or words not in said[1] or not said[1].startswith(want):
            raise Bad(f"LSE at {ppm:+} ppm against HSE, HSE at {hse_ppm} +/- {within} ppm "
                      f"{'measured' if measured else 'not measured'}: {said}")


def c_put_back():
    """the board not confirmed put back after an I2C loop: asked again
    until it is, the checks after it running on the wrong connections
    otherwise; a Ctrl-C at the prompt stops the run with what is left"""
    bt = board_test()
    restore = "Take the loop wires off"
    for answers, raised in ((["s", "s", "y"], None), (["s", KeyboardInterrupt()], KeyboardInterrupt)):
        said, asked = [], []

        async def ask(text, question=False, word=""):
            asked.append(text)
            answer = answers[len(asked) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer
        tester = bt.Tester(None, lambda *line: said.append(bt.report_text(*line)), ask)
        try:
            asyncio.run(tester.put_back("i2c", "i2c2", restore))
            got = None
        except BaseException as e:  # noqa: B036 the KeyboardInterrupt asked for
            got = type(e)
        failed = [line for line in said if line.startswith("FAIL")]
        if got is not raised or len(asked) != len(answers) or bool(failed) != bool(raised) \
                or not all(restore in text for text in asked):
            raise Bad(f"put back answered {answers}: raised {got}, asked {asked}, said {said}")
        if raised and "not confirmed: take the loop wires off" not in failed[0]:
            raise Bad(f"the Ctrl-C at the put-back prompt says {failed}")


def c_loop_put_back():
    """a SoC GPIO loop through its shifters: the connection asked off
    again until the operator confirms it, the checks after it running on
    the wrong connections otherwise; a Ctrl-C at the prompt stops the run
    with what is left"""
    bt = board_test()
    loop = bt.Loop(bt.Pin("PA3", "GPIO2_3V3"), bt.Pin("PA4", "GPIO8_3V3"), ("U67 pin 8", "U67 pin 9"), idle=1)
    off = "Take the connection between U67 pin 8 and U67 pin 9 off"
    for answers, raised in ((["y", "s", "s", "y"], None), (["y", KeyboardInterrupt()], KeyboardInterrupt)):
        said, asked, level = [], [], {}

        async def ask(text, question=False, word=""):
            asked.append(text)
            answer = answers[len(asked) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        class Shell:
            # The shifters' pull-ups hold an undriven line high; connected, one line follows the other
            async def conf(self, pin, how):
                if how.startswith("i"):
                    level.pop(pin.name, None)

            async def set(self, pin, value):
                level[pin.name] = value

            async def get(self, pin):
                others = [v for name, v in level.items() if name != pin.name]
                return others[0] if len(asked) >= 1 and others else 1
        tester = bt.Tester(Shell(), lambda *line: said.append(bt.report_text(*line)), ask)
        try:
            asyncio.run(tester.loop_shifted(loop, "GPIO2_3V3 and GPIO8_3V3"))
            got = None
        except BaseException as e:  # noqa: B036 the KeyboardInterrupt asked for
            got = type(e)
        passed = [line for line in said if line.startswith("PASS")]
        failed = [line for line in said if line.startswith("FAIL")]
        if got is not raised or len(asked) != len(answers) or len(passed) != 4 or bool(failed) != bool(raised) \
                or not all(off in text for text in asked[1:]):
            raise Bad(f"the loop's take-off answered {answers}: raised {got}, asked {asked}, said {said}")
        if raised and "not confirmed: take the connection between U67 pin 8 and U67 pin 9 off" not in failed[0]:
            raise Bad(f"the Ctrl-C at the loop's take-off prompt says {failed}")


def c_i2c_target():
    """the I2C target registered: unregistered again when the register
    command's answer is lost or a Ctrl-C ends it, as it may have been
    registered, and the error raised; not after a refusal, which may be
    of a target that something else registered"""
    bt = board_test()

    def register(answer):
        sent, said = [], []

        class Shell:
            async def run(self, cmd, timeout=None):
                sent.append(cmd)
                if cmd.startswith("i2c target register"):
                    if isinstance(answer, BaseException):
                        raise answer
                    return answer
                return ["Successfully unregistered"]
        tester = bt.Tester(Shell(), lambda *line: said.append(bt.report_text(*line)), None)
        try:
            got = asyncio.run(tester.target_register("i2c1", "i2c1_target"))
        except (bt.CheckError, KeyboardInterrupt, asyncio.CancelledError) as e:
            got = type(e)
        return got, [cmd.split()[2] for cmd in sent], said

    for answer, want in ((["Successfully registered"], (True, ["register"])),
                         (["Failed to register (err=-16)"], (False, ["register"])),
                         (bt.CheckError("no prompt back"), (bt.CheckError, ["register", "unregister"])),
                         (KeyboardInterrupt(), (KeyboardInterrupt, ["register", "unregister"])),
                         (asyncio.CancelledError(), (asyncio.CancelledError, ["register", "unregister"]))):
        got, sent, said = register(answer)
        if (got, sent) != want:
            raise Bad(f"the register answered {answer!r}: {got}, sent {sent}, wanted {want}", "\n".join(said))


def c_board_test_lines():
    """what the script looks for in the test build's answers is what
    src/board_test.c prints: console loop, send and recv, kernel
    uptime's answer aside, and clock lse"""
    bt = board_test()
    with open(os.path.join(ROOT, "src", "board_test.c")) as f:
        source = f.read()
    for form, regex in (
            ("%s to %s at %lu baud: %lu sent, %lu back, %d wrong%s", bt.UART_LOOP),
            ("%s at %lu baud: %lu sent, %lu back, %d wrong%s", bt.UART_LOOP),
            ("%s at %lu baud: %lu sent", bt.UART_SEND),
            ("%s at %lu baud: waiting", re.compile(r"^\S+ at \d+ baud: waiting\r?$")),
            ("%s at %lu baud: %lu expected, %lu back, %d wrong%s", bt.UART_RECV),
            ("RTC clock: %s", bt.LSE_RTC),
            ("LSE: running already, drive %s", bt.LSE_STARTED),
            ("LSE: started in %ld ms, drive %s", bt.LSE_STARTED),
            ("LSE: not started within %lu ms, drive %s", bt.LSE_STUCK),
            ("LSE: %ld.%03ld Hz, %c%ld.%ld ppm, against HSE, TIM5 at %u Hz", bt.LSE_MEASURED)):
        if f'"{form}"' not in source:
            raise Bad(f"src/board_test.c no longer has {form!r}, which board-test.py reads")
        sample = (form.replace("%ld.%03ld", "32768.010").replace("%c%ld.%ld", "+1.5").replace("%s", "word", 1)
                  .replace("%s", "").replace("%lu", "1").replace("%ld", "1").replace("%d", "1").replace("%u", "1"))
        if form.startswith("%s to %s"):
            sample = sample.replace(" to  at", " to word at")
        if not regex.match(sample):
            raise Bad(f"board-test.py does not read {sample!r}, as src/board_test.c prints it")
    # console recv's bytes that the logger overwrote unread: in the errors, which fail it
    if '"%s %llu lost", len ? "" : ", errors:"' not in source:
        raise Bad("src/board_test.c no longer says console recv's lost bytes as board-test.py reads them")
    for errors in (", errors: 37 lost", ", errors: overrun 37 lost"):
        m = bt.UART_RECV.match(f"uart1 at 115200 baud: 512 expected, 512 back, 0 wrong{errors}")
        if not m or m.group(5) != errors:
            raise Bad(f"board-test.py does not read console recv's lost bytes: {errors!r}")


def c_pmic_decoders():
    """the PMIC registers' decoders: the MPM54304 reference, FB direct and
    divided by 3, the TPS62868 VOUT of each part, and the TPS546E25's
    LINEAR11 and VOUT readings"""
    bt = board_test()
    ref = bt.mpm54304_ref(3)
    good, divided = ref(bytes([0x05])), ref(bytes([0x85]))
    if isinstance(good, bt.Wrong) or "1.800 V out" not in good:
        raise Bad(f"the MPM54304's 0.600 V reference, FB direct, through a 3:1 divider: {good}")
    if not isinstance(divided, bt.Wrong) or "5.400 V out" not in str(divided):
        raise Bad(f"the same with FB divided by 3 first: {divided}")
    for factor, raw, volts in ((1, 80, 0.8), (2, 100, 1.8)):
        got = bt.tps62868_vout(factor)(bytes([raw]))
        if abs(got - volts) > 1e-9:
            raise Bad(f"TPS62868 VOUT register {raw:#x}, voltage factor {factor}: {got} V, not {volts}")
    for data, want in ((bytes([0x30, 0xF0]), 12.0), (bytes([0xFF, 0x07]), -1.0), (bytes([0x30]), None)):
        if bt.linear11(data) != want:
            raise Bad(f"LINEAR11 {data.hex()} reads {bt.linear11(data)}, not {want}")
    for data, want in ((bytes([0x80, 0x01]), 0.75), (bytes([0x80, 0xE1]), 0.75)):
        if bt.tps546_vout(data) != want:
            raise Bad(f"the TPS546E25's VOUT {data.hex()} reads {bt.tps546_vout(data)}, not {want}")


def c_typed_log():
    """a line that typed() runs has two log lines behind its answer, the
    second behind the prompt that the shell prints again where a batch
    of the deferred log ends: both go to the log, and neither is a part
    of the answer"""
    bt = board_test()
    prompt, erase = "\x1b[1;32muart:~$ \x1b[m", "\x1b[8D\x1b[J"

    def log(text):
        return f"{erase}[00:00:03.165,000] \x1b[0m<inf> muxes: {text}\x1b[0m\r\n{prompt}"

    class Console:
        """A link that plays a console for typed(): a Ctrl-C brings the prompt, a line without its
        Enter its echo, and the Enter the answer and what the log has by then"""
        name = "a console"

        def __init__(self):
            self.due, self.logs = [], []

        async def send(self, text):
            if text == "\x03":
                self.due.append("\r\n" + prompt)
            elif text == "\n":
                self.due.append("\r\n131072 bytes\r\n" + prompt + log("one") + erase + prompt + log("two"))
            else:
                self.due.append(text)

        async def recv(self, timeout):
            if not self.due:
                raise asyncio.TimeoutError
            return self.due.pop(0)

    link = Console()
    out = asyncio.run(bt.Shell(link).typed("eeprom size eeprom0"))
    if out != ["131072 bytes"] or [line.rpartition(" ")[2] for line in link.logs] != ["one", "two"]:
        raise Bad(f"typed() gives {out} for the answer and {link.logs} to the log")


def c_reopen():
    """a shell that is opened again: one that shows a prompt and then
    brings none back to vpd show is no shell yet, nor is one whose
    answer has no UUID in it, be it the line with nothing behind it
    or no such line: the wait ends as for a lost link, not with a
    shell that nobody asked and not with a verdict on another BMC;
    its own BMC is taken; where the build has no UUID of its own
    nothing is asked, as before"""
    bt = board_test()

    class Mute:
        """A link whose shell shows its prompt when it is opened, and answers a line with answer, or
        with nothing at all"""
        name = "a console"

        def __init__(self, answer):
            self.due, self.logs, self.typed, self.answer = [], [], [], answer

        async def open(self):
            self.due = ["\r\nuart:~$ "]

        async def close(self):
            pass

        async def send(self, text):
            self.typed.append(text)
            if self.answer is not None:
                self.due.append(text.rstrip("\n") + "\r\n" + self.answer + "uart:~$ ")

        async def recv(self, timeout):
            if not self.due:
                raise asyncio.TimeoutError
            return self.due.pop(0)

    async def reopen(uuid, answer=None):
        sh = bt.Shell(Mute(answer))
        sh.uuid = uuid
        try:
            await sh.reopen(0)
        except bt.LinkLost as e:
            return str(e), sh.link.typed
        return "taken", sh.link.typed
    said = asyncio.run(reopen("one"))
    if not said[0].startswith("no shell back within 0 s: 'vpd show': no prompt back") or said[1] != ["vpd show\n"]:
        raise Bad(f"of a shell that brings no prompt back to vpd show, reopen() says {said}")
    said = asyncio.run(reopen("one", "BMC UUID: \r\nBMC version: sim\r\n"))
    if not said[0].startswith("no shell back within 0 s: 'vpd show' gave no UUID: BMC UUID:") or said[1] != ["vpd show\n"]:
        raise Bad(f"of a BMC that has no UUID yet, reopen() says {said}")
    said = asyncio.run(reopen("one", ""))
    if not said[0].startswith("no shell back within 0 s: 'vpd show' gave no UUID: nothing") or said[1] != ["vpd show\n"]:
        raise Bad(f"of a shell that answers vpd show with its prompt alone, reopen() says {said}")
    said = asyncio.run(reopen("one", "BMC UUID: one\r\nBMC version: sim\r\n"))
    if said != ("taken", ["vpd show\n"]):
        raise Bad(f"of its own BMC, reopen() says {said}")
    said = asyncio.run(reopen(""))
    if said != ("taken", []):
        raise Bad(f"with no UUID to hold, reopen() says {said}")


def hands(sim):
    """Somebody who lets the jobs run, takes the card out and puts it back"""
    return [(ANSWERS, "y"), ("Take the card out", lambda: sim.card(False) or "\n"),
            ("Put the card back", lambda: sim.card(True) or "\n")]


def sd_healthy(*args, faults=(), **how):
    """A run of the sd group on a healthy board whose card is a file: the
    result, the board's state afterwards, and what --check-card says.
    faults: the board's, that are not the card's"""
    tmp = tempfile.mkdtemp(prefix="board-selftest-card-")
    try:
        card = os.path.join(tmp, "card.img")
        with Sim("sd", *faults, options=("--card", card, "--card-size", str(96 << 20))) as sim:
            if "answers" in how:
                how["answers"] = how["answers"](sim)
            r = run(sim, "--all", "--only", "sd", *args, **how)
            state = sim.state()
        check = subprocess.run([sys.executable, "-B", os.path.join(HERE, "test-sd.py"), "--check-card", card],
                               capture_output=True, text=True, timeout=120)
        return r, state, check
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def c_sd():
    """a healthy board with nobody at the bench and --overwrite sd: the
    probes and the images pass, the card detect check needs hands, and
    test-sd.py --check-card reads the card"""
    r, state, check = sd_healthy("--batch", "--overwrite", "sd")
    r.want(0, "PASS: SD slot S2 answers 3 probes: a card of 196608 sectors (96 MiB) each time, card detect reads 1",
           "SKIP: SD slot S2 needs hands", "pattern zeros, 1 MiB written and read back", "pattern random, 1 MiB",
           "PASS: SD slot S2 image of 64 MiB written and read back", "INFO: SD slot S2 holds an image that names itself",
           PASS=8, FAIL=0, SKIP=1, INFO=1)
    if (r.kept(CARD + "probed"), r.kept(CARD + "detect, the card out and in"),
            r.kept(CARD + "written and read back")) != ("PASS", "SKIP", "PASS"):
        raise Bad(f"the status file keeps {r.runs[-1]['results'] if r.runs else 'no run'}", r.out)
    if state["state"] != "idle" or state["rails"] or state["host_on"]:
        raise Bad(f"the board was left as {state}", r.out)
    if check.returncode:
        raise Bad("test-sd.py --check-card does not take the card that board-test.py wrote", check.stdout + check.stderr)


def c_sd_auto_on():
    """a BMC that booted with auto power-on enabled, the host on: the
    script disables auto power-on and powers the host off, each said,
    before the checks, which then run as on a healthy board"""
    r, state, _ = sd_healthy("--batch", "--overwrite", "sd", faults=("auto-on", "host-on"))
    r.want(0, "PASS: SD slot S2 answers 3 probes", "PASS: SD slot S2 image of 64 MiB written and read back",
           PASS=8, FAIL=0, SKIP=1, INFO=1)
    for words in ("auto power-on was enabled: disabled now, and saved",
                  "the host was on, power state said 'Host power state: on': powered off for the checks"):
        if words not in r.out:
            raise Bad(f"the run does not say {words!r}", r.out)
    if state["host_on"] or state["auto_on"]:
        raise Bad(f"the board was left as {state}", r.out)


def c_sd_auto_unsaved():
    """auto power-on enabled, and its disable not saved, though the shell
    says it is done: the flash says what took, so the run stops before
    any check, saying so, and the host is left as it was; the same in a
    run again, with config show saying 0 by then and the flash still 1"""
    with Sim("sd", "auto-on", "host-on", "auto-unsaved") as sim:
        for again in (False, True):
            r = run(sim, "--batch", "--overwrite", "sd", "--all", "--only", "sd")
            r.want(2, PASS=0, FAIL=0, SKIP=0)
            for words in ("could not be disabled for good", "config show -f says host_auto_poweron: 1"):
                if words not in r.out:
                    raise Bad(f"the run{' again' if again else ''} does not say {words!r}", r.out)
            state = sim.state()
            if state["jobs"] or not state["host_on"] or state["auto_saved"] != 1:
                raise Bad(f"the board was left as {state}", r.out)


def c_sd_no_storage():
    """config show -f says there is no persistent storage, which is also
    what a storage that failed to mount says, and may hold auto power-on
    enabled for a later boot: the run stops before any check, saying so"""
    with Sim("sd", "no-storage") as sim:
        r = run(sim, "--batch", "--overwrite", "sd", "--all", "--only", "sd")
        r.want(2, PASS=0, FAIL=0, SKIP=0)
        for words in ("could not be disabled for good", "config show -f says no persistent config storage"):
            if words not in r.out:
                raise Bad(f"the run does not say {words!r}", r.out)
        if sim.state()["jobs"]:
            raise Bad("a job ran", r.out)


def c_sd_operator():
    """somebody at a terminal: asked once whether the jobs may run, then
    the card out and in, then the word yes, an arrow key pressed before
    it; the word shows as it is typed, and everything passes"""
    r, state, check = sd_healthy(answers=lambda sim: hands(sim) + [("IS OVERWRITTEN", ("\x1b[D", "yes"))])
    r.want(0, "with the card out, card detect reads 0 and the job stops at no card",
           "with the card back in, card detect reads 1 and the card initialises twice",
           "image of 64 MiB written and read back", PASS=10, FAIL=0, SKIP=0)
    if r.out.count(ANSWERS) != 1 or r.out.count("[type yes, or Enter to skip]") != 1:
        raise Bad("the two questions were not asked once each", r.out)
    if "[type yes, or Enter to skip] yes\n" not in r.out:
        raise Bad("the word is not shown as it was typed", r.out)
    if check.returncode:
        raise Bad("test-sd.py --check-card does not take the card", check.stdout + check.stderr)


def c_sd_nobody():
    """--batch without --overwrite: no check of the group touches the board"""
    with Sim("sd") as sim:
        r = run(sim, "--batch", "--all", "--only", "sd")
        r.want(0, "needs somebody to say that the BMC may start a job, or --overwrite sd, which also lets the "
               "group's write check OVERWRITE", "needs hands", PASS=0, FAIL=0, SKIP=3)
        if sim.state()["jobs"]:
            raise Bad("a job ran with nobody having said that it may", r.out)



def c_sd_declined():
    """n at the question: that check and the rest of the group are skipped,
    and no job runs"""
    with Sim("sd") as sim:
        r = run(sim, "--all", "--only", "sd", answers=[(ANSWERS, "n")])
        r.want(0, "SKIP: SD slot S2 not run: the BMC may not use slot S2", "as answered earlier in this run",
               PASS=0, FAIL=0, SKIP=3)
        if sim.state()["jobs"] or r.out.count(ANSWERS) != 1:
            raise Bad("a job ran, or the question came twice", r.out)


def c_sd_no_word():
    """the word not typed, at a terminal and where there is none: nothing
    is written"""
    with Sim("sd") as sim:
        r = run(sim, "--all", "--test", "card written", answers=[(ANSWERS, "y"), ("IS OVERWRITTEN", "\n")])
        r.want(0, "SKIP: SD slot S2 not overwritten: not agreed to", PASS=0, FAIL=0, SKIP=1)
        r = run(sim, "--all", "--test", "card written", answers=[(ANSWERS, "y"), ("IS OVERWRITTEN", "y")])
        r.want(0, "SKIP: SD slot S2 not overwritten: not agreed to", PASS=0, FAIL=0, SKIP=1)
        # No terminal, and a stream of answers: the question takes its y, the word is not taken
        r = run(sim, "--all", "--test", "card written", feed="y\nyes\nyes\nyes\n")
        r.want(0, "there is no terminal to agree at, and no --overwrite sd", PASS=0, FAIL=0, SKIP=1)
        if sim.state()["written"]:
            raise Bad("the card was written without the word", r.out)


def sd_fault(fault, *words, test=None, answers=None, status=1, **counts):
    with Sim("sd", *fault.split()) as sim:
        args = ["--all"] + (["--test", test] if test else ["--only", "sd"])
        if answers is None:
            args += ["--batch", "--overwrite", "sd"]
        r = run(sim, *args, answers=answers(sim) if answers else None)
        r.want(status, *words, **counts)
        return r, sim.state()


def c_sd_no_card():
    """an empty slot: one FAIL that names the explanation, and the write
    of that run is not tried; the write check by itself stops at its
    first image"""
    r, state = sd_fault("no-card", "FAIL: SD slot S2 probe 1 of 3: the BMC says: no card "
                        "(scripts/bringup/test-sd.py --explain no-card); the BMC logged: S2: no card",
                        "SKIP: SD slot S2 not run: this run's probe of the card failed: no card", FAIL=1, PASS=0)
    if state["written"]:
        raise Bad("the card was written", r.out)
    sd_fault("no-card", "pattern zeros, 1 MiB: the BMC says: no card (scripts/bringup/test-sd.py --explain no-card)",
             "INFO: SD slot S2 may hold part of the test data", test="card written", FAIL=1, PASS=0)


def c_sd_rails():
    """a rail that does not come up: the BMC's words, the explanation and
    its log line, and nothing more of the group runs: nobody is asked to
    take a card out of a slot whose power is in doubt"""
    r, _ = sd_fault("rails", "probe 1 of 3: the BMC says: slot power failed (scripts/bringup/test-sd.py --explain "
                    "rails); the BMC logged: ", "SKIP: SD slot S2 not run: this run's probe of the card failed: slot "
                    "power failed", answers=hands, FAIL=1, PASS=0, SKIP=2)
    if ">> Take the card out" in r.out:
        raise Bad("the card detect check ran behind a slot whose power failed", r.out)


def c_sd_pattern():
    """a card that does not take one pattern: the others pass, a line
    names the explanation of data lines, and the image is not written"""
    r, _ = sd_fault("pattern", "FAIL: SD slot S2 pattern 0f, 1 MiB: the BMC says: write failed "
                    "(scripts/bringup/test-sd.py --explain write); the BMC logged: ",
                    "5 of 6 patterns were written and read back",
                    "(scripts/bringup/test-sd.py --explain pattern); the image is not written",
                    "INFO: SD slot S2 holds test data", test="card written", FAIL=1, PASS=5)
    if "image of 64 MiB" in "\n".join(r.lines):
        raise Bad("the image was written behind a pattern that failed", r.out)
    # No pattern passes: nothing is said of single data lines
    sd_fault("write=5000", "INFO: SD slot S2 0 of 6 patterns were written and read back; the image is not written",
             test="card written", FAIL=6, PASS=0)


def c_sd_detect():
    """card detect that reads the wrong way round, that is stuck, and an
    image that has none: said as test-sd.py's detect says it. The first
    is a probe that says no card with a card in: the card detect check
    still runs behind it and says why, and the card is not written"""
    sd_fault("cd-inverted", "probe 1 of 3: the BMC says: no card", "card detect reads the wrong way round",
             "--explain detect", "SKIP: SD slot S2 not run: this run's probe of the card failed: no card",
             answers=hands, FAIL=2, PASS=0, SKIP=1)
    sd_fault("cd-stuck", "with the card out, card detect still reads 1", "--explain detect", test="card detect",
             answers=hands, FAIL=1, PASS=0)
    sd_fault("no-detect", "SKIP: SD slot S2 this image reads no card detect", test="card detect", answers=hands,
             status=0, FAIL=0, PASS=0, SKIP=1)
    sd_fault("no-detect", "PASS: SD slot S2 answers 3 probes", "each time, this image reads no card detect",
             test="card probed", status=0, FAIL=0, PASS=1)
    # A card that does not answer when it is back: the line has what the BMC logged then, not with the card out
    r, _ = sd_fault("no-answer", "with the card out, card detect reads 0 and the job stops at no card",
                    "with the card back in, the BMC says: card init failed", test="card detect", answers=hands,
                    FAIL=1, PASS=1)
    if "the BMC logged: S2: no card" in r.out:
        raise Bad("the FAIL line of the card that is back has a log line of the card that was out", r.out)


def c_sd_hot_reset():
    """a BMC that resets when the card is put back: a FAIL of its own, not
    two probes that pass on a driver fresh from the boot; the same where
    its console says nothing while it boots and the shell is opened again"""
    sd_fault("hot-reset", "the BMC reset when the card was put back", "--explain reset", test="card detect",
             answers=hands, FAIL=1, PASS=1)
    sd_fault("hot-reset boot-mute=8", "the BMC reset when the card was put back", "--explain reset",
             test="card detect", answers=hands, FAIL=1, PASS=1)


def c_sd_stranger():
    """a console that is another BMC's once the shell is opened again, as
    a tty's name gives with another adapter behind it: the run ends
    there, before the check that would write the card"""
    with Sim("sd", "hot-reset", "boot-mute=8", "stranger") as sim:
        r = run(sim, "--all", "--only", "sd", "--overwrite", "sd", answers=hands(sim))
        r.want(2, "FAIL: SD slot S2 the shell that came back is not that of the BMC with UUID", FAIL=1)
        if "vpd show there says BMC UUID: " not in r.out or "2 of 3 checks ran" not in r.out:
            raise Bad("the run did not end at the other BMC's shell, saying what answered there", r.out)
        if sim.state()["written"]:
            raise Bad("the card was written", r.out)


def c_sd_keys_ahead():
    """keys that were typed before a prompt was up answer nothing: a key
    too many behind an answer, which would skip the step that follows,
    and the word yes typed before it is asked for, which must not give
    leave to overwrite"""
    r, state, check = sd_healthy(answers=lambda sim: [
        (ANSWERS, "ys"), ("Take the card out", lambda: sim.card(False) or "\n"),
        ("Put the card back", lambda: sim.card(True) or "\nyes\n"), ("IS OVERWRITTEN", "\n")])
    r.want(0, "with the card out, card detect reads 0 and the job stops at no card",
           "with the card back in, card detect reads 1 and the card initialises twice",
           "SKIP: SD slot S2 not overwritten: not agreed to", PASS=3, FAIL=0, SKIP=1)
    if state["written"]:
        raise Bad("the card was written on a word typed before it was asked for", r.out)




def c_sd_release():
    """the rails that a check before held are released before a job: the
    card detect line is read with them held, and the probe then runs"""
    with Sim("sd") as sim:
        r = run(sim, "--batch", "--all", "--test", "SDIO1_DET", "--test", "card probed", "--overwrite", "sd")
        r.want(0, "INFO: host rails held up to MPM54304_EN, the host in reset", "PASS: SD slot S2 answers 3 probes",
               FAIL=0, PASS=1)


def c_sd_left():
    """a job that an earlier client left in the BMC: waited for before the
    check's own jobs, and said"""
    with Sim("sd", "left", options=("--data-timeout", "8", "--stalled-after", "1")) as sim:
        r = run(sim, "--batch", "--all", "--test", "card probed", "--overwrite", "sd")
        r.want(0, "INFO: SD slot S2 had a job still writing", "PASS: SD slot S2 answers 3 probes", FAIL=0, PASS=1)


def c_sd_no_data():
    """a card that answers and sends no data: the shell gives the probe up
    after its 30 s, and the script waits for the job and says how it ended"""
    with Sim("sd", "no-data", options=("--data-timeout", "34", "--stalled-after", "3")) as sim:
        r = run(sim, "--batch", "--all", "--test", "card probed", "--overwrite", "sd")
        r.want(1, "FAIL: SD slot S2 probe 1 of 3: the BMC says: card init failed "
               "(scripts/bringup/test-sd.py --explain no-answer)", FAIL=1, PASS=0)
        if "  .. SD slot S2: a job is starting (stalled): waiting up to 400 s for it to end" not in r.out:
            raise Bad("the wait for the job is not said", r.out)


def c_sd_interrupt():
    """Ctrl-C while the image is read back: the BMC's job is ended, the
    board is idle with its rails down, and the check has no result"""
    with Sim("sd", options=("--rate", "8")) as sim:
        r = run(sim, "--batch", "--all", "--test", "card written", "--overwrite", "sd",
                interrupt=lambda out: "pattern random, 1 MiB written" in out and sim.state()["state"] == "verifying")
        r.want(130, "INFO: SD slot S2 had a job still verifying: asked to stop; last job: failed: aborted", FAIL=0)
        state = sim.state()
        if "Stopped by Ctrl-C" not in r.out or "  .. stopped: the card may hold test data" not in r.out:
            raise Bad("the run does not say how it stopped", r.out)
        if state["state"] != "idle" or state["rails"] or r.kept(CARD + "written and read back"):
            raise Bad(f"the board was left as {state}, the check kept as {r.kept(CARD + 'written and read back')}", r.out)


def c_sd_probe_interrupt():
    """Ctrl-C while a probe waits for a card that sends no data: the run
    says that the BMC's probe may still be running, the slot powered"""
    with Sim("sd", "no-data", options=("--data-timeout", "6")) as sim:
        r = run(sim, "--batch", "--all", "--test", "card probed", "--overwrite", "sd",
                interrupt=lambda out: sim.state()["state"] == "starting")
        r.want(130, FAIL=0, PASS=0)
        if "  .. stopped: the BMC's probe may still be running, the slot powered" not in r.out:
            raise Bad("the run does not say what it left", r.out)


def c_nor():
    """a healthy board with nobody at the bench and --overwrite nor: three
    probes, four passes, and the flash is blank at the end"""
    with Sim("nor") as sim:
        r = run(sim, "--batch", "--all", "--only", "nor", "--overwrite", "nor")
        r.want(0, "PASS: boot flash U19 answers 3 probes: c2 20 18, 4096 sectors (16 MiB) each time; the first was "
               "the flash writer's first job since the BMC booted", "00 in every sector: 4096 sectors written",
               "data of its own in every page: 4096 sectors written",
               "the same data again: nothing to write, all 4096 sectors hold their own",
               "ff in every sector: 4096 sectors written", "INFO: boot flash U19 is blank", PASS=5, FAIL=0, SKIP=0)
        state = sim.state()
        if not state["blank"] or state["state"] != "idle":
            raise Bad(f"the board was left as {state}", r.out)
        if (r.kept(FLASH + "probed"), r.kept(FLASH + "written and read back, every sector")) != ("PASS", "PASS"):
            raise Bad(f"the status file keeps {r.runs[-1]['results']}", r.out)
        # What passed is not chosen again: a second run of the never-passed checks runs nothing
        r = run(sim, "--batch", "--only", "nor", "--overwrite", "nor")
        r.want(0, PASS=0, FAIL=0, SKIP=0)
        if sim.state()["jobs"] != state["jobs"]:
            raise Bad("a second run of the checks that never passed started a job", r.out)


def c_nor_operator():
    """somebody at a terminal: the question, then the word, typed a key
    at a time with its Enter last, and a no to the question skips both
    checks"""
    with Sim("nor") as sim:
        r = run(sim, "--all", "--only", "nor", answers=[(ANSWERS, "y"), ("IS OVERWRITTEN", ("y", "e", "s", "\n"))])
        r.want(0, "INFO: boot flash U19 is blank", PASS=5, FAIL=0, SKIP=0)
        jobs = sim.state()["jobs"]
        r = run(sim, "--all", "--only", "nor", answers=[(ANSWERS, "n")])
        r.want(0, "SKIP: boot flash U19 not run: the BMC may not take the boot flash", PASS=0, FAIL=0, SKIP=2)
        if sim.state()["jobs"] != jobs:
            raise Bad("a job ran behind a no", r.out)


def nor_fault(fault, *words, test="U19 probed", options=(), status=1, **counts):
    """A run of one check of the nor group, or of both where test is None"""
    with Sim("nor", *([fault] if fault else []), options=options) as sim:
        r = run(sim, "--batch", "--all", *(["--test", test] if test else ["--only", "nor"]), "--overwrite", "nor")
        r.want(status, *words, **counts)
        return r, sim.state()


def c_nor_probe():
    """no flash, a flash that only the first probe misses, another part,
    and a BMC that resets in a probe: each named as test-nor.py names it,
    and only the flash that the first probe alone missed is written in
    that run"""
    nor_fault("no-flash", "FAIL: boot flash U19 the BMC says: no flash, 3 times (scripts/bringup/test-nor.py "
              "--explain no-flash)", "SKIP: boot flash U19 not run: this run's probe of the flash failed: no flash",
              test=None, FAIL=1, PASS=0, SKIP=1)
    nor_fault("cold", "no flash answered the first probe, before which the BMC's status showed no job that had "
              "reached the flash, and the next 2 found c2 20 18, 4096 sectors (16 MiB) (scripts/bringup/test-nor.py "
              "--explain cold)", "INFO: boot flash U19 is blank", test=None, FAIL=1, PASS=4)
    nor_fault(None, "answers ef 40 18, 4096 sectors (16 MiB), 3 times: this board's part answers c2 20 18, 4096 "
              "sectors (16 MiB) (scripts/bringup/test-nor.py --explain part)", "SKIP: boot flash U19 not run: this "
              "run's probe found another part than this board's", options=("--id", "ef4018"), test=None,
              FAIL=1, PASS=0, SKIP=1)
    nor_fault("reset-probe", "FAIL: boot flash U19 the BMC reset during the probe: it knows of no job any more "
              "(scripts/bringup/test-nor.py --explain reset)", "SKIP: boot flash U19 not run: this run's probe of "
              "the flash failed", test=None, FAIL=1, PASS=0, SKIP=1)
    # A cold flash that then answers as another part is not written either
    nor_fault("cold", "--explain cold)", "SKIP: boot flash U19 not run: this run's probe found another part than this "
              "board's: c2 20 19, 8192 sectors (32 MiB)", options=("--flash-size", "33554432"), test=None,
              FAIL=1, PASS=0, SKIP=1)


def c_nor_part():
    """the check that writes, in a run without the check that probes: it
    probes once itself and writes to no other part than the board's, be
    it of the board's size or a larger one, of which the passes would
    reach half, nor to a flash that its probe fails on; the board's own
    part is written"""
    for options, part in ((("--id", "ef4018"), "ef 40 18, 4096 sectors (16 MiB)"),
                          (("--flash-size", "33554432"), "c2 20 19, 8192 sectors (32 MiB)")):
        r, state = nor_fault(None, "SKIP: boot flash U19 not run: its probe found another part than this board's: "
                             f"{part} (scripts/bringup/test-nor.py --explain part)", options=options,
                             test="U19 written", status=0, PASS=0, FAIL=0, SKIP=1)
        if state["written"] or state["erased"] or state["jobs"] != 1:
            raise Bad(f"a flash that is not the board's part was left as {state}", r.out)
    r, state = nor_fault("no-flash", "SKIP: boot flash U19 not run: its probe of the flash failed: no flash "
                         "(scripts/bringup/test-nor.py --explain no-flash)", test="U19 written", status=0,
                         PASS=0, FAIL=0, SKIP=1)
    if state["written"] or state["erased"]:
        raise Bad(f"a flash that did not answer the probe was left as {state}", r.out)
    r, state = nor_fault(None, "INFO: boot flash U19 is blank", test="U19 written", status=0, PASS=4, FAIL=0, SKIP=0)
    if state["jobs"] != 5 or not state["blank"]:
        raise Bad(f"one probe and four passes are five jobs, and the board was left as {state}", r.out)


def c_nor_verify():
    """a cell that does not program: the first pass fails there, the line
    sends the reader to test-nor.py's own pass, and no later pass runs"""
    r, state = nor_fault("verify=0x184000", "FAIL: boot flash U19 00 in every sector: the BMC says: verify mismatch, "
                         "after 1589248 of 16777216 bytes", "the test zero of scripts/bringup/test-nor.py goes on",
                         "the BMC logged: ", "INFO: boot flash U19 may hold test data, the passes behind this one "
                         "not run", test="U19 written", FAIL=1, PASS=0)
    if "verify mismatch at 0x184000" not in r.out:
        raise Bad("the BMC's log line with the address is not in the FAIL line", r.out)
    # Words that test-nor.py's tables do not know lead to the procedure's page
    nor_fault("odd=100000", "00 in every sector: the BMC says: odd failure, after 98304 of 16777216 bytes",
              "(docs/nor-slt.md, \"When a test fails\")", test="U19 written", FAIL=1, PASS=0)


def c_nor_forget():
    """a flash that does not keep its data: the pass that sends the same
    data again finds a sector to write"""
    nor_fault("forget=0x2000", "the same data again: 1 sectors differed and were written again "
              "(scripts/bringup/test-nor.py --explain changed)", test="U19 written", FAIL=1, PASS=2)


def c_nor_stuck():
    """a flash that stops answering in the middle of a pass: the job is
    waited for, then called stuck, and a next run does not run the
    group's other check"""
    with Sim("nor", "stall=2000000") as sim:
        r = run(sim, "--batch", "--all", "--only", "nor", "--overwrite", "nor")
        r.want(1, "00 in every sector: the BMC says: the job has not moved for 15 s: nor status says writing (stalled)",
               "FAIL: boot flash U19 its job not ended: a job is stuck in the BMC, writing (stalled): only a reset "
               "of the BMC ends it", FAIL=2, PASS=1)
        # The same board, the job still there: the first check finds it, and the group's other check is not run
        r = run(sim, "--batch", "--all", "--only", "nor", "--overwrite", "nor")
        r.want(1, "FAIL: boot flash U19 a job is stuck in the BMC", "SKIP: boot flash U19 not run: a job is stuck "
               "in the BMC (nor status: writing (stalled)), which keeps host power locked out: reset the BMC",
               FAIL=1, PASS=0, SKIP=1)


def c_nor_interrupt():
    """Ctrl-C in the middle of a pass, at a sector that the flash takes
    four seconds over: the BMC's job is ended and the check has no result"""
    with Sim("nor", "stall=1000000", options=("--stall-time", "4")) as sim:
        r = run(sim, "--batch", "--all", "--test", "U19 written", "--overwrite", "nor",
                interrupt=lambda out: sim.state()["written"] > 240)
        r.want(130, "INFO: boot flash U19 had a job still writing: asked to stop; last job: failed: aborted",
               FAIL=0, PASS=0)
        state = sim.state()
        if "  .. stopped: the boot flash may hold part of the test data" not in r.out or state["state"] != "idle" or \
                r.kept(FLASH + "written and read back, every sector"):
            raise Bad(f"the board was left as {state}", r.out)


def c_nor_hold():
    """a hold typed in the shell before the run, on a board whose flash
    misses its first probe: the check asks the hold to stop and says so,
    and the flash is still named as cold, though a job had run"""
    with Sim("nor", "cold") as sim:
        console = os.open(sim.tty, os.O_WRONLY | os.O_NOCTTY)
        os.write(console, b"nor hold 300\r")
        os.close(console)
        time.sleep(0.5)
        r = run(sim, "--batch", "--all", "--test", "U19 probed", "--overwrite", "nor")
        r.want(1, "INFO: boot flash U19 had a job still holding: asked to stop; last job: failed: aborted",
               "(scripts/bringup/test-nor.py --explain cold)", FAIL=1, PASS=0)
        if sim.state()["aborts"] != 1:
            raise Bad("the hold was not asked to stop once", r.out)


def c_nor_other_group():
    """--overwrite sd says nothing of the flash: its question and its word
    are still asked; and on a build with no card writer the sd checks say so"""
    with Sim("nor") as sim:
        r = run(sim, "--all", "--only", "sd,nor", "--overwrite", "sd", answers=[(ANSWERS, "y"), ("IS OVERWRITTEN", "\n")])
        r.want(0, "SKIP: SD slot S2 is not on this build: its shell has no sd command",
               "SKIP: boot flash U19 not overwritten: not agreed to", PASS=1, FAIL=0, SKIP=4)
        if r.out.count(ANSWERS) != 1 or not sim.state()["blank"]:
            raise Bad("--overwrite sd answered for the flash", r.out)


def c_usage():
    """--overwrite takes sd and nor, and nothing else"""
    r = subprocess.run([sys.executable, "-B", TEST, "--overwrite", "mux", "--tty", "/dev/null"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 2 or "--overwrite takes sd and nor" not in r.stderr:
        raise Bad(f"exit status {r.returncode}", r.stdout + r.stderr)


CASES = [
    ("list", c_list), ("tables", c_tables), ("usage", c_usage), ("power-steps", c_power_steps),
    ("power-trip", c_power_trip), ("scope-trip", c_scope_trip), ("hse", c_hse),
    ("board-test-lines", c_board_test_lines), ("put-back", c_put_back), ("loop-put-back", c_loop_put_back), ("i2c-target", c_i2c_target),
    ("pmic-decoders", c_pmic_decoders),
    ("typed-log", c_typed_log), ("reopen", c_reopen),
    ("sd", c_sd), ("sd-auto-on", c_sd_auto_on), ("sd-auto-unsaved", c_sd_auto_unsaved), ("sd-no-storage", c_sd_no_storage), ("sd-operator", c_sd_operator), ("sd-nobody", c_sd_nobody),
    ("sd-declined", c_sd_declined), ("sd-no-word", c_sd_no_word),
    ("sd-no-card", c_sd_no_card), ("sd-rails", c_sd_rails), ("sd-pattern", c_sd_pattern),
    ("sd-detect", c_sd_detect), ("sd-hot-reset", c_sd_hot_reset), ("sd-stranger", c_sd_stranger),
    ("sd-keys-ahead", c_sd_keys_ahead),
    ("sd-release", c_sd_release), ("sd-left", c_sd_left),
    ("sd-no-data", c_sd_no_data), ("sd-interrupt", c_sd_interrupt), ("sd-probe-interrupt", c_sd_probe_interrupt),
    ("nor", c_nor), ("nor-operator", c_nor_operator), ("nor-probe", c_nor_probe), ("nor-part", c_nor_part),
    ("nor-verify", c_nor_verify), ("nor-forget", c_nor_forget), ("nor-stuck", c_nor_stuck),
    ("nor-interrupt", c_nor_interrupt), ("nor-hold", c_nor_hold), ("nor-other-group", c_nor_other_group),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cases", nargs="*", metavar="CASE", help="cases to run in place of all")
    ap.add_argument("--jobs", type=int, default=4, metavar="N", help="cases to run at a time (4)")
    ap.add_argument("--list", action="store_true", help="name the cases, and exit")
    ap.add_argument("--show", action="store_true", help="print what the script said in a case that fails")
    a = ap.parse_args()
    if a.list:
        for name, fn in CASES:
            print(f"{name:<16}{' '.join(fn.__doc__.split())}")
        return 0
    table = dict(CASES)
    for name in a.cases:
        if name not in table:
            ap.error(f"{name}: no such case, --list names them")
    todo = a.cases or [name for name, fn in CASES]

    def one(name):
        began = time.monotonic()
        try:
            table[name]()
            return name, "ok", "", "", time.monotonic() - began
        except Bad as e:
            return name, "BAD", str(e), e.out, time.monotonic() - began
        except Exception as e:      # a case that falls over is a case that failed
            return name, "BAD", f"{type(e).__name__}: {e}", "", time.monotonic() - began

    bad = 0
    began = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
        for name, verdict, why, out, took in pool.map(one, todo):
            print(f"{verdict:<5}{name:<16}{took:6.1f} s  {why}", flush=True)
            bad += verdict == "BAD"
            if out and a.show:
                print("\n".join("    | " + line for line in out.splitlines()))
    print(f"=== {len(todo) - bad} of {len(todo)} cases passed" + (f", {bad} FAILED" if bad else "")
          + f", in {time.monotonic() - began:.0f} s")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
