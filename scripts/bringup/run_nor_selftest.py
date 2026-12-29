#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_nor_selftest.py [--slow] [--jobs N] [CASE ...]

Self-test of scripts/bringup/test-nor.py: checks the test itself, without
a board. It does not test the firmware: docs/nor.md, "Testing the flash
writer", lists what does. Each case starts a simulated
board (scripts/bringup/nor_sim.py), healthy or with a fault, runs the test
against it as a person would and checks what it did: the exit status, the
verdict of every test, which explanation it gave under a failure, the
tests it did not run, and what the simulated board did and its flash holds
afterwards.
A few cases need no simulated board: nothing answers the test there, or
they check the test's own tables against the tree: that every document an
explanation points at has the section it names, and that every job error
the test and the simulated board know is one src/nor.c can report. One
checks the simulated board itself: that the job of a BMC that has reset
leaves the board alone. One runs scripts/nor-write.py against it.

    run_nor_selftest.py             under two minutes
    run_nor_selftest.py --slow      under three: plus the cases that wait
                                    out time limits, and every test on a
                                    healthy board
    run_nor_selftest.py --list
    run_nor_selftest.py no-flash protected

The test runs as it does for a board, with its own waits. A pass says that
it reports what the simulated board does: it says nothing about a real
board, and the simulated one is written from the same reading of src/nor.c
as the test. With --slow and no case named, the run also checks that its
cases have between them run every test of test-nor.py, used every fault of
nor_sim.py and reached every explanation of --explain. Needs Python 3.8
or later, and pyserial, as the test does for the console: without it only
the cases that need no simulated board run.
"""
import argparse
import base64
import concurrent.futures
import contextlib
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zlib
from tty import setraw

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TEST = os.path.join(HERE, "test-nor.py")
SIM = os.path.join(HERE, "nor_sim.py")
NOR_C = os.path.join(ROOT, "src", "nor.c")
NOR_WRITE = os.path.join(ROOT, "scripts", "nor-write.py")
BOARD = "probe interlock zero unique reread client erase"
FIRMWARE = ("probe shell sizes loop http interlock short toolarge abort_writing second "
            "pieces client")
MIB = 1024 * 1024
# What the cases of this run have done between them: the tests that ended
# with a verdict of their own, the faults of the simulated boards, and the
# explanations that were printed
RAN = set()
USED = set()
REACHED = set()


class Bad(Exception):
    """A case did not go as it must: what was wrong, and what the test
    had printed"""

    def __init__(self, text, out=""):
        super().__init__(text)
        self.out = out


class Left(Exception):
    """A case that this computer cannot run: why"""


class Sim:
    """A simulated board in a process of its own: an Atlantis SLT with its
    16 MiB of boot flash, unless the case says otherwise"""

    def __init__(self, *faults, nucleo=False, flash=None, size=None, sector=None, ident=None,
                 stall_time=None, idle=None, rate=0, kernel_shell=False):
        serial()
        self.dir = tempfile.mkdtemp(prefix="nor-selftest-")
        argv = [sys.executable, SIM, "--http", "0", "--stalled-after", "3", "--rate", str(rate)]
        argv += ["--stall-time", str(stall_time)] if stall_time else []
        argv += ["--idle", str(idle)] if idle else []
        argv += ["--nucleo"] if nucleo else []
        argv += ["--flash", flash] if flash else []
        argv += ["--flash-size", str(size)] if size else []
        argv += ["--sector-size", str(sector)] if sector else []
        argv += ["--id", ident] if ident else []
        argv += ["--kernel-shell"] if kernel_shell else []
        USED.update(word.partition("=")[0] for word in faults)
        self.p = subprocess.Popen(argv + list(faults), stdout=subprocess.PIPE, text=True)
        # Its console, then its address
        lines = self.p.stdout.readline(), self.p.stdout.readline()
        found = re.search(r"http://[\d.:]+", lines[1])
        if not lines[0].startswith("console ") or not found:
            self.close()
            raise Bad(f"nor_sim.py {' '.join(argv[2:] + list(faults))} did not start")
        self.tty = lines[0].split()[1]
        self.url = found.group(0)
        self.pw = os.path.join(self.dir, "password")
        with open(self.pw, "w") as f:
            f.write("sim\n")

    def state(self):
        with urllib.request.urlopen(self.url + "/sim/state", timeout=10) as r:
            return json.load(r)

    def type(self, command):
        """Somebody else types a command in the shell of the board's BMC"""
        with open(self.tty, "wb", buffering=0) as console:
            console.write(command.encode() + b"\r")

    def close(self):
        self.p.kill()
        self.p.wait()
        self.p.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Result:
    def __init__(self, status, out, real=True):
        self.status = status
        self.out = out
        # Wrapped lines put back together, for looking for words
        self.flat = re.sub(r"\s+", " ", out)
        if real:
            # Not what --explain prints: that reaches nothing
            RAN.update(re.findall(r"^(?:PASS|FAIL) (\w+)", out, re.M))
            REACHED.update(self.explained())

    def verdict(self, name):
        m = re.search(rf"^(PASS|FAIL|SKIP|STOP) {re.escape(name)}\b", self.out, re.M)
        return m.group(1) if m else None

    def explained(self):
        return re.findall(r"What it means \(([\w-]+)\)", self.out)

    def want(self, status, verdicts="", keys=None, words=(), nowords=()):
        """Check the exit status, 'test=VERDICT ...', the explanations
        given and words that must or must not be in the output"""
        if self.status != status:
            raise Bad(f"exit status {self.status}, expected {status}", self.out)
        for pair in verdicts.split():
            name, _, verdict = pair.partition("=")
            if self.verdict(name) != (verdict if verdict != "NONE" else None):
                raise Bad(f"{name}: {self.verdict(name)}, expected {verdict}", self.out)
        if keys is not None and sorted(set(self.explained())) != sorted(keys):
            raise Bad(f"explained {sorted(set(self.explained()))}, expected {sorted(keys)}",
                      self.out)
        for word in words:
            if word not in self.flat:
                raise Bad(f"the output lacks {word!r}", self.out)
        for word in nowords:
            if word in self.flat:
                raise Bad(f"the output has {word!r}", self.out)
        return self


def run(sim, *args, yes=True, password=True, timeout=300, interrupt=None, terminal=False,
        typed=None, during=None, test=TEST):
    """Run test-nor.py: BMC and TTY in args stand for the simulated board's
    address and console, and where BMC is named without a console the run
    gets the board's. interrupt: text of its output after which the run
    gets a Ctrl-C. terminal: its output and input are a terminal, where
    typed is typed at the question. during: text of its output, and what
    is called once when that has come. test: the copy of the test to
    run."""
    logs = tempfile.mkdtemp(prefix="nor-selftest-log-")
    argv = [sys.executable, test, "--log-dir", logs] + (["--yes"] if yes else [])
    if sim and password:
        argv += ["--password-file", sim.pw]
    if sim and "BMC" in args and "--tty" not in args:
        argv += ["--tty", sim.tty]
    argv += [a.replace("BMC", sim.url).replace("TTY", sim.tty) if sim else a for a in args]
    if any(a.startswith("http://") for a in argv):  # the simulator is a loopback http:// BMC
        argv.append("--insecure")
    master = None
    if terminal:
        master, slave = pty.openpty()
        p = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=subprocess.STDOUT,
                             start_new_session=True)
        os.close(slave)
        fd = master
    else:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        fd = p.stdout.fileno()
    raw = b""
    end = time.monotonic() + timeout
    try:
        while True:
            if not select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
                raise Bad(f"the test did not end in {timeout} s", raw.decode(errors="replace"))
            try:
                piece = os.read(fd, 65536)
            except OSError:     # a terminal whose last writer has gone
                piece = b""
            if not piece:
                break
            raw += piece
            if interrupt and interrupt.encode() in raw:
                time.sleep(0.5)
                p.send_signal(signal.SIGINT)
                interrupt = None
            if typed and b"Type yes to go on: " in raw:
                os.write(master, typed.encode())
                typed = None
            if during and during[0].encode() in raw:
                during[1]()
                during = None
        p.wait(timeout=max(1, end - time.monotonic()))
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        if master is not None:
            os.close(master)
        else:
            p.stdout.close()
        shutil.rmtree(logs, ignore_errors=True)
    out = raw.decode(errors="replace").replace("\r\n", "\n")
    # The line of progress of a terminal is no part of what the run said
    out = re.sub(r"\r[^\n]*?\r", "", out)
    if "Traceback (most recent call last)" in out or "the test itself fell over" in out:
        raise Bad("the test fell over", out)
    return Result(p.returncode, out, "--explain" not in args)


def serial():
    try:
        import serial   # noqa: F401
    except ImportError:
        raise Left("no pyserial") from None


@contextlib.contextmanager
def nobody(answer=None):
    """A port of this computer where something that is no BMC listens: it
    closes every connection at once, or sends answer first. Gives the
    address, and a console that nobody is behind."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c, contextlib.suppress(OSError):
                if answer:
                    c.settimeout(5)
                    c.recv(4096)
                    c.sendall(answer)

    threading.Thread(target=serve, daemon=True).start()
    master, slave = pty.openpty()
    try:
        yield "http://127.0.0.1:%d" % srv.getsockname()[1], os.ttyname(slave)
    finally:
        # Out of accept() first: a close alone would leave the thread in it
        with contextlib.suppress(OSError):
            srv.shutdown(socket.SHUT_RDWR)
        srv.close()
        os.close(master)
        os.close(slave)


@contextlib.contextmanager
def relayed(sim):
    """The simulated board's console behind a second pseudo-terminal, which
    a case can take away in mid-run: gives its name, and what takes it
    away"""
    master, slave = pty.openpty()
    # No echo and no line editing: what the simulated board prints must not
    # come back to it as if it were typed
    setraw(slave)
    far = os.open(sim.tty, os.O_RDWR | os.O_NOCTTY)
    over = threading.Event()

    def relay():
        while not over.is_set():
            for fd in select.select([master, far], [], [], 0.1)[0]:
                with contextlib.suppress(OSError):
                    os.write(far if fd == master else master, os.read(fd, 4096))

    def lose():
        # Whoever reads the second terminal gets an error from here on
        over.set()
        th.join()
        os.close(master)

    th = threading.Thread(target=relay, daemon=True)
    th.start()
    try:
        yield os.ttyname(slave), lose
    finally:
        if not over.is_set():
            lose()
        os.close(far)
        os.close(slave)


def between(sim, data):
    """Run scripts/nor-write.py with data in pieces while another client
    tries to get in between two of them, with a request that the BMC turns
    down and that it does not end: what tool() returns"""
    host, _, port = sim.url[len("http://"):].rpartition(":")
    over = threading.Event()
    held = []

    def other():
        # Not before the tool's first piece has started its write. A try
        # that the simulated board does not take is one more that failed
        with contextlib.suppress(OSError):
            while not over.is_set() and sim.state()["state"] != "writing":
                time.sleep(0.002)
        while not over.is_set():
            with contextlib.suppress(OSError):
                s = socket.create_connection((host, int(port)), timeout=10)
                s.sendall(b"POST /nor/write HTTP/1.1\r\nHost: sim\r\nAuthorization: Basic "
                          + base64.b64encode(b"admin:sim") + b"\r\nContent-Length: 4096\r\n"
                          b"Content-Range: bytes 0-4095\r\n\r\n")
                if b" 416" in s.recv(4096):
                    # Inside its request, which keeps the endpoint
                    held.append(s)
                    return
                s.close()

    th = threading.Thread(target=other, daemon=True)
    th.start()
    try:
        return tool(sim, data, "--pieces", "4096")
    finally:
        over.set()
        th.join()
        for s in held:
            s.close()


def pings():
    """Can this computer ping, as a pass over the flash does for its
    figures: not every one lets a user"""
    try:
        return bool(shutil.which("ping")) and subprocess.run(
            ["ping", "-n", "-c", "1", "-q", "127.0.0.1"], capture_output=True,
            timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def tool(sim, data, *options, password=True):
    """Run scripts/nor-write.py with data as its image: the exit status
    and the last line that it printed"""
    img = os.path.join(sim.dir, "tool.img")
    with open(img, "wb") as f:
        f.write(data)
    argv = [sys.executable, NOR_WRITE, "--insecure",  # the simulator is a loopback http:// BMC
            "--password-file", sim.pw if password else os.devnull]
    r = subprocess.run(argv + list(options) + [sim.url, img], capture_output=True, text=True,
                       timeout=120)
    lines = (r.stdout + r.stderr).strip().splitlines()
    return r.returncode, lines[-1] if lines else ""


# ------------------------------------------------------------------- cases

def c_healthy():
    """The validation of an Atlantis SLT: all seven tests pass, and the
    flash is left blank"""
    with Sim() as sim:
        r = run(sim, "BMC").want(
            0, " ".join(f"{t}=PASS" for t in BOARD.split()),
            keys=[], words=["=== PASS: 7 passed", "the boot flash path of an Atlantis SLT board",
                            "a flash answers: c2 20 18, 16777216 bytes (16 MiB), in sectors of "
                            "4096 bytes; it is the first job since the BMC booted",
                            "THE BOOT FLASH WILL BE OVERWRITTEN",
                            "erase comes last and leaves it blank",
                            "Redfish On answered 503, logged, the host stayed off; "
                            "ForceOff answered 204, and the hold went on",
                            "16 MiB in", "4096 sectors written",
                            "nothing was written: all 17 parts of the flash hold unique's data",
                            "(0 sectors written, 257 unchanged)",
                            "The flash is blank",
                            "That is the BMC's side of the boot flash path",
                            "The boot images are to be written"] +
            (["pings lost (avg"] if pings() else []),
            nowords=["This was not the validation of the board", "held the data already"])
        st = sim.state()
        if st["host_on"] or st["state"] != "idle" or not st["blank"] or \
                st["written"] != 3 * 4096 + 257 or st["erased"] != 2 * 4096 + 257:
            raise Bad(f"the board was left as {st}", r.out)


def c_nucleo():
    """The stand-in, named as such, with another flash part, and a board
    as the firmware has it on QEMU: four sectors of 512 bytes and no ID"""
    with Sim(nucleo=True, size=MIB) as sim:
        run(sim, "--nucleo", "BMC").want(
            0, " ".join(f"{t}=PASS" for t in BOARD.split()),
            keys=[], words=["the boot flash path of the NUCLEO-F756ZG stand-in",
                            "a flash answers: ef 40 14, 1048576 bytes (1 MiB)",
                            "THE FLASH MODULE WILL BE OVERWRITTEN", "The flash is blank"],
            nowords=["That is the BMC's side", "The boot images are to be written",
                     "the SoC"])
    with Sim(nucleo=True, size=2048, sector=512, ident="none", idle=10) as sim:
        tests = list(dict.fromkeys((BOARD + " " + FIRMWARE).split()))
        r = run(sim, "--nucleo", "BMC", "board", "firmware").want(
            0, " ".join(f"{t}=PASS" for t in tests),
            keys=[], words=["a flash answers: no ID, 2048 bytes (2 KiB), in sectors of 512 "
                            "bytes", f"=== PASS: {len(tests)} passed",
                            "nothing was written: all 4 parts of the flash",
                            "4 pieces of 256 bytes for 0xaa",
                            "1@0x0 511@0x0 512@0x0 513@0x0 2@0x1ff 2@0xff 256@0x280 "
                            "1024@0x100 1@0x3ff 1@0x400 511@0x601"])
        if sim.state()["host_on"]:
            raise Bad("the host was left on", r.out)


def c_part():
    """A flash that is not the part of an Atlantis SLT, and one with no
    ID, without --nucleo: the look fails, and nothing is written. Where
    the first probe had not found that flash, the look says both"""
    for kw in (dict(nucleo=True), dict(size=2048, sector=512, ident="none")):
        with Sim(**kw) as sim:
            r = run(sim, "BMC").want(1, "look=FAIL probe=NONE", keys=["part"],
                                     words=["NOT RUN: " + BOARD, "the first look failed",
                                            "a flash answers:", "say --nucleo"])
            if sim.state()["written"]:
                raise Bad("the flash was written", r.out)
    with Sim("cold", nucleo=True) as sim:
        run(sim, "BMC").want(
            1, "look=FAIL probe=NONE", keys=["part"],
            words=["the first probe found no flash (the ID read: none), and one 2 s later "
                   "found ef 40 18, 16777216 bytes (16 MiB); and then: a flash answers: ef 40 "
                   "18", "NOT RUN: " + BOARD])


def look_fails(fault, key, words=(), **kw):
    with Sim(*([fault] if fault else []), **kw) as sim:
        r = run(sim, "BMC").want(1, "look=FAIL probe=NONE", keys=[key],
                                 words=["NOT RUN: " + BOARD, "the first look failed",
                                        "Nothing was written to the flash"] + list(words))
        if sim.state()["written"]:
            raise Bad("the flash was written", r.out)


def c_no_flash():
    """A flash that does not answer fails the look, twice over; with the
    BMC's own lines under the failure"""
    look_fails("no-flash", "no-flash",
               ["the BMC says: no flash (the ID read: none)", "QSPI_MUX_EN",
                "Its console: <err> flash_stm32_qspi: SFDP magic 00000000 invalid"])


def c_cold():
    """A flash that only the first probe after a boot does not find: the
    look says so and counts as failed, the run goes on, the next run finds
    the flash at once, and reboot meets it again. A hold before the look
    changes nothing: it does not reach the flash"""
    with Sim("cold") as sim:
        r = run(sim, "BMC", "probe").want(
            1, "look=FAIL probe=PASS", keys=["cold"],
            words=["the first probe found no flash (the ID read: none), and one 2 s later "
                   "found c2 20 18, 16777216 bytes (16 MiB). The run goes on, and this look "
                   "counts as failed", "a flash answers the second probe: c2 20 18",
                   "=== FAIL: look failed; 1 passed", "Nothing was written"],
            nowords=["NOT RUN", "the first job since the BMC booted"])
        if sim.state()["jobs"] != 5:
            raise Bad("the look did not probe twice, or the test did not probe", r.out)
        run(sim, "BMC", "probe").want(0, "probe=PASS", keys=[],
                                      nowords=["the first job since the BMC booted",
                                               "had not reached the flash"])
        run(sim, "BMC", "reboot").want(
            1, "reboot=FAIL", keys=["cold"],
            words=["after the reset, the first probe found no flash"])
    with Sim("cold") as sim:
        sim.type("nor hold 1")
        time.sleep(2)
        run(sim, "BMC", "probe").want(1, "look=FAIL probe=PASS", keys=["cold"],
                                      words=["=== FAIL: look failed; 1 passed"])
    # On a healthy board the look says what it knows of the job before
    with Sim() as sim:
        sim.type("nor hold 1")
        time.sleep(2)
        run(sim, "BMC", "probe").want(
            0, "probe=PASS", keys=[],
            words=["in sectors of 4096 bytes; the job before it had not reached the flash"],
            nowords=["the first job since the BMC booted"])


def c_unsupported():
    """A flash whose ID does not say its size fails the look"""
    look_fails(None, "unsupported",
               ["the BMC says: unsupported flash (the ID read: c2 20 17)",
                "Its console: <err> wallabmc_nor: boot-flash: 16777216 bytes in sectors of "
                "4096, where the writer has sectors of 4096",
                "Its console: <err> wallabmc_nor: boot-flash: the ID reads c2 20 17"],
               ident="c22017")


def c_read():
    """A flash driver that has given up fails the look"""
    look_fails("read", "driver", ["the BMC says: read failed", "quadspi_memory"])


def c_driver():
    """The flash driver reports an error in mid-write: for a read, after
    which every job fails and the explanation is printed once, for a write
    and for an erase"""
    with Sim("read=300000") as sim:
        r = run(sim, "BMC", "zero", "client", "probe").want(
            1, "zero=FAIL client=FAIL probe=FAIL", keys=["driver"],
            words=["the BMC says: read failed, at 0x49000",
                   "Its console: <err> wallabmc_nor: boot-flash: read at 0x49000 failed",
                   "nor-write: read failed",
                   "What it means (driver): as under zero, above"])
        if sim.state()["written"] != 73:
            raise Bad(f"the board was left as {sim.state()}", r.out)
    with Sim("write=300000") as sim:
        run(sim, "BMC", "zero", "sizes").want(
            1, "zero=FAIL sizes=PASS", keys=["driver"],
            words=["the BMC says: write failed, at 0x49000",
                   "=== FAIL: zero failed; 1 passed"])
    with Sim("erase=300000") as sim:
        run(sim, "BMC", "zero", "unique").want(
            1, "zero=PASS unique=FAIL", keys=["driver"],
            words=["the BMC says: erase failed, at 0x49000"])


def c_verify():
    """Sectors that do not keep what they are written, while the others
    do: the pass goes on behind each, and names them"""
    with Sim("verify=0x8000+3") as sim:
        r = run(sim, "BMC", "zero", "client").want(
            1, "zero=FAIL client=PASS", keys=["cells"],
            words=["3 sectors did not read back as written: 0x8000-0xafff; sent once more, 0 "
                   "of the first 3 took the data", "4093 sectors written",
                   "Its console: <err> wallabmc_nor: boot-flash: verify mismatch at 0x8000",
                   "=== FAIL: zero failed; 1 passed"])
        if sim.state()["written"] != 4093 + 257:
            raise Bad(f"the board was left as {sim.state()}", r.out)
    # The first eight, which is where a flash that keeps nothing is told
    # apart: the last sector takes its data
    with Sim("verify=0+8") as sim:
        run(sim, "BMC", "zero").want(1, "zero=FAIL", keys=["cells"],
                                     words=["8 sectors did not read back as written: "
                                            "0x0-0x7fff", "4088 sectors written"])
    with Sim("verify=0x9000") as sim:
        run(sim, "BMC", "zero").want(1, "zero=FAIL", keys=["cells"],
                                     words=["1 sector did not read back as written: "
                                            "0x9000-0x9fff"])


def c_give_up():
    """Three hundred sectors that do not keep their data: the pass gives
    up at the two hundredth"""
    with Sim("verify=0x10000+300", nucleo=True, size=2 * MIB) as sim:
        run(sim, "--nucleo", "BMC", "zero").want(
            1, "zero=FAIL", keys=["cells"],
            words=["200 sectors did not read back as written", "gave up at 0xd7000"])


def c_protected():
    """A flash that takes every command and changes nothing: every pass
    says so, and the flash is not said to hold test data"""
    with Sim("protected") as sim:
        r = run(sim, "BMC", "zero", "unique").want(
            1, "zero=FAIL unique=FAIL", keys=["protected"],
            words=["8 sectors did not read back as written: 0x0-0x7fff",
                   "the last sector of the flash did not take its data either, and no "
                   "sector was written in this run",
                   "What it means (protected): as under zero, above",
                   "The BMC wrote no sector of the flash in this run"],
            nowords=["The flash holds test data"])
        st = sim.state()
        if st["written"] or st["erased"] or not st["blank"]:
            raise Bad(f"the board was left as {st}", r.out)


def c_stuck0():
    """A cell that does not erase once it is programmed: erase names its
    sector, twice, and explains it once"""
    with Sim("stuck0=0x9000") as sim:
        r = run(sim, "BMC", "zero", "erase", "erase").want(
            1, "zero=PASS erase=FAIL", keys=["cells"],
            words=["1 sector did not read back as written: 0x9000-0x9fff",
                   "What it means (cells): as under erase, above",
                   "=== FAIL: erase erase failed; 1 passed", "The flash holds test data"])
        if sim.state()["blank"]:
            raise Bad("the flash was left blank", r.out)


def c_flaky():
    """Reads that go wrong now and then: sectors fail their read-back and
    take the data when it is sent again, a read of bytes that no write
    touched differs, and a pass that gives up at the two hundredth such
    sector is explained as one that ends"""
    with Sim("flaky=1000", nucleo=True, size=MIB) as sim:
        run(sim, "--nucleo", "BMC", "zero").want(
            1, "zero=FAIL", keys=["unstable"],
            words=["sectors did not read back as written", "; sent once more, 6 of the "
                   "first 6 took the data"])
    # The read that goes wrong is one of the bytes around an image
    with Sim("flaky=33", nucleo=True, size=MIB) as sim:
        run(sim, "--nucleo", "BMC", "sizes").want(
            1, "sizes=FAIL", keys=["unstable"],
            words=["1 byte at 0x0: the BMC says: unstable read, at 0x0",
                   "Its console: <err> wallabmc_nor: boot-flash: two reads of 0x1 differ"])
    # One sector in four: the result line has twelve of the ranges
    with Sim("flaky=40") as sim:
        run(sim, "BMC", "zero").want(
            1, "zero=FAIL", keys=["unstable"],
            words=["200 sectors did not read back as written", "more ranges, all in the log; "
                   "sent once more, 8 of the first 8 took the data; gave up at 0x"])


def c_changed():
    """Data that the flash does not hold any more: a byte that changes
    behind unique's back and behind the tool's, and reread on a flash that
    never held unique's data"""
    with Sim("forget=0x23456") as sim:
        run(sim, "BMC", "unique", "reread").want(
            1, "unique=PASS reread=FAIL", keys=["changed"],
            words=["sectors that differed and were written again: 1 in 0x10000-0xfffff"])
    with Sim("forget=0x450000") as sim:
        run(sim, "BMC", "client").want(
            1, "client=FAIL", keys=["changed"],
            words=["the second run of nor-write.py found 256 of the 257 sectors unchanged "
                   "and wrote 1"])
    with Sim() as sim:
        r = run(sim, "BMC", "reread").want(
            1, "reread=FAIL", keys=["changed"],
            words=["the flash does not hold unique's data: no sector of the first part did, "
                   "0x0-0xffff", "the rest was not compared"])
        if sim.state()["written"] != 16:
            raise Bad(f"the board was left as {sim.state()}", r.out)


def c_power_cycle():
    """unique, then the board loses its power: reread finds every sector
    as it was written, and erase leaves the flash blank"""
    tmp = tempfile.mkdtemp(prefix="nor-selftest-flash-")
    try:
        flash = os.path.join(tmp, "flash.img")
        with Sim(flash=flash) as sim:
            run(sim, "BMC", "unique").want(0, "unique=PASS", keys=[],
                                           words=["The flash holds test data, from unique"])
        with Sim(flash=flash) as sim:
            r = run(sim, "BMC", "reread", "erase").want(
                0, "reread=PASS erase=PASS", keys=[],
                words=["it is the first job since the BMC booted",
                       "nothing was written: all 17 parts", "The flash is blank"])
            if sim.state()["written"] != 4096:
                raise Bad(f"the board was left as {sim.state()}", r.out)
        with open(flash, "rb") as f:
            if f.read().strip(b"\xff"):
                raise Bad("the file of the flash is not blank", r.out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def c_lost():
    """A flash that stops answering in mid-write: its ID reads 00 from
    then on, and every job after it says so"""
    with Sim("lost=300000") as sim:
        run(sim, "BMC", "unique", "probe").want(
            1, "unique=FAIL probe=FAIL", keys=["no-flash"],
            words=["the BMC says: no flash, at 0x49000 (the ID read: 00 00 00)",
                   "probe 1 of 3: the BMC says: no flash (the ID read: 00 00 00)",
                   "Its console: <err> wallabmc_nor: boot-flash: the ID reads 00 00 00"],
            nowords=["behind the last sector: the job had written"])
    # All zeros read back from such a flash as if they were written: the
    # ID that the BMC reads after the last sector shows it. That job has
    # written sectors, and the test must not say that it wrote nothing
    with Sim("lost=300000") as sim:
        run(sim, "BMC", "zero").want(
            1, "zero=FAIL", keys=["no-flash"],
            words=["the BMC says: no flash, at 0x1000000 (the ID read: 00 00 00), behind the "
                   "last sector: the job had written 73 sectors and found 4023 unchanged",
                   "what it wrote before the flash stopped answering is in the flash"],
            nowords=["Nothing was written in that job"])


def c_host_on():
    """The host is on: not ready"""
    with Sim("host-on") as sim:
        r = run(sim, "BMC").want(3, keys=["host-on"], words=["=== NOT READY"])
        if sim.state()["jobs"]:
            raise Bad("a job was started with the host on", r.out)


def c_power_busy():
    """A power operation that never ends: not ready"""
    with Sim("power-busy") as sim:
        run(sim, "BMC").want(3, keys=["power-busy"],
                             words=["=== NOT READY: the BMC did not take a probe in five "
                                    "tries: host power operation in progress",
                                    "SD card writer"])


def c_busy():
    """Somebody else's job holds the flash: the look waits, then not ready"""
    with Sim("busy") as sim:
        r = run(sim, "BMC").want(3, keys=["busy"],
                                 words=["=== NOT READY: the flash was holding"])
        st = sim.state()
        if st["state"] != "holding" or st["aborts"]:
            raise Bad(f"somebody else's job was not left alone: {st}", r.out)


def c_no_service():
    """A firmware without the boot flash writer"""
    with Sim("no-service") as sim:
        run(sim, "BMC").want(3, keys=["no-service"], words=["=== NOT READY"])


def c_login():
    """A wrong password, and none where there is no terminal to ask on"""
    with Sim() as sim:
        with open(sim.pw, "w") as f:
            f.write("wrong\n")
        run(sim, "BMC").want(3, keys=["login"], words=["=== NOT READY", "HTTP 401"])
        run(sim, "BMC", password=False).want(3, keys=["login"],
                                             words=["no terminal to ask on"])


def c_nobody():
    """Nothing listens, a name that is no name, something that closes
    every connection, and something that is no BMC"""
    with Sim() as sim:
        url = sim.url
    with nobody() as (closes, tty):
        r = run(None, "--tty", tty, "--password-file", os.devnull, url)
        r.want(3, keys=["refused"], words=["=== NOT READY"])
        r = run(None, "--tty", tty, "--password-file", os.devnull, "no-such-bmc.invalid")
        r.want(3, keys=["name"], words=["=== NOT READY"])
        r = run(None, "--tty", tty, "--password-file", os.devnull, closes)
        r.want(3, keys=["unreachable"], words=["=== NOT READY: no connection to 127.0.0.1"])
    with nobody(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello") \
            as (stranger, tty):
        r = run(None, "--tty", tty, "--password-file", os.devnull, stranger)
        r.want(3, keys=["stranger"], words=["=== NOT READY: GET /nor at"])


def c_stalled():
    """A flash that stops answering in mid-write: the job is reported
    stalled and the run stops there"""
    with Sim("stall=300000") as sim:
        r = run(sim, "--stall-wait", "6", "BMC", "zero", "client").want(
            1, "zero=FAIL client=NONE", keys=["stalled"],
            words=["it did not go on in the 6 s the test then waited",
                   "NOT RUN: client (the BMC does not answer as it should)"])
        st = sim.state()
        if st["state"] != "writing" or st["aborts"]:
            raise Bad(f"the board was left as {st}", r.out)


def c_gives_up():
    """A flash that stops answering in mid-write and answers again: the
    BMC gives the upload up, the run waits for the job, explains what it
    ended as, and goes on"""
    with Sim("stall=300000", stall_time=8) as sim:
        run(sim, "--stall-wait", "40", "BMC", "zero", "probe").want(
            1, "zero=FAIL probe=PASS", keys=["slow"],
            words=["the BMC gave the upload up with HTTP 500, the flash took no data for 5 s",
                   "the BMC says: upload ended early, at 0x4a000, after the job had stood "
                   "still for about"])


def c_slow_flash():
    """A flash that takes longer over a sector than the BMC keeps an
    upload waiting: the upload is given up, and nothing is said to be
    broken"""
    with Sim("slow-flash") as sim:
        run(sim, "BMC", "loop:1", "probe:1").want(
            1, "loop:1=FAIL probe:1=PASS", keys=["slow"],
            words=["the BMC gave the upload up with HTTP 500, the flash took no data for 5 s",
                   "the BMC says: upload ended early, at 0x1000"])
    # The tool's upload is given up the same way, in the tool's words
    with Sim("slow-flash") as sim:
        run(sim, "BMC", "client").want(
            1, "client=FAIL", keys=["slow"],
            words=["the first run of nor-write.py ended with status 1", "nor-write: the flash "
                   "took no data for 5 s and the BMC gave the upload up"])


def c_left():
    """A job that an earlier run left standing still: the look waits for
    it to go on, and says not ready when it does not"""
    with Sim("left", stall_time=8) as sim:
        run(sim, "--stall-wait", "40", "BMC", "probe").want(
            0, "probe=PASS", keys=[], words=["the flash was busy for the first"])
    with Sim("left") as sim:
        r = run(sim, "--stall-wait", "6", "BMC", "probe").want(
            3, "probe=NONE", keys=["stalled"],
            words=["=== NOT READY: a job was left in the BMC",
                   "it did not go on in the 6 s the test then waited"])
        if sim.state()["jobs"]:
            raise Bad("a job was started", r.out)


def c_reset():
    """A BMC that resets in mid-write: seen from its status and from the
    banner on its console"""
    with Sim("reset=300000") as sim:
        run(sim, "BMC", "zero", "unique").want(
            1, "zero=FAIL unique=FAIL", keys=["reset"],
            words=["the BMC knows of no job where one was running: it has reset",
                   "the BMC reset during the test, says its console",
                   "What it means (reset): as under zero, above"])


def c_reset_probe():
    """A BMC that resets in the middle of the look's probe: its shell
    never answers, and its console shows the banner"""
    with Sim("reset-probe") as sim:
        run(sim, "BMC", "probe").want(
            1, "look=FAIL probe=NONE", keys=["reset"],
            words=["the BMC's shell said nothing in 45 s",
                   "the BMC reset during the look, says its console"])


def c_reset_init():
    """The simulated board itself, reset while the flash is busy with a
    sector: the job of before the reset leaves the board alone, and the
    next job is taken"""
    with Sim("slow-flash") as sim:
        # A write that gets as far as the flash, then bmc reboot on the console
        host, _, port = sim.url[len("http://"):].rpartition(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            s.sendall(b"POST /nor/write HTTP/1.1\r\nHost: sim\r\nAuthorization: Basic "
                      + base64.b64encode(b"admin:sim") + b"\r\nContent-Length: 8192\r\n\r\n"
                      + bytes(4096))
            time.sleep(1)
            st = sim.state()
            if st["state"] != "writing" or st["written"] != 1:
                raise Bad(f"no write whose flash is busy with a sector: {st}")
            sim.type("bmc reboot")
        # The reset, and the 7 s that the sector would have taken
        time.sleep(8)
        st = sim.state()
        if st["state"] != "idle":
            raise Bad(f"the job of before the reset changed the board: {st}")
        sim.type("nor hold 1")
        time.sleep(0.5)
        st = sim.state()
        if st["jobs"] != 2:
            raise Bad(f"the next job was not taken: {st}")


def c_gone():
    """A BMC that is gone for good in mid-write: the run stops, and does
    not say that the BMC wrote nothing"""
    with Sim("gone=300000") as sim:
        run(sim, "BMC", "zero", "client").want(
            1, "zero=FAIL client=NONE", keys=["gone"],
            words=["NOT RUN: client", "the BMC no longer answers",
                   "The flash may hold test data, from zero"],
            nowords=["The BMC wrote no sector"])


def c_interlock():
    """Host power on that is not refused while a job has the flash: the
    host is powered off again, and the run stops before it writes"""
    with Sim("interlock") as sim:
        r = run(sim, "BMC").want(
            1, "probe=PASS interlock=FAIL zero=NONE", keys=["interlock"],
            words=["THE HOST IS ON", "NOT RUN: zero unique reread client erase (the BMC did "
                   "not refuse a host power on during a job)", "Nothing was written to the "
                   "flash"])
        st = sim.state()
        if st["host_on"] or st["written"] or st["state"] != "idle":
            raise Bad(f"the board was left as {st}", r.out)


def c_question():
    """No terminal and no --yes, and a question answered with no: nothing
    is written; answered with yes, the run goes on"""
    with Sim() as sim:
        r = run(sim, "BMC", yes=False).want(3, "probe=NONE", keys=[],
                                            words=["no terminal to ask on: say --yes"])
        r = run(sim, "BMC", yes=False, terminal=True, typed="no\n").want(
            3, "probe=NONE", keys=[], words=["=== NOT READY: not answered with yes"])
        st = sim.state()
        if st["written"] or st["jobs"] != 2:
            raise Bad(f"the board did {st}", r.out)
        run(sim, "BMC", "probe", yes=False).want(0, "probe=PASS", keys=[],
                                                 words=["Nothing was written to the flash"])
        run(sim, "BMC", "zero", "erase", yes=False, terminal=True, typed="yes\n").want(
            0, "zero=PASS erase=PASS", keys=[],
            words=["Overwrite the boot flash of the board at 127.0.0.1? Type yes to go on:",
                   "The flash is blank"])


def c_interrupt():
    """Ctrl-C in the middle of a write: the BMC ends the write whose
    sender has gone, and the run does not say that the BMC wrote nothing.
    Ctrl-C in the look and at the question: nothing is written"""
    with Sim(rate=0.5) as sim:
        r = run(sim, "BMC", "zero", "client", interrupt="RUN  zero").want(
            130, "zero=STOP client=NONE",
            words=["=== INTERRUPTED during zero", "NOT RUN: client",
                   "gives the flash back", "test data, from zero"],
            nowords=["The BMC wrote no sector"])
        time.sleep(2)
        st = sim.state()
        if st["state"] != "idle" or not 0 < st["written"] < 4096:
            raise Bad(f"the board was left as {st}", r.out)
    # A look that waits for somebody else's job
    with Sim("busy") as sim:
        r = run(sim, "BMC", interrupt="RUN  look").want(
            130, "look=NONE probe=NONE", keys=[],
            words=["=== INTERRUPTED during the look", "Nothing was written to the flash"])
        if sim.state()["jobs"] or sim.state()["aborts"]:
            raise Bad(f"the board did {sim.state()}", r.out)
    with Sim() as sim:
        r = run(sim, "BMC", yes=False, terminal=True, interrupt="Type yes to go on: ").want(
            130, "probe=NONE", keys=[],
            words=["=== INTERRUPTED at the question", "Nothing was written to the flash"])
        st = sim.state()
        if st["written"] or st["jobs"] != 1:
            raise Bad(f"the board did {st}", r.out)


def c_aborted():
    """Somebody else types nor abort while a test's job runs"""
    with Sim(rate=0.5) as sim:
        def abort():
            end = time.monotonic() + 20
            while sim.state()["written"] < 8 and time.monotonic() < end:
                time.sleep(0.05)
            sim.type("nor abort")

        run(sim, "BMC", "zero", "probe", during=("RUN  zero", abort)).want(
            1, "zero=FAIL probe=PASS", keys=["aborted"],
            words=["the BMC says: aborted, at 0x"])


def c_upload():
    """The network loses the connection of an upload in mid-image"""
    with Sim("cut=300000") as sim:
        run(sim, "BMC", "zero", "probe").want(
            1, "zero=FAIL probe=PASS", keys=["upload"],
            words=["the BMC says: upload ended early, at 0x49000"])


def c_firmware():
    """A BMC that does not do as src/nor_http.c says: its web server gives
    a silent sender up much sooner"""
    with Sim(idle=3) as sim:
        run(sim, "BMC", "stall").want(
            1, "stall=FAIL", keys=["firmware"],
            words=["the BMC gave the silent sender up after", "expected 30"])


def c_log():
    """A job that fails with an error that the test does not know"""
    with Sim("odd=300000") as sim:
        run(sim, "BMC", "zero").want(1, "zero=FAIL", keys=["log"],
                                     words=["the BMC says: odd failure, at 0x49000"])


def c_load():
    """soak: writes of one sector beside other requests, on a healthy
    board and on one whose flash takes seconds over a sector"""
    with Sim() as sim:
        run(sim, "BMC", "soak:3").want(0, "soak:3=PASS", keys=[],
                                       words=["one-sector writes in 3 s",
                                              "requests on new connections meanwhile"])
    with Sim("slow-flash") as sim:
        run(sim, "BMC", "soak:3").want(
            1, "soak:3=FAIL", keys=["load"],
            words=["the write of one sector took 7", "expected 3 s at most"])


def c_client():
    """The tool meets a flash that does not keep its data, and the test
    is where no tool is beside it"""
    with Sim("verify=0x450000") as sim:
        run(sim, "BMC", "client").want(
            1, "client=FAIL", keys=["cells"],
            words=["the first run of nor-write.py ended with status 1",
                   "nor-write: verify mismatch, after"])
    tmp = tempfile.mkdtemp(prefix="nor-selftest-alone-")
    try:
        alone = os.path.join(tmp, "bringup", "test-nor.py")
        os.mkdir(os.path.dirname(alone))
        os.symlink(TEST, alone)
        # The module the test imports is beside it; nor-write.py is not
        os.symlink(os.path.join(ROOT, "scripts", "bmc_upload.py"), os.path.join(tmp, "bmc_upload.py"))
        with Sim() as sim:
            run(sim, "BMC", "client", test=alone).want(
                1, "client=FAIL", keys=["client"],
                words=["the first run of nor-write.py ended with status 2"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def c_tool():
    """scripts/nor-write.py by itself against the simulated board: an
    image whole, the same again, in pieces at an offset, and what it says
    of a flash that keeps no data, of a host that is on, of a wrong
    password, of an offset that no flash has, of a BMC that turns the
    write down with its flash idle, and of another client that gets in
    between two pieces"""
    # Random, but for one cell that the fault of this case does not program
    data = bytearray(os.urandom(300000))
    data[0x8000] &= 0xfe
    data = bytes(data)
    crc = "%08x" % zlib.crc32(data)
    with Sim(nucleo=True, size=MIB) as sim:
        for options, last in (
                ((), f"ok, crc32 {crc} (74 sectors written, 0 unchanged)"),
                ((), f"ok, crc32 {crc} (0 sectors written, 74 unchanged)"),
                (("--pieces", "10000", "--offset", "0x1234"),
                 f"ok, crc32 {crc} (74 sectors written, 0 unchanged)"),
                (("--pieces", "4096", "--offset", "4660"),
                 f"ok, crc32 {crc} (0 sectors written, 74 unchanged)"),
                (("--offset", "0xfff00"),
                 "nor-write: image beyond the flash")):
            got = tool(sim, data, *options)
            if got != (0 if last.startswith("ok") else 1, last):
                raise Bad(f"nor-write.py {' '.join(options)}: {got}, expected {last!r}")
        got = tool(sim, data, password=False)
        if got != (1, "nor-write: wrong password"):
            raise Bad(f"nor-write.py with a wrong password: {got}")
        # An offset that the BMC would take for the largest number it has:
        # the tool does not send it
        jobs = sim.state()["jobs"]
        got = tool(sim, data, "--offset", str(2 ** 64))
        if got[0] != 2 or not got[1].endswith(", below 2^64") or sim.state()["jobs"] != jobs:
            raise Bad(f"nor-write.py with an offset of 2^64: {got}")
    for fault, last in (("verify=0x8000", "nor-write: verify mismatch, after 32768 of 300000 "
                                          "bytes: the flash holds that much of the image"),
                        ("host-on", "nor-write: the host is not off"),
                        ("busy", "nor-write: another job has the flash: it is holding")):
        with Sim(fault, nucleo=True, size=MIB) as sim:
            got = tool(sim, data)
            if got != (1, last):
                raise Bad(f"nor-write.py against {fault}: {got}, expected {last!r}")
    # Turned down with the host off and the flash idle: the other writer's
    # job is one of the reasons that the tool names
    with Sim("power-busy", nucleo=True, size=MIB) as sim:
        got = tool(sim, data)
        if got[0] != 1 or not got[1].startswith(
                "nor-write: the BMC turned the write down with the host off and the flash "
                "idle: ") or "the BMC's SD card writer has a job (sd status in its shell " \
                "shows it)" not in got[1]:
            raise Bad(f"nor-write.py against power-busy: {got}")
    # A later piece that meets the web server's own 409, because another
    # client is inside a request: the tool says what became of its write.
    # The other client has to get in between two pieces: where it did not,
    # the tool ends well, and the case tries again
    for _ in range(3):
        with Sim(nucleo=True, size=MIB, rate=0.5) as sim:
            got = between(sim, data)
        if not got[1].startswith("ok, "):
            break
    if got[0] != 1 or not re.fullmatch(
            r"nor-write: the BMC did not take the piece at byte \d+: another client was "
            r"inside a request to /nor/write\. The write waits a minute for the piece and "
            r"then fails: write the image again", got[1]):
        raise Bad(f"nor-write.py with another client between two of its pieces: {got}")


def c_console():
    """The tests of the service: the BMC's console is read and typed on"""
    with Sim() as sim:
        run(sim, "--tty", "TTY", "BMC", "firmware").want(
            0, " ".join(f"{t}=PASS" for t in FIRMWARE.split()), keys=[],
            words=["is this BMC's", "Redfish On answered 503, logged",
                   "nor probe, nor status after a write, nor hold and nor abort on the shell",
                   "16 pieces of 64 KiB for 0x555: 204 for each; one out of its turn and one "
                   "for another offset: 409",
                   "This was not the validation of the board"])


def c_no_console():
    """A run without the BMC's console is no run: nothing is asked of the BMC"""
    with Sim() as sim:
        r = run(None, "--password-file", sim.pw, sim.url, "firmware").want(
            2, words=["the BMC's serial console is missing"])
        if sim.state()["jobs"]:
            raise Bad("a job was started", r.out)


def c_wrong_tty():
    """A console that is not this BMC's: not ready"""
    with Sim() as other, Sim() as sim:
        r = run(sim, "--tty", other.tty, "BMC").want(3, keys=["tty"], words=["=== NOT READY"])
        if sim.state()["written"] or sim.state()["jobs"]:
            raise Bad("the flash was written, or a job started", r.out)


def c_uploading():
    """Another client is inside a request to POST /nor/write: the look
    cannot see whose console it has, says why, and starts no job"""
    with Sim() as sim:
        host, _, port = sim.url[len("http://"):].rpartition(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            # A request that is turned down and does not end keeps the endpoint
            s.sendall(b"POST /nor/write HTTP/1.1\r\nHost: sim\r\nAuthorization: Basic "
                      + base64.b64encode(b"admin:sim") + b"\r\nContent-Length: 4096\r\n"
                      b"Content-Range: bytes 0-4095\r\n\r\n")
            if b" 416" not in s.recv(4096):
                raise Bad("the simulated board did not turn the other client's request down")
            r = run(sim, "BMC").want(
                3, "probe=NONE", keys=["busy"],
                words=["=== NOT READY: another client is uploading an image to this BMC"])
        if sim.state()["jobs"]:
            raise Bad("a job was started", r.out)


def c_console_lost():
    """The console is lost in the middle of a run: the test in progress
    ends, and the run stops before the next one"""
    with Sim() as sim, relayed(sim) as (name, lose):
        def later():
            time.sleep(1.5)     # the hold has started by then, and types nothing more
            lose()

        run(sim, "--tty", name, "BMC", "hold:4", "probe", during=("RUN  hold", later)).want(
            3, "hold:4=PASS probe=NONE", keys=[],
            words=["NOT RUN: probe (the console was lost",
                   "=== INCOMPLETE: 1 passed, 1 not run"])


def c_rx():
    """The Ethernet driver out of buffers during a write, on the console:
    counted in the result, and no failure of the flash path"""
    with Sim("rxerr") as sim:
        run(sim, "--tty", "TTY", "BMC", "zero").want(
            0, "zero=PASS", keys=[], words=["16 RX buffer errors on the console"])


def c_hoston():
    """hoston on a board whose host powers on, and on the stand-in"""
    with Sim() as sim:
        r = run(sim, "BMC", "hoston").want(0, "hoston=PASS",
                                           words=["hoston POWERS THE HOST ON"])
        if sim.state()["host_on"]:
            raise Bad("the host was left on", r.out)
    with Sim(nucleo=True) as sim:
        run(sim, "--nucleo", "BMC", "hoston").want(3, "hoston=SKIP")


def c_reboot():
    """reboot resets the BMC over Redfish in mid-write, and not where the
    BMC would power the host on afterwards"""
    with Sim() as sim:
        run(sim, "BMC", "reboot").want(
            0, "reboot=PASS", keys=[],
            words=["reboot RESETS THE BMC", "then the flash answers and takes a write"])
    with Sim("auto-on") as sim:
        r = run(sim, "BMC", "reboot").want(
            3, "reboot=SKIP", keys=[], words=["note auto power-on is enabled"])
        if sim.state()["host_on"]:
            raise Bad("the BMC was reset although it then powers the host on", r.out)


def c_redirect():
    """A firmware that serves HTTPS, asked over plain HTTP"""
    with Sim("https-only") as sim:
        run(sim, "BMC").want(3, keys=["redirect"],
                             words=["=== NOT READY", "without http:// in front"])


def c_hold():
    """hold turns the mux, needs no flash and writes nothing; where the
    BMC's firmware does not get the mux, the hold fails, and so does the
    look of a run that wants the flash"""
    with Sim() as sim:
        r = run(sim, "BMC", "hold:3").want(
            0, "hold:3=PASS", keys=[],
            words=["no flash is asked for", "Nothing was written to the flash",
                   "the mux was turned to the BMC for 3 s"])
        st = sim.state()
        if st["written"] or st["jobs"] != 1:
            raise Bad(f"the board was left as {st}", r.out)
    with Sim("no-flash") as sim:
        run(sim, "BMC", "hold:2").want(0, "hold:2=PASS", keys=[])
    # The production image has no hold: the run says which build to
    # flash, and the interlock, a hold too, is skipped there
    with Sim("production") as sim:
        run(sim, "BMC", "hold:2").want(1, "hold:2=FAIL", keys=["testbuild"])
        run(sim, "BMC", "interlock").want(3, "interlock=SKIP")
    # A mux that the BMC's firmware does not get: the hold fails with the
    # job's own error, and so does the look of a run that wants the flash
    with Sim("mux-held") as sim:
        r = run(sim, "BMC", "hold:2").want(
            1, "hold:2=FAIL", keys=["mux"],
            words=["the hold ended before its time; the BMC says: flash mux held",
                   "Its console: <err> wallabmc_nor: boot-flash: mux BootFlash could not be "
                   "held: -16", "`mux BootFlash` in the BMC's shell",
                   "Nothing was written to the flash"])
        st = sim.state()
        if st["written"] or st["state"] != "idle":
            raise Bad(f"the board was left as {st}", r.out)
    look_fails("mux-fault", "mux", ["the BMC says: flash mux not routed",
                                    "could not be held: -19"])
    # The stand-in runs the same firmware, and its explanation names no
    # SoC: a hold, because a look that fails leaves out what to do now
    with Sim("mux-fault", nucleo=True) as sim:
        run(sim, "--nucleo", "BMC", "hold:2").want(
            1, "hold:2=FAIL", keys=["mux"],
            words=["the BMC says: flash mux not routed", "could not be held: -19",
                   "Now: Nothing was written in that job",
                   "Reset the BMC before the host is powered on"],
            nowords=["SoC", "U21"])
    # Ctrl-C does not leave the mux turned for the rest of the hold
    with Sim() as sim:
        r = run(sim, "BMC", "hold:60", interrupt="RUN  hold").want(130, "hold:60=STOP")
        time.sleep(1)
        st = sim.state()
        if st["state"] != "idle" or st["jobs"] != 1:
            raise Bad(f"the board was left as {st}", r.out)


def c_stacks():
    """stacks on an image without the kernel shell is skipped, and the run
    is incomplete; on one with it, the stacks are reported"""
    with Sim() as sim:
        run(sim, "BMC", "stacks").want(
            3, "stacks=SKIP", keys=[],
            words=["no kernel shell in this image",
                   "=== INCOMPLETE: 0 passed, 1 skipped (stacks)",
                   "Nothing was written to the flash"])
    with Sim(kernel_shell=True) as sim:
        run(sim, "BMC", "stacks").want(0, "stacks=PASS", keys=[],
                                       words=["nor threads: nor 832 of 2048"])


def c_all():
    """Every test on a healthy board, with its console"""
    with Sim(kernel_shell=True) as sim:
        tests = ("probe interlock zero unique reread shell sizes loop http hoston short "
                 "toolarge abort_writing second pieces stacks soak:5 stall reboot client "
                 "erase")
        r = run(sim, "--tty", "TTY", "BMC", "all", "soak:5", timeout=600).want(
            0, " ".join(f"{t}=PASS" for t in tests.split()),
            keys=[], words=["reboot RESETS THE BMC", "hoston POWERS THE HOST ON",
                            "=== PASS: 21 passed", "upload ended early after 3",
                            "nor threads: nor 832 of 2048", "The flash is blank"])
        st = sim.state()
        if st["host_on"] or not st["blank"]:
            raise Bad(f"the board was left as {st}", r.out)


def c_usage():
    """Command lines that make no sense, and those that only print"""
    run(None).want(2)
    run(None, "probe").want(2, words=["the BMC's address is missing"])
    run(None, "127.0.0.1", "nonesuch").want(2, words=["unknown test"])
    run(None, "127.0.0.1").want(2, words=["the BMC's serial console is missing"])
    run(None, "127.0.0.1", "client:3").want(2, words=["client takes no argument"])
    run(None, "127.0.0.1", "soak:x").want(2, words=["soak takes a number"])
    run(None, "ftp://127.0.0.1").want(2, words=["a host name or an address"])
    run(None, "--explain", "nonesuch").want(2)
    r = run(None, "--list").want(0)
    listed = re.findall(r"^(\w+) ", r.out, re.M)
    for name in BOARD.split() + FIRMWARE.split() + ["hold", "hoston", "stacks", "soak",
                                                    "stall", "reboot", "board", "firmware",
                                                    "all"]:
        if name not in listed:
            raise Bad(f"--list does not name {name}", r.out)
    run(None, "--explain", "no-flash").want(0, keys=["no-flash"], words=["U21", "J57"])
    run(None, "--nucleo", "--explain", "no-flash").want(
        0, keys=["no-flash"], words=["docs/nor-nucleo.md"], nowords=["U21"])


def c_files():
    """A password file and a log directory that cannot be used: not ready,
    and no BMC is asked anything"""
    with nobody() as (url, tty):
        r = run(None, "--tty", tty, "--password-file", "/nonexistent/password", url)
        r.want(3, keys=[], words=["=== NOT READY: the password file /nonexistent/password: No "
                                  "such file or directory"])
        r = run(None, "--tty", tty, "--password-file", os.devnull, "--log-dir",
                os.path.join(os.devnull, "logs"), url)
        r.want(3, keys=[], words=["=== NOT READY: the log directory /dev/null/logs: Not a "
                                  "directory"])


def heading(path, name):
    """Has the document a section of that name"""
    with open(os.path.join(ROOT, path)) as f:
        lines = f.read().splitlines()
    for i, line in enumerate(lines):
        if path.endswith(".rst"):
            if line == name and i + 1 < len(lines) and re.fullmatch(r"([=\-~^*])\1+",
                                                                    lines[i + 1]):
                return True
        elif re.fullmatch(rf"#+ {re.escape(name)}", line):
            return True
    return False


def c_tables():
    """The test's own tables against the tree: the sections its
    explanations point at, the job errors it and the simulated board know,
    and a word of advice for every one of those"""
    r = run(None, "--explain").want(0)
    keys = r.explained()
    sees = re.findall(r'See: (\S+), "([^"]+)"', r.out)
    if len(sees) != len(keys) or len(keys) < 30:
        raise Bad(f"{len(keys)} explanations and {len(sees)} places they point at", r.out)
    for path, name in sees:
        if not os.path.exists(os.path.join(ROOT, path)):
            raise Bad(f"an explanation points at {path}, which is not in the tree")
        if not heading(path, name):
            raise Bad(f"an explanation points at \"{name}\" in {path}, which has no such "
                      "section")
    for match in re.findall(r"\{\w+\}", r.out):
        raise Bad(f"an explanation was printed with {match} left in it", r.out)
    r = run(None, "--nucleo", "--explain").want(0)
    for match in re.findall(r"\{\w+\}", r.out):
        raise Bad(f"an explanation for the stand-in was printed with {match} left in it",
                  r.out)
    with open(NOR_C) as f:
        nor_c = f.read()
    with open(TEST) as f:
        test = f.read()
    with open(SIM) as f:
        sim = f.read()
    known = re.search(r"^ERRORS = \{(.*?)^\}", test, re.M | re.S).group(1)
    for error, key in re.findall(r'"([^"]+)": "([\w-]+)"', known):
        if f'"{error}"' not in nor_c:
            raise Bad(f"the test knows the job error {error!r}, which src/nor.c cannot report")
        if key not in keys:
            raise Bad(f"{error!r} is explained by {key}, and there is no such explanation")
    for error in re.findall(r'"([^"]+)"', re.search(r"^ERRORS = \((.*?)\)", sim,
                                                    re.M | re.S).group(1)):
        if f'"{error}"' not in nor_c:
            raise Bad(f"the simulated board can report {error!r}, which src/nor.c cannot")
    # Every text of a statement that sets the job's error: one that chooses
    # between two has both. The jobs of hexdump have errors of their own,
    # and the test starts none of them: their functions are left out
    jobs = re.sub(r"^(?:static )?\w+ nor_(?:peek|poke)\w*\([^;{]*\)\n\{.*?^\}", "", nor_c,
                  flags=re.M | re.S)
    for error in [text for stmt in re.findall(r'\berror = ([^;]+);', jobs)
                  for text in re.findall(r'"([^"]+)"', stmt)]:
        if f'"{error}"' not in known:
            raise Bad(f"src/nor.c can report {error!r}, which the test does not know")
        if f'"{error}"' not in sim:
            raise Bad(f"src/nor.c can report {error!r}, which the simulated board cannot")
    # What the shell says of a job that it does not start
    said = re.search(r"nor_start_error\(int err\)\n\{(.*?)\n\}\n", nor_c, re.S).group(1)
    turned_down = re.search(r"^TURNED_DOWN = \{(.*?)^\}", test, re.M | re.S).group(1)
    whys = re.findall(r'return "([^"]+)";', said)
    if len(whys) != 4:
        raise Bad(f"nor_start_error() of src/nor.c has {len(whys)} texts, expected 4")
    for why in whys:
        if f'"{why}"' not in turned_down:
            raise Bad(f"the shell of src/nor.c can say {why!r}, which the test does not know")
        if f'"{why}"' not in sim and why != "boot flash writer not initialised":
            raise Bad(f"the shell of src/nor.c can say {why!r}, which the simulated board "
                      "cannot")
    # And the words that the test takes for the shell's are in src/nor.c,
    # but for its own, of a command that the image does not have
    for why in re.findall(r'"([^"]+)": "[\w-]+"', turned_down):
        if why not in nor_c and not why.endswith(" is not in this image"):
            raise Bad(f"the test knows the shell's words {why!r}, which src/nor.c does not have")


CASES = [
    ("healthy", c_healthy, False), ("nucleo", c_nucleo, False), ("part", c_part, False),
    ("no-flash", c_no_flash, False), ("cold", c_cold, False),
    ("unsupported", c_unsupported, False), ("read", c_read, False),
    ("driver", c_driver, False), ("verify", c_verify, False),
    ("protected", c_protected, False), ("stuck0", c_stuck0, False), ("flaky", c_flaky, False),
    ("changed", c_changed, False), ("power-cycle", c_power_cycle, False),
    ("lost", c_lost, False),
    ("host-on", c_host_on, False), ("power-busy", c_power_busy, False),
    ("no-service", c_no_service, False), ("login", c_login, False),
    ("nobody", c_nobody, False), ("stalled", c_stalled, False),
    ("gives-up", c_gives_up, False), ("slow-flash", c_slow_flash, False),
    ("left", c_left, False), ("reset", c_reset, False), ("reset-init", c_reset_init, False),
    ("gone", c_gone, False), ("interlock", c_interlock, False),
    ("question", c_question, False), ("interrupt", c_interrupt, False),
    ("aborted", c_aborted, False), ("upload", c_upload, False),
    ("firmware", c_firmware, False), ("log", c_log, False), ("load", c_load, False),
    ("client", c_client, False), ("tool", c_tool, False),
    ("console", c_console, False), ("no-console", c_no_console, False),
    ("wrong-tty", c_wrong_tty, False), ("uploading", c_uploading, False),
    ("console-lost", c_console_lost, False),
    ("rx", c_rx, False), ("hoston", c_hoston, False),
    ("reboot", c_reboot, False), ("redirect", c_redirect, False),
    ("hold", c_hold, False), ("stacks", c_stacks, False), ("usage", c_usage, False),
    ("files", c_files, False), ("tables", c_tables, False),
    ("busy", c_busy, True), ("reset-probe", c_reset_probe, True),
    ("give-up", c_give_up, True), ("all", c_all, True),
]


# The explanations that no simulated board leads to: its web server speaks
# no TLS, and its shell always has nor hold
NO_CASE = ("certificate", "testbuild")


def uncovered():
    """What the cases of a whole run have left out between them: a test
    of test-nor.py that none ran to a verdict of its own, a fault of
    nor_sim.py that none used, an explanation that none reached"""
    def names(script, option, pattern):
        out = subprocess.run([sys.executable, script, option], text=True,
                             capture_output=True, timeout=60).stdout
        return re.findall(pattern, out, re.M)
    listed = subprocess.run([sys.executable, TEST, "--list"], text=True,
                            capture_output=True, timeout=60).stdout
    tests = re.findall(r"^(\w+) ", listed.split("\n\n")[0], re.M)
    with open(SIM) as f:
        faults = re.findall(r"^    ([a-z][\w-]*)", f.read().split("A FAULT is a name")[1]
                            .split("GET /sim")[0], re.M)
    return ([f"no case ran the test {name} to a PASS or a FAIL"
             for name in tests if name not in RAN] +
            [f"no case used the fault {name}"
             for name in dict.fromkeys(faults) if name not in USED] +
            [f"no case reached the explanation {name}"
             for name in names(TEST, "--explain", r"What it means \(([\w-]+)\)")
             if name not in REACHED and name not in NO_CASE])


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cases", nargs="*", metavar="CASE", help="cases to run in place of all")
    ap.add_argument("--slow", action="store_true", help="add the cases that take minutes")
    ap.add_argument("--jobs", type=int, default=4, metavar="N",
                    help="cases to run at a time (4)")
    ap.add_argument("--list", action="store_true", help="name the cases, and exit")
    ap.add_argument("--show", action="store_true",
                    help="print what the test said in a case that fails")
    a = ap.parse_args()
    if a.list:
        for name, fn, slow in CASES:
            print(f"{name:<14}{'(slow) ' if slow else ''}{' '.join(fn.__doc__.split())}")
        return 0
    table = {name: fn for name, fn, slow in CASES}
    for name in a.cases:
        if name not in table:
            ap.error(f"{name}: no such case, --list names them")
    todo = a.cases or [name for name, fn, slow in CASES if a.slow or not slow]

    def one(name):
        began = time.monotonic()
        try:
            table[name]()
            return name, "ok", "", "", time.monotonic() - began
        except Left as e:
            return name, "left", str(e), "", time.monotonic() - began
        except Bad as e:
            return name, "BAD", str(e), e.out, time.monotonic() - began
        except Exception as e:      # a case that falls over is a case that failed
            return name, "BAD", f"{type(e).__name__}: {e}", "", time.monotonic() - began

    bad = left = lacks = 0
    began = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
        for name, verdict, why, out, took in pool.map(one, todo):
            print(f"{verdict:<5}{name:<14}{took:6.1f} s  {why}", flush=True)
            bad += verdict == "BAD"
            left += verdict == "left"
            if out and a.show:
                print("\n".join("    | " + line for line in out.splitlines()))
    if a.slow and not a.cases and not left:
        # Every case has run: between them they must have left nothing out
        for lack in uncovered():
            print(f"BAD  {lack}", flush=True)
            lacks += 1
    print(f"=== {len(todo) - bad - left} of {len(todo)} cases passed"
          + (f", {left} left out" if left else "") + (f", {bad} FAILED" if bad else "")
          + (f", {lacks} left uncovered" if lacks else "")
          + f", in {time.monotonic() - began:.0f} s")
    return 1 if bad or lacks else 0


if __name__ == "__main__":
    sys.exit(main())
