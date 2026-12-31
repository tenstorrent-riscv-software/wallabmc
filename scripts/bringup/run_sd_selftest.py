#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_sd_selftest.py [--slow] [--jobs N] [CASE ...]

Self-test of scripts/bringup/test-sd.py: checks the test itself, without
a board. It does not test the firmware: docs/sd-card.md, "Testing the
card writer", lists what does. Each case starts a simulated
board (scripts/bringup/sd_sim.py), healthy or with a fault, runs the test
against it as a person would and checks what it did: the exit status, the
verdict of every test, which explanation it gave under a failure, the
tests it did not run, and what the simulated board did and its card holds
afterwards.
A few cases need no simulated board: nothing answers the test there, or
they check the test's own tables against the tree: that every document an
explanation points at has the section it names, and that every job error
the test and the simulated board know is one src/sd.c can report. One
checks the simulated board itself: that the job of a BMC that has reset
leaves the board alone.

    run_sd_selftest.py              under two minutes
    run_sd_selftest.py --slow       about four: plus the cases that wait
                                    out time limits, and every test on a
                                    healthy board
    run_sd_selftest.py --list
    run_sd_selftest.py rails swapped

The test runs as it does for a board, with its own waits. A pass says that
it reports what the simulated board does: it says nothing about a real
board, and the simulated one is written from the same reading of src/sd.c
as the test. Needs Python 3.8 or later, and pyserial, as the test does for
the console: without it only the cases that need no simulated board run.
"""
import argparse
import base64
import concurrent.futures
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
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TEST = os.path.join(HERE, "test-sd.py")
SIM = os.path.join(HERE, "sd_sim.py")
SD_C = os.path.join(ROOT, "src", "sd.c")
BOARD = "probe detect patterns client interlock big"
FIRMWARE = ("probe shell sizes loop http interlock short toolarge abort_writing "
            "abort_verifying second pieces client")
MIB = 1024 * 1024


class Bad(Exception):
    """A case did not go as it must: what was wrong, and what the test
    had printed"""

    def __init__(self, text, out=""):
        super().__init__(text)
        self.out = out


class Left(Exception):
    """A case that this computer cannot run: why"""


class Sim:
    """A simulated board in a process of its own"""

    def __init__(self, *faults, nucleo=False, card=False, size=None,
                 data_timeout=None, idle=None):
        serial()
        self.dir = tempfile.mkdtemp(prefix="sd-selftest-")
        self.card = os.path.join(self.dir, "card.img") if card else None
        argv = [sys.executable, SIM, "--http", "0", "--stalled-after", "3"]
        argv += ["--data-timeout", str(data_timeout)] if data_timeout else []
        argv += ["--idle", str(idle)] if idle else []
        argv += ["--nucleo"] if nucleo else []
        argv += ["--card", self.card] if card else []
        argv += ["--card-size", str(size)] if size else []
        self.p = subprocess.Popen(argv + list(faults), stdout=subprocess.PIPE, text=True)
        # Its console, then its address
        self.tty = self.p.stdout.readline().split()[1]
        line = self.p.stdout.readline()
        self.url = re.search(r"http://[\d.:]+", line).group(0)
        self.pw = os.path.join(self.dir, "password")
        with open(self.pw, "w") as f:
            f.write("sim\n")

    def state(self):
        with urllib.request.urlopen(self.url + "/sim/state", timeout=10) as r:
            return json.load(r)

    def slot(self, present):
        req = urllib.request.Request(self.url + "/sim/card",
                                     data=json.dumps({"present": present}).encode())
        urllib.request.urlopen(req, timeout=10).close()

    def close(self):
        self.p.kill()
        self.p.wait()
        shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Result:
    def __init__(self, status, out):
        self.status = status
        self.out = out
        # Wrapped lines put back together, for looking for words
        self.flat = re.sub(r"\s+", " ", out)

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
        typed=None, hands=None):
    """Run test-sd.py: BMC and TTY in args stand for the simulated board's
    address and console, and where BMC is named without a console the run
    gets the board's. interrupt: text of its output after which the run
    gets a Ctrl-C. terminal: its output and input are a terminal, where
    typed is typed at the question and hands(text) is called for each
    thing somebody at the board is asked to do."""
    logs = tempfile.mkdtemp(prefix="sd-selftest-log-")
    argv = [sys.executable, TEST, "--log-dir", logs] + (["--yes"] if yes else [])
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
    seen = 0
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
            while hands and b"Then press Enter: " in raw[seen:]:
                at = raw.index(b"Then press Enter: ", seen)
                hands(raw[seen:at].decode(errors="replace"))
                seen = at + 1
                os.write(master, b"\n")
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
    return Result(p.returncode, out)


def serial():
    try:
        import serial   # noqa: F401
    except ImportError:
        raise Left("no pyserial") from None


def follow(sim):
    """Somebody at the board, for detect"""
    def hands(text):
        if "Take the card out" in text:
            sim.slot(False)
        elif "Put the card back" in text:
            sim.slot(True)
    return hands


# ------------------------------------------------------------------- cases

def c_healthy():
    """The validation, nobody at the board: everything but detect passes,
    and the card then holds the image of big"""
    with Sim(card=True) as sim:
        r = run(sim, "BMC").want(
            3, "probe=PASS detect=SKIP patterns=PASS client=PASS interlock=PASS big=PASS",
            keys=[], words=["=== INCOMPLETE: 5 passed, 1 skipped (detect)",
                            "The card holds the test image of big",
                            "This was not the validation of the board",
                            "ForceOff answered 503, refused"],
            nowords=["That is the BMC's side"])
        st = sim.state()
        if st["rails"] or st["host_on"] or st["power_ups"] != st["jobs"]:
            raise Bad(f"the board was left as {st}", r.out)
        run(None, "--check-card", sim.card).want(0, words=["PASS card", "seed 64"])


def c_detect():
    """The validation with somebody at the board: all six pass"""
    with Sim() as sim:
        run(sim, "BMC", yes=False, terminal=True, typed="yes\n", hands=follow(sim)).want(
            0, "probe=PASS detect=PASS patterns=PASS client=PASS interlock=PASS big=PASS",
            keys=[], words=["=== PASS: 6 passed", "That is the BMC's side of the SD card path",
                            "card detect says absent and the job stops there"])


def c_nucleo():
    """The stand-in, named as such"""
    with Sim(nucleo=True) as sim:
        run(sim, "--nucleo", "BMC").want(
            3, "probe=PASS detect=SKIP patterns=PASS client=PASS interlock=PASS big=PASS",
            keys=[], words=["this image has no card detect", "this slot has power of its own",
                            "the SD card path of the NUCLEO-F756ZG stand-in"],
            nowords=["Each job brings up", "the SoC boots"])
        r = run(sim, "--nucleo", "BMC", "detect", yes=False, terminal=True, typed="yes\n",
                hands=follow(sim))
        r.want(0, "detect=PASS", keys=[], words=["This image has no card detect"])
        if sim.state()["power_ups"]:
            raise Bad("the stand-in has no rail to bring up", r.out)


def c_standin():
    """The stand-in, taken for a board, and a board whose image has no
    card-detect line: not ready, nothing written"""
    for faults, nucleo in ((), True), (("no-detect",), False):
        with Sim(*faults, nucleo=nucleo) as sim:
            r = run(sim, "BMC").want(3, "probe=NONE", keys=["standin"],
                                     words=["=== NOT READY", "say --nucleo"])
            if sim.state()["written"]:
                raise Bad("the card was written", r.out)


def look_fails(fault, key, words=(), **kw):
    with Sim(fault, **kw) as sim:
        r = run(sim, "BMC").want(1, "look=FAIL probe=NONE", keys=[key],
                                 words=["NOT RUN: " + BOARD, "the first look failed",
                                        "Nothing was written to the card"] + list(words))
        if sim.state()["written"]:
            raise Bad("the card was written", r.out)


def c_no_card():
    """An empty slot fails the look"""
    look_fails("no-card", "no-card", ["the BMC says: no card", "GPIO_ACTIVE_HIGH"])


def c_inverted():
    """Card detect that reads the wrong way round: the look says no card
    with a card in, and detect says which way it is"""
    look_fails("cd-inverted", "no-card")
    with Sim("cd-inverted") as sim:
        sim.slot(False)     # so that the look finds a "card"
        r = run(sim, "BMC", "probe", yes=False, terminal=True, typed="yes\n")
        r.want(1, "look=FAIL", keys=["no-answer"])


def c_no_answer():
    """A card that does not answer fails the look"""
    look_fails("no-answer", "no-answer", ["the BMC says: card init failed"])


def c_rails():
    """A rail that does not come up fails the look; with the console, the
    BMC's own lines are under the failure"""
    look_fails("rails", "rails", ["the BMC says: slot power failed", "PG_PH1"])
    with Sim("rails") as sim:
        run(sim, "--tty", "TTY", "BMC").want(
            1, "look=FAIL", keys=["rails"],
            words=["Its console: <err> wallabmc_power: POWER_5V_EN: PWR_GOOD_5V not good"])


def c_rails_standin():
    """A stand-in whose image still has the slot's rail: not ready"""
    with Sim("rails") as sim:
        run(sim, "--nucleo", "BMC").want(3, keys=["rails"],
                                         words=["=== NOT READY", "nucleo_f756zg_sd.overlay"])


def c_read():
    """A card that initialises and cannot be read fails the look"""
    look_fails("read", "read", ["the BMC says: read failed", "D1 (PC9), D2 (PC10) and D3 (PC11)"])


def c_read_back():
    """A read that fails in the read-back: every writing test fails, the
    run goes on, and the explanation is printed once"""
    with Sim("read=300000") as sim:
        r = run(sim, "BMC", "patterns", "client", "big:2").want(
            1, "patterns=FAIL client=FAIL big=FAIL", keys=["read"],
            words=["none of the 6 patterns was written and read back",
                   "What it means (read): as under patterns, above",
                   "has left it with zeros in sector 0"])
        if int(sim.state()["sector0"], 16):
            raise Bad("sector 0 was not wiped after a read-back that failed", r.out)


def c_write():
    """A card that stops taking writes"""
    with Sim("write=300000") as sim:
        run(sim, "BMC", "patterns", "sizes").want(
            1, "patterns=FAIL sizes=PASS", keys=["write"],
            words=["write failed", "=== FAIL: patterns failed; 1 passed"])


def c_verify():
    """A card that does not keep what it is written"""
    with Sim("verify=70000") as sim:
        run(sim, "BMC", "patterns").want(1, "patterns=FAIL", keys=["verify"],
                                         words=["verify mismatch"])


def c_pattern():
    """One data pattern fails and the others pass"""
    with Sim("pattern") as sim:
        run(sim, "BMC", "patterns", "big:2").want(
            1, "patterns=FAIL big:2=PASS", keys=["pattern"],
            words=["1 of 6 patterns failed (0f: write failed) and 5 were written"])


def c_host_on():
    """The host is on: not ready"""
    with Sim("host-on") as sim:
        r = run(sim, "BMC").want(3, keys=["host-on"], words=["=== NOT READY"])
        if sim.state()["jobs"]:
            raise Bad("a job was started with the host on", r.out)


def c_power_busy():
    """A power operation that never ends: not ready"""
    with Sim("power-busy") as sim:
        run(sim, "BMC").want(3, keys=["power-busy"], words=["=== NOT READY"])


def c_busy():
    """Somebody else's job holds the slot: the look waits, then not ready"""
    with Sim("busy") as sim:
        run(sim, "BMC").want(3, keys=["busy"], words=["=== NOT READY: the slot was holding"])


def c_no_service():
    """A firmware without the card writer"""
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
    """Nothing listens, and a name that is no name"""
    with Sim() as sim:
        url = sim.url
    # A console that nobody is behind
    master, slave = pty.openpty()
    try:
        tty = os.ttyname(slave)
        r = run(None, "--tty", tty, "--password-file", os.devnull, url)
        r.want(3, keys=["refused"], words=["=== NOT READY"])
        r = run(None, "--tty", tty, "--password-file", os.devnull, "no-such-bmc.invalid")
        r.want(3, keys=["name"], words=["=== NOT READY"])
    finally:
        os.close(master)
        os.close(slave)


def c_stalled():
    """A card that stops answering in mid-write: the job is reported
    stalled and the run stops there"""
    with Sim("stall=300000") as sim:
        run(sim, "--stall-wait", "6", "BMC", "patterns", "client").want(
            1, "patterns=FAIL client=NONE", keys=["stalled"],
            words=["it did not end in the 6 s the test then waited",
                   "NOT RUN: client (the BMC does not answer as it should)"])


def c_gives_up():
    """A card that takes no more data in mid-write: the BMC gives the
    upload up, the run waits for the job and explains what it ended as,
    also under a test that does not watch the job itself, and goes on"""
    with Sim("timeout=300000", data_timeout=12) as sim:
        run(sim, "BMC", "abort_verifying", "probe").want(
            1, "abort_verifying=FAIL probe=PASS", keys=["write"],
            words=["the BMC gave the upload up with HTTP 500, the card took no data for 5 s",
                   "the BMC says: write failed, after the job had stood still for about"])
    with Sim("timeout=100000", data_timeout=45) as sim:
        run(sim, "--stall-wait", "60", "BMC", "abort_writing", "probe").want(
            1, "abort_writing=FAIL probe=PASS", keys=["write"],
            words=["the upload ended before 256 KiB were written; the BMC gave the "
                   "upload up with HTTP 500, the card took no data for 5 s",
                   "the BMC says: write failed, after the job had stood still for about"])


def c_slow_card():
    """A card that is slower to initialise than the BMC keeps an upload
    waiting: the upload is given up, and nothing is said to be broken"""
    with Sim("slow-card") as sim:
        run(sim, "BMC", "loop:1", "probe:1").want(
            1, "loop:1=FAIL probe:1=PASS", keys=["slow"],
            words=["the BMC gave the upload up with HTTP 500, the card took no data for 5 s",
                   "the BMC says: upload ended early", "1 probes, 7."])


def c_left():
    """A job that an earlier run left standing still: the look waits for
    it to end by itself, and says not ready when it does not"""
    with Sim("left", data_timeout=8) as sim:
        run(sim, "--stall-wait", "40", "BMC", "probe").want(
            0, "probe=PASS", keys=[], words=["the slot was busy for the first"])
    with Sim("left", data_timeout=60) as sim:
        r = run(sim, "--stall-wait", "6", "BMC", "probe").want(
            3, "probe=NONE", keys=["stalled"],
            words=["=== NOT READY: a job was left in the BMC",
                   "it did not end in the 6 s the test then waited"])
        if sim.state()["jobs"]:
            raise Bad("a job was started", r.out)


def c_slow_init():
    """A card whose initialisation stands still for a while and then
    fails: the test waits for the job to end, and the run goes on"""
    with Sim("no-data", data_timeout=8) as sim:
        r = run(sim, "--stall-wait", "40", "BMC").want(
            1, "look=FAIL", keys=["no-answer"],
            words=["the BMC says: card init failed, after the job had stood still for about"])
        if sim.state()["written"]:
            raise Bad("the card was written", r.out)


def c_no_data():
    """A data line that carries nothing: the initialisation stands still
    for minutes, until the SD controller gives up"""
    with Sim("no-data", data_timeout=125) as sim:
        run(sim, "BMC", "probe", timeout=400).want(
            1, "look=FAIL", keys=["no-data"],
            words=["card init failed, after the job had stood still for about 1"])


def c_reset():
    """A BMC that resets in mid-write: seen from its status, and with the
    console from its banner"""
    with Sim("reset=300000") as sim:
        run(sim, "BMC", "big:2", "patterns").want(
            1, "big:2=FAIL patterns=FAIL", keys=["reset"],
            words=["the BMC knows of no job where one was running: it has reset"])
    with Sim("reset-probe") as sim:
        run(sim, "BMC", "probe").want(
            1, "look=FAIL probe=NONE", keys=["reset"],
            words=["the BMC knows of no job where one was running: it has reset"])
    with Sim("hot-reset", nucleo=True) as sim:
        run(sim, "--nucleo", "BMC", "detect", yes=False, terminal=True, typed="yes\n",
            hands=follow(sim)).want(
            1, "detect=FAIL", keys=["reset"],
            words=["the BMC reset when the card was put back"])
    with Sim("reset=300000") as sim:
        run(sim, "--tty", "TTY", "BMC", "big:2").want(
            1, "big:2=FAIL", keys=["reset"],
            words=["the BMC reset during the test, says its console"])


def c_reset_init():
    """The simulated board itself, reset while the card of a write
    initialises: the job of before the reset leaves the board alone, and
    the next job is taken"""
    with Sim("slow-card") as sim, open(sim.tty, "wb", buffering=0) as console:
        # A write that gets as far as the card, then bmc reboot on the console
        host, _, port = sim.url[len("http://"):].rpartition(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            s.sendall(b"POST /sd/write HTTP/1.1\r\nHost: sim\r\nAuthorization: Basic "
                      + base64.b64encode(b"admin:sim") + b"\r\nContent-Length: 65536\r\n\r\n")
            time.sleep(1)
            if sim.state()["state"] != "starting":
                raise Bad(f"no write whose card initialises: {sim.state()}")
            console.write(b"bmc reboot\r")
        # The reset, and the 7 s that the card would have taken
        time.sleep(8)
        st = sim.state()
        if st["state"] != "idle":
            raise Bad(f"the job of before the reset changed the board: {st}")
        console.write(b"sd hold 1\r")
        time.sleep(0.5)
        st = sim.state()
        if st["jobs"] != 2:
            raise Bad(f"the next job was not taken: {st}")


def c_gone():
    """A BMC that is gone for good in mid-write: the run stops"""
    with Sim("gone=300000") as sim:
        run(sim, "BMC", "patterns", "client").want(
            1, "patterns=FAIL client=NONE", keys=["gone"],
            words=["NOT RUN: client", "the BMC no longer answers"])


def c_interlock():
    """Host power on that is not refused while a job has the slot"""
    with Sim("interlock") as sim:
        r = run(sim, "BMC", "interlock").want(1, "interlock=FAIL", keys=["interlock"],
                                              words=["THE HOST IS ON"])
        if sim.state()["host_on"]:
            raise Bad("the host was left on", r.out)
    with Sim("off-works") as sim:
        run(sim, "BMC", "interlock").want(
            1, "interlock=FAIL", keys=["interlock"],
            words=["Redfish ForceOff while a job held the slot: HTTP 204, expected 503"])
    # The production image has no hold: the interlock is the test build's
    with Sim("production") as sim:
        run(sim, "BMC", "interlock").want(3, "interlock=SKIP")


def c_swapped():
    """Data lines swapped on the way to the card: the BMC's own check
    passes, and the card read elsewhere shows it"""
    with Sim("lines=0213", card=True) as sim:
        run(sim, "BMC", "big:2").want(0, "big:2=PASS")
        run(None, "--check-card", sim.card).want(
            1, keys=["swapped"],
            words=["FAIL card", "the BMC's D1 reaches the card's D2, the BMC's D2 reaches "
                   "the card's D1"])
    with Sim("lines=0231", card=True) as sim:
        run(sim, "BMC", "big:2").want(0, "big:2=PASS")
        run(None, "--check-card", sim.card).want(
            1, keys=["swapped"],
            words=["the BMC's D1 reaches the card's D2, the BMC's D2 reaches the card's D3, "
                   "the BMC's D3 reaches the card's D1"])


def c_card():
    """--check-card on what is not the test's image, on one with a bit
    wrong, on one cut short and on no file at all"""
    with Sim(card=True) as sim:
        run(sim, "BMC", "probe")
        run(None, "--check-card", sim.card).want(1, keys=["no-image"])
        run(sim, "BMC", "big:2").want(0, "big:2=PASS",
                                      words=["This was not the validation of the board"])
        with open(sim.card, "r+b") as f:
            f.seek(MIB + 5)
            byte = f.read(1)[0]
            f.seek(MIB + 5)
            f.write(bytes([byte ^ 0x40]))
        run(None, "--check-card", sim.card).want(
            1, keys=["card-differs"],
            words=[f"1 of its bytes differ, the first at offset {MIB + 5}", ": only D2"])
        os.truncate(sim.card, MIB)
        run(None, "--check-card", sim.card).want(1, keys=["card-differs"],
                                                 words=["ends after 1048576 bytes"])
        run(None, "--check-card", sim.card + ".none").want(2)


def c_card_small():
    """A card too small for the tests named"""
    with Sim(size=32 * MIB) as sim:
        r = run(sim, "BMC").want(3, keys=["card-small"], words=["=== NOT READY"])
        if sim.state()["written"]:
            raise Bad("the card was written", r.out)
        run(sim, "BMC", "big:16").want(0, "big:16=PASS")


def c_stuck_detect():
    """Card detect that says present with the slot empty"""
    with Sim("cd-stuck") as sim:
        run(sim, "BMC", "detect", yes=False, terminal=True, typed="yes\n",
            hands=follow(sim)).want(1, "detect=FAIL", keys=["detect"],
                                    words=["card detect still said present"])


def c_question():
    """No terminal and no --yes, and a question answered with no: nothing
    is written"""
    with Sim() as sim:
        r = run(sim, "BMC", yes=False).want(3, "probe=NONE", keys=[],
                                            words=["no terminal to ask on: say --yes"])
        r = run(sim, "BMC", yes=False, terminal=True, typed="no\n").want(
            3, "probe=NONE", keys=[], words=["=== NOT READY: not answered with yes"])
        st = sim.state()
        if st["written"] or st["jobs"] != 2:
            raise Bad(f"the board did {st}", r.out)
        run(sim, "BMC", "probe", yes=False).want(0, "probe=PASS", keys=[],
                                                 words=["Nothing was written to the card"])


def c_interrupt():
    """Ctrl-C in the middle of a write"""
    with Sim() as sim:
        run(sim, "BMC", "big:32", "client", interrupt="RUN  big").want(
            130, "big:32=STOP client=NONE",
            words=["=== INTERRUPTED during big:32", "NOT RUN: client"])


def c_console():
    """The tests of the service: the BMC's console is read and typed on"""
    with Sim() as sim:
        run(sim, "--tty", "TTY", "BMC", "firmware").want(
            0, " ".join(f"{t}=PASS" for t in FIRMWARE.split()), keys=[],
            words=["is this BMC's", "Redfish On answered 503, logged",
                   "sd probe, sd status after a write, sd hold and sd abort on the shell"])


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
        if sim.state()["written"]:
            raise Bad("the card was written", r.out)


def c_rx():
    """The Ethernet driver out of buffers during a write, on the console:
    counted in the result, and no failure of the card path"""
    with Sim("rxerr") as sim:
        run(sim, "--tty", "TTY", "BMC", "big:2").want(
            0, "big:2=PASS", keys=[], words=["2 RX buffer errors on the console"])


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
    """reboot resets the BMC over Redfish in mid-write, with no console,
    and not where the BMC would power the host on afterwards"""
    with Sim() as sim:
        run(sim, "BMC", "reboot").want(
            0, "reboot=PASS", keys=[],
            words=["reboot RESETS THE BMC", "then the card initialises and takes a write"])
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
    """hold keeps the slot powered and writes nothing"""
    with Sim() as sim:
        r = run(sim, "BMC", "hold:3").want(
            0, "hold:3=PASS", keys=[],
            words=["no card is asked for", "Nothing was written to the card",
                   "the slot was held for 3 s; card detect said present"])
        st = sim.state()
        if st["written"] or st["rails"] or st["jobs"] != 1 or st["power_ups"] != 1:
            raise Bad(f"the board was left as {st}", r.out)
    with Sim("no-card") as sim:
        run(sim, "BMC", "hold:2").want(0, "hold:2=PASS", words=["card detect said absent"])
    with Sim("rails") as sim:
        run(sim, "BMC", "hold:2").want(1, "hold:2=FAIL", keys=["rails"])
    with Sim(nucleo=True) as sim:
        run(sim, "--nucleo", "BMC", "hold:2").want(
            0, "hold:2=PASS", words=["this image has no card detect"])
    # The production image has no hold: the run says which build to flash
    with Sim("production") as sim:
        run(sim, "BMC", "hold:2").want(1, "hold:2=FAIL", keys=["testbuild"])
    # Ctrl-C does not leave the slot powered for the rest of the hold
    with Sim() as sim:
        r = run(sim, "BMC", "hold:60", interrupt="RUN  hold").want(130, "hold:60=STOP")
        time.sleep(1)
        st = sim.state()
        if st["state"] != "idle" or st["rails"] or st["jobs"] != 1:
            raise Bad(f"the board was left as {st}", r.out)


def c_all():
    """Every test on a healthy board, with its console and somebody at it"""
    with Sim() as sim:
        tests = ("probe detect patterns shell sizes loop http interlock hoston short "
                 "toolarge abort_writing abort_verifying second pieces stall "
                 "reboot client big")
        run(sim, "--tty", "TTY", "BMC", "all", yes=False, terminal=True, typed="yes\n",
            hands=follow(sim), timeout=600).want(
            3, " ".join(f"{t}=PASS" for t in tests.split()) + " stacks=SKIP handshakes=SKIP",
            keys=[], words=["reboot RESETS THE BMC", "=== INCOMPLETE: 19 passed, 2 skipped",
                            "upload ended early after 3"])


def c_usage():
    """Command lines that make no sense, and those that only print"""
    run(None).want(2)
    run(None, "probe").want(2, words=["the BMC's address is missing"])
    run(None, "127.0.0.1", "nonesuch").want(2, words=["unknown test"])
    run(None, "127.0.0.1").want(2, words=["the BMC's serial console is missing"])
    run(None, "127.0.0.1", "client:3").want(2, words=["client takes no argument"])
    run(None, "127.0.0.1", "big:x").want(2, words=["big takes a number"])
    run(None, "ftp://127.0.0.1").want(2, words=["a host name or an address"])
    run(None, "--explain", "nonesuch").want(2)
    r = run(None, "--list").want(0)
    listed = re.findall(r"^(\w+) ", r.out, re.M)
    for name in BOARD.split() + FIRMWARE.split() + ["hold", "hoston", "stacks", "handshakes",
                                                    "stall", "reboot", "board", "firmware",
                                                    "all"]:
        if name not in listed:
            raise Bad(f"--list does not name {name}", r.out)
    run(None, "--explain", "rails").want(0, keys=["rails"])
    run(None, "--nucleo", "--explain", "rails").want(
        0, keys=["rails"], words=["nucleo_f756zg_sd.overlay"], nowords=["PG_PH1"])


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
    with open(SD_C) as f:
        sd_c = f.read()
    with open(TEST) as f:
        test = f.read()
    with open(SIM) as f:
        sim = f.read()
    known = re.search(r"^ERRORS = \{(.*?)^\}", test, re.M | re.S).group(1)
    for error, key in re.findall(r'"([^"]+)": "([\w-]+)"', known):
        if f'"{error}"' not in sd_c:
            raise Bad(f"the test knows the job error {error!r}, which src/sd.c cannot report")
        if key not in keys:
            raise Bad(f"{error!r} is explained by {key}, and there is no such explanation")
    for error in re.findall(r'"([^"]+)"', re.search(r"^ERRORS = \((.*?)\)", sim,
                                                    re.M | re.S).group(1)):
        if f'"{error}"' not in sd_c:
            raise Bad(f"the simulated board can report {error!r}, which src/sd.c cannot")
    # The jobs of hexdump have errors of their own, and the test starts
    # none of them: their functions are left out. Each string of an
    # assignment is taken, a conditional's two as well
    jobs = re.sub(r"^(?:static )?\w+ sd_(?:peek|poke)\w*\([^;{]*\)\n\{.*?^\}", "", sd_c,
                  flags=re.M | re.S)
    for error in [e for rhs in re.findall(r'error = ([^;]+);', jobs)
                  for e in re.findall(r'"([^"]+)"', rhs)]:
        if f'"{error}"' not in known:
            raise Bad(f"src/sd.c can report {error!r}, which the test does not know")


CASES = [
    ("healthy", c_healthy, False), ("detect", c_detect, False), ("nucleo", c_nucleo, False),
    ("standin", c_standin, False), ("no-card", c_no_card, False),
    ("inverted", c_inverted, False), ("no-answer", c_no_answer, False),
    ("rails", c_rails, False), ("rails-standin", c_rails_standin, False),
    ("read", c_read, False), ("read-back", c_read_back, False), ("write", c_write, False),
    ("verify", c_verify, False), ("pattern", c_pattern, False),
    ("host-on", c_host_on, False), ("power-busy", c_power_busy, False),
    ("no-service", c_no_service, False), ("login", c_login, False),
    ("nobody", c_nobody, False), ("stalled", c_stalled, False),
    ("gives-up", c_gives_up, False), ("slow-card", c_slow_card, False),
    ("left", c_left, False), ("reset", c_reset, False), ("reset-init", c_reset_init, False),
    ("gone", c_gone, False), ("interlock", c_interlock, False),
    ("swapped", c_swapped, False), ("card", c_card, False),
    ("card-small", c_card_small, False), ("stuck-detect", c_stuck_detect, False),
    ("question", c_question, False), ("interrupt", c_interrupt, False),
    ("console", c_console, False), ("no-console", c_no_console, False),
    ("wrong-tty", c_wrong_tty, False), ("rx", c_rx, False), ("hoston", c_hoston, False),
    ("reboot", c_reboot, False), ("redirect", c_redirect, False),
    ("slow-init", c_slow_init, False), ("hold", c_hold, False), ("usage", c_usage, False),
    ("tables", c_tables, False),
    ("busy", c_busy, True), ("no-data", c_no_data, True), ("all", c_all, True),
]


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

    bad = left = 0
    began = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
        for name, verdict, why, out, took in pool.map(one, todo):
            print(f"{verdict:<5}{name:<14}{took:6.1f} s  {why}", flush=True)
            bad += verdict == "BAD"
            left += verdict == "left"
            if out and a.show:
                print("\n".join("    | " + line for line in out.splitlines()))
    print(f"=== {len(todo) - bad - left} of {len(todo)} cases passed"
          + (f", {left} left out" if left else "") + (f", {bad} FAILED" if bad else "")
          + f", in {time.monotonic() - began:.0f} s")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
