#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""test-sd.py [options] BMC [TEST[:ARG] ...]

Hardware validation of the SD card slot of an Atlantis SLT board, for
board bring-up. The procedure is docs/sd-slt.md: read it first.

Checks the SD card path as far as the board's BMC can see it: the supply
of slot S2, card detect, the mux in front of the slot, the six signals to
the card and the BMC's card writer (src/sd.c). On a board whose host is
off it uploads images to the BMC over HTTPS and compares what the BMC
reports with what was sent. The jobs that bring no image, a probe of the
card and a hold of the slot, are started in the BMC's shell, and so is an
abort: the test types them on the BMC's serial console, which every run
is given with --tty.

EVERYTHING ON THE CARD IS OVERWRITTEN with test data, and nothing puts
back what it held. Host power on is refused while a job runs.

The steps for a board, in order. TTY is the BMC's serial console; -k
takes the BMC's certificate unchecked, or its plain HTTP on the test
build, which step 1 needs:

    test-sd.py -k --tty TTY BMC hold
                                    1: the slot powered and at the BMC for
                                    a minute, for a meter; needs no card
    test-sd.py -k --tty TTY BMC probe
                                    2: a first look and three more probes
                                    of the card; nothing is written
    test-sd.py -k --tty TTY BMC     3: validate the board: a first look
                                    that writes nothing, a question, then
                                    the tests of the set board; the card
                                    is left with a test image
    test-sd.py --check-card DEV     4: on a computer with a card reader,
                                    compare the card with the image the
                                    test wrote last

Other forms, each with --tty TTY as well:

    test-sd.py --password-file F --log-dir DIR BMC
                                    for a first board: the password from
                                    a file, the logs kept in DIR
    test-sd.py --yes --password-file F BMC
                                    for a script: nothing is asked
    test-sd.py BMC patterns big:256 tests by name, in place of the set
    test-sd.py BMC firmware         the set for a change to src/sd.c: what
                                    the card writer does with requests
    test-sd.py BMC all              every test but hold: hoston POWERS THE
                                    HOST ON and reboot RESETS THE BMC
    test-sd.py --nucleo BMC all     on the NUCLEO-F756ZG stand-in of
                                    docs/sd-nucleo.md
    test-sd.py --list               the tests and the sets
    test-sd.py --explain [NAME ...] what is said under each kind of failure

To try it without a board, scripts/bringup/sd_sim.py is a simulated one.
It does not run the firmware: docs/sd-card.md, "Testing the card writer",
says how a change to src/sd.c is tested.

BMC is the host name or address of the board's BMC. It is taken as https,
or http when nothing answers on port 443, and so is https:// or http:// in
front; http needs --insecure, as the password then crosses the network in
the clear. An https BMC's certificate is checked against the system's CAs,
or the CA of --cafile, unless -k says not to, as sd-write.py checks it. The
admin password comes from the file of --password-file, or is asked for.

Before anything is written the run takes a first look. It checks that the
BMC answers and has the card writer, that the host is off and the slot
free, and that a card answers: for that probe, `sd probe` on the console,
the BMC powers the slot, reads card detect, turns the mux and reads one
sector. A BMC that does not
answer, a host that is on or a slot that is taken stops the run there as
NOT READY. So does a firmware without card detect, unless --nucleo says
that the board is the stand-in. A card that does not answer is a failure.
Then, where a test that writes to the card is named, the run asks, unless
--yes is given. A run of hold alone takes the look without the probe: it
needs no card.

A test that fails says what the BMC said, what that means for the board,
what to check next and what state the card is in. The run goes on with the
next test unless the BMC has stopped answering, a job is stuck in it or
the console of --tty is lost. A job that the BMC reports as stalled is
waited for, --stall-wait seconds: the BMC's SD controller gives up on data
that does not come, minutes later, and only a job that is still there then
is stuck.

The exit status is 0 if the first look and every test passed, 1 if the
look or a test failed, 2 for a command line that makes no sense, 3 if
nothing failed and the run was not ready to start or left a test out, and
130 if it was interrupted.

The console of --tty is read as well, for the BMC's own errors, its
resets and the Ethernet driver running out of buffers. The log of a run
is kept in a new temporary directory unless --log-dir names one. detect
needs somebody at the board to take the card out and put it back; with
--yes it is skipped. Needs Python 3.8 or later and pyserial; ping for the
figures of big.
"""
import argparse
import base64
import getpass
import hashlib
import http.client
import itertools
import json
import os
import re
import select
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import urllib.parse
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
# The probe for an address alone is bmc_upload's, in scripts/
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(HERE))
try:
    from bmc_upload import probe_scheme  # noqa: E402
except ImportError:
    # A copy of this script by itself: the address needs its scheme
    def probe_scheme(host, insecure):
        raise ValueError(f"{host}: scripts/bmc_upload.py is not beside this script to find "
                         "the scheme, so give http:// or https:// in front of the address")
SD_WRITE = os.path.join(os.path.dirname(HERE), "sd-write.py")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# On the console: the STM32 Ethernet driver out of receive buffers, and a
# BMC that boots
RXERR = r"Failed to obtain RX buffer"
BOOT = r"\*\*\* Booting |BMC boot complete"
MIB = 1024 * 1024
SECTOR = 512
# Bytes per write to the socket of an upload. Over TLS each write is one
# record, and the BMC takes no record larger than its
# MBEDTLS_SSL_IN_CONTENT_LEN, which is 4096.
PIECE = 3072
# What a request to the BMC can die of
NETERR = (OSError, http.client.HTTPException, ValueError)


def tls_options():
    """The writer's options for the BMC's certificate, as this run has them."""
    return (["--insecure"] if X.insecure else []) + (["--cafile", X.cafile] if X.cafile else [])


def tls_words():
    """The same, as words of a command line to type"""
    return "".join(f"{shlex.quote(w)} " for w in tls_options())
# The first bytes of an image that names itself, see signed()
MAGIC = b"WallaBMC test-sd image 1\n"
# The image of the tests of the service: 128 KiB of 512-byte stripes, 0x55
# then 0xAA. Sector 0 is not zeros, which is what a card that holds part
# of an image has there.
STRIPES = (b"\x55" * 512 + b"\xaa" * 512) * 128
WIDTH = 100     # of a line of the results log, and of the terminal's at most


class Fail(Exception):
    """A test failed. advice names the entry of ADVICE that explains it,
    where the test knows; False: the failure is not the board's or the
    BMC's, and no entry is printed."""

    def __init__(self, text, advice=None):
        super().__init__(text)
        self.advice = advice


class Skip(Exception):
    pass


class Setup(Exception):
    """The run is not ready to start, for a reason that is not the card
    path's: the entry of ADVICE that says what to do, and what was seen"""

    def __init__(self, advice, text):
        super().__init__(text)
        self.advice = advice


class Ctx:
    pass


X = Ctx()
X.insecure = False
X.cafile = None


def clock(seconds):
    """Seconds as 1:05"""
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def length(seconds):
    """Seconds as 9 min 41 s"""
    m, s = divmod(int(round(seconds)), 60)
    return f"{m} min {s} s" if m else f"{s} s"


def amount(n):
    """A number of bytes as 14.6 GiB"""
    for unit, name in ((1 << 30, "GiB"), (MIB, "MiB"), (1024, "KiB")):
        if n >= unit:
            return f"{n / unit:.1f} {name}" if n % unit else f"{n // unit} {name}"
    return f"{n} bytes"


class Status:
    """What the run is doing right now, for the person in front of it: on
    a terminal one line that is rewritten in place, elsewhere a line when
    a test starts and every 30 s. None of it goes into the results log."""

    def __init__(self):
        self.live = sys.stdout.isatty()
        self.lock = threading.RLock()
        self.name = None        # the test in progress
        self.what = ""
        self.done = self.total = 0
        self.t0 = self.said = 0.0
        self.width = 0          # of what the terminal's line holds now
        self.quiet = False      # a question is on the terminal
        threading.Thread(target=self.tick, daemon=True).start()

    def begin(self, name, what):
        with self.lock:
            self.name, self.what = name, what
            self.done = self.total = 0
            self.t0 = self.said = time.monotonic()
            if self.live:
                self.draw()
            else:
                print(f"RUN  {name}", flush=True)

    def step(self, what, done=0, total=0):
        """The step of the test in progress and how far it is"""
        with self.lock:
            self.what, self.done, self.total = what, done, total

    def end(self):
        with self.lock:
            self.wipe()
            self.name = None

    def text(self, width=None):
        head = f"RUN  {self.name:<16}{self.what}"
        count = f": {self.done} of {self.total}" if self.total else ""
        took = f", {clock(time.monotonic() - self.t0)}"
        if width and len(head + count + took) > width:
            head = head[:max(14, width - len(count + took) - 3)] + "..."
        return (head + count + took)[:width]

    def draw(self):
        # A terminal that does not say how wide it is gets 80 columns
        text = self.text((shutil.get_terminal_size().columns or 80) - 1)
        sys.stdout.write("\r" + text + " " * max(0, self.width - len(text)) + "\r")
        sys.stdout.flush()
        self.width = len(text)

    def wipe(self):
        """Clear the terminal's line: something is about to be printed"""
        if self.live and self.width:
            sys.stdout.write("\r" + " " * self.width + "\r")
            sys.stdout.flush()
            self.width = 0

    def tick(self):
        while True:
            time.sleep(0.5)
            with self.lock:
                if self.name is None or self.quiet:
                    continue
                if self.live:
                    self.draw()
                elif time.monotonic() - self.said >= 30:
                    self.said = time.monotonic()
                    print(self.text(), flush=True)


def say(line="", show=True):
    """A line for the terminal and the results log; show=False: the log only"""
    with X.status.lock:
        if show:
            X.status.wipe()
            print(line, flush=True)
        X.results.write(line + "\n")
        X.results.flush()


def tell(first, text="", hang=8):
    """A paragraph for the terminal and the results log: first, then text
    behind it, wrapped; the lines that follow the first start with hang
    spaces. The log's lines are WIDTH wide, the terminal's no wider than
    the terminal."""
    def lines(width):
        # A command in backticks stays on one line where it fits one: it
        # is there to be copied
        room = width - hang
        whole = re.sub(r"`[^`]+`", lambda m: m.group(0).replace(" ", "\0")
                       if len(m.group(0)) <= room else m.group(0), text)
        out = textwrap.wrap(whole, width, initial_indent=first, subsequent_indent=" " * hang,
                            break_long_words=False, break_on_hyphens=False) or [first.rstrip()]
        return [line.replace("\0", " ") for line in out]
    wide = WIDTH
    if X.status.live:
        wide = max(60, min(WIDTH, (shutil.get_terminal_size().columns or 80) - 1))
    with X.status.lock:
        X.status.wipe()
        for line in lines(wide):
            print(line, flush=True)
        for line in lines(WIDTH):
            X.results.write(line + "\n")
        X.results.flush()


def ask(question):
    """Somebody at the board is asked to do something and to press Enter"""
    if X.yes or not sys.stdin.isatty():
        raise Skip("needs somebody at the board, and " +
                   ("--yes says nobody is asked" if X.yes else "there is no terminal to ask on"))
    with X.status.lock:
        X.status.wipe()
        X.status.quiet = True
    try:
        input(question + " Then press Enter: ")
    except EOFError:
        print()
        raise Skip("the question went unanswered") from None
    finally:
        X.status.quiet = False
    say(question + " Done, says the terminal.", show=False)


# ------------------------------------------------------------------ images
# Test data is a function of a seed and of the offset in the image, a
# megabyte at a time, so that a card can be compared with it later, on
# another computer, from the seed alone.

def body(seed, off, n):
    """n bytes of the test data of seed from offset off: no megabyte of
    it is like another"""
    first = off // MIB
    out = bytearray()
    for c in range(first, (off + n - 1) // MIB + 1):
        out += hashlib.shake_256(b"test-sd %d %d" % (seed, c)).digest(MIB)
    start = off - first * MIB
    return bytes(out[start:start + n])


def image(n, seed=1, mbr=False):
    """n bytes of test data; mbr: sector 0 ends in 55 AA, as one with a
    partition table does"""
    data = bytearray(body(seed, 0, n))
    if mbr and n >= SECTOR:
        data[510:512] = b"\x55\xaa"
    return bytes(data)


# The test data that the BMC makes itself, for sd fill and nor fill: the
# same bytes as test_data_make() in src/test_data.c. Random data comes a
# 4 KiB page at a time: 1024 little-endian words, the states of an
# xorshift32 generator that starts from the seed, each XORed with the
# page's number times an odd constant. A named image has a header of its
# own in its first sector, as signed() has
FILL_MAGIC = b"WallaBMC fill image 1\n"
FILL_PAGE = 4096
FILL_LANES = int.from_bytes(b"\x01\0\0\0" * (FILL_PAGE // 4), "little")  # a word in every lane


def fill_page(seed):
    """The 1024 words of every page of seed's random data, as one number,
    before the page's own constant"""
    x = (seed * 0x2545F491 ^ 0xA5A5A5A5) & 0xFFFFFFFF or 1
    words = []
    for _ in range(FILL_PAGE // 4):
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        words.append(x)
    return int.from_bytes(b"".join(w.to_bytes(4, "little") for w in words), "little")


def fill_header(size, seed):
    """The first sector of a named image of sd fill"""
    return (FILL_MAGIC + b"size=%d seed=%d\n" % (size, seed)).ljust(SECTOR, b"\0")


def test_data_parse(size, pattern, seed=None):
    """What test_data_parse() in src/test_data.c says of a pattern and a
    seed as the shell gives them: None where it takes them, else its words"""
    if pattern not in ("walking", "random", "named") and not re.fullmatch(r"[0-9a-fA-F]{2}", pattern):
        return "the pattern is two hex digits, walking, random or named"
    if pattern in ("random", "named"):
        if seed is None:
            return "random and named take a seed"
        if not re.fullmatch(r"\d+", seed) or int(seed) > 0xFFFFFFFF:
            return "the seed is a number from 0 to 4294967295"
    elif seed is not None:
        return "only random and named take a seed"
    if pattern == "named" and size < SECTOR:
        return "named takes 512 bytes or more"
    return None


def test_data(pattern, size, seed=0, off=0, n=None):
    """The n bytes at off, all of them to the end without n, of the image
    of size bytes that sd fill or nor fill makes of pattern: two hex
    digits, walking, random or named, the last two with seed"""
    n = size - off if n is None else n
    if pattern == "walking":
        turn = off % 4
        walk = b"\x11\x22\x44\x88"
        return ((walk[turn:] + walk[:turn]) * (n // 4 + 1))[:n]
    if pattern not in ("random", "named"):
        return bytes([int(pattern, 16)]) * n
    head = b""
    if pattern == "named" and off < SECTOR:
        head = fill_header(size, seed)[off:off + n]
        off, n = off + len(head), n - len(head)
    words = fill_page(seed)
    first, last = off // FILL_PAGE, (off + n - 1) // FILL_PAGE
    pages = b"".join((words ^ (p * 0x9E3779B1 & 0xFFFFFFFF) * FILL_LANES).to_bytes(FILL_PAGE, "little")
                     for p in range(first, last + 1)) if n > 0 else b""
    start = off - first * FILL_PAGE
    return head + pages[start:start + n]


def header(n, seed):
    """Sector 0 of an image that names itself: MAGIC, the size and the
    seed, and zeros behind them. No 55 AA: no computer is to take it for a
    partition table."""
    return (MAGIC + b"size=%d seed=%d\n" % (n, seed)).ljust(SECTOR, b"\0")


def signed(n, seed):
    """An image that names itself: header() in sector 0, then body(seed)"""
    return header(n, seed) + body(seed, SECTOR, n - SECTOR)


# What the data lines carry in each: a byte goes out as two groups of four
# bits, the high one first, bit 3 of a group on D3 and bit 0 on D0. So 0f
# is all four lines low, then all four high, and 5a is D2 and D0 high,
# then D3 and D1
PATTERNS = [
    ("zeros", lambda n: bytes(n)),
    ("ones", lambda n: b"\xff" * n),
    ("0f", lambda n: b"\x0f" * n),
    ("5a", lambda n: b"\x5a" * n),
    ("walking", lambda n: b"\x11\x22\x44\x88" * (n // 4)),
    ("random", lambda n: image(n, seed=11)),
]


def crc(data):
    return f"{zlib.crc32(data):08x}"


# ----------------------------------------------------------------- console

class Console:
    """The BMC's serial console: every line is kept and logged. Commands
    are typed only by the tests that say so."""

    def __init__(self, port, logpath):
        import serial
        self.serial = serial
        self.s = serial.Serial()
        self.s.port = port
        self.s.baudrate = 115200
        self.s.timeout = 0.1
        self.s.dtr = False
        self.s.rts = False
        self.s.open()
        self.log = open(logpath, "a")
        self.lines = []
        self.cond = threading.Condition()
        self.t0 = time.monotonic()
        self.stop = False
        self.lost = None
        self.th = threading.Thread(target=self._reader, daemon=True)
        self.th.start()

    def _reader(self):
        buf = b""
        while not self.stop:
            try:
                d = self.s.read(4096)
            except (self.serial.SerialException, OSError) as e:
                # Unplugged, or another program has opened the port
                with self.cond:
                    self.lost = f"the console was lost: {e}"
                    self.cond.notify_all()
                break
            if not d:
                continue
            buf += d
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                text = ANSI.sub("", raw.decode("utf-8", "replace"))
                text = text.replace("\r", "").replace("uart:~$ ", "").strip()
                if not text:
                    continue
                with self.cond:
                    self.lines.append(text)
                    self.cond.notify_all()
                self.log.write(f"[{time.monotonic() - self.t0:9.3f}] {text}\n")
                self.log.flush()

    def note(self, msg):
        self.log.write(f"### {time.strftime('%H:%M:%S')} {msg}\n")
        self.log.flush()

    def mark(self):
        with self.cond:
            return len(self.lines)

    def since(self, mark):
        with self.cond:
            return list(self.lines[mark:])

    def send(self, text):
        if self.lost:
            raise Fail(self.lost, False)
        self.note(">>> " + text)
        # In pieces: the shell's receive ring holds 64 characters and is
        # not read while the shell prints a log line
        data = (text + "\r").encode()
        for i in range(0, len(data), 32):
            if i:
                time.sleep(0.05)
            self.s.write(data[i:i + 32])
            self.s.flush()

    def wait(self, pattern, timeout, mark):
        pat = re.compile(pattern)
        end = time.monotonic() + timeout
        seen = mark
        with self.cond:
            while True:
                for i in range(seen, len(self.lines)):
                    if pat.search(self.lines[i]):
                        return self.lines[i]
                seen = len(self.lines)
                if self.lost:
                    raise Fail(self.lost, False)
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)

    def run(self, text, pattern, timeout=8):
        m = self.mark()
        self.send(text)
        return self.wait(pattern, timeout, m), m

    def count(self, pattern, mark):
        pat = re.compile(pattern)
        return sum(1 for line in self.since(mark) if pat.search(line))

    def close(self):
        self.stop = True
        self.th.join(1)
        self.s.close()


# What the shell says of a job that it did not start, as src/sd.c has it,
# and the entry of ADVICE for each
TURNED_DOWN = {
    "a job is already running": "busy", "host is not off": "host-on",
    "host power operation in progress": "power-busy",
    "SD slot not initialised": "firmware",
    "another job has the slot": "busy",
    "sd hold is not in this image": "testbuild",
}


# --------------------------------------------------------------------- BMC

# The job errors of src/sd.c and the entry of ADVICE for each, where a test
# did not provoke it
ERRORS = {
    "slot power failed": "rails", "no card": "no-card", "card init failed": "no-answer",
    "unsupported sector size": "card", "read failed": "read", "write failed": "write",
    "verify mismatch": "verify", "image larger than card": "card-small",
    "aborted": "aborted", "upload stalled": "upload", "upload ended early": "upload",
    "slot power not released": "release", "no hold in this build": "testbuild",
    "slot mux held": "mux", "slot mux not routed": "mux",
}


class Https(http.client.HTTPSConnection):
    """A connection to the address the BMC's name gave, with the certificate checked against
    the name, as a connection by the name would check it."""

    def __init__(self, addr, port, name, ctx, timeout):
        super().__init__(addr, port, timeout=timeout, context=ctx)
        self.name = name
        self.ctx = ctx

    def connect(self):
        http.client.HTTPConnection.connect(self)
        self.sock = self.ctx.wrap_socket(self.sock, server_hostname=self.name)


class Bmc:
    def __init__(self, url, addr, password, name=None, insecure=False, cafile=None):
        u = urllib.parse.urlsplit(url)
        self.addr = addr
        self.name = name or addr
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.auth = "Basic " + base64.b64encode(b"admin:" + password.encode()).decode()
        self.ctx = None
        if u.scheme == "https":
            # Checked against the system's CAs, or the one given: a BMC on a bench has a
            # self-signed certificate, which -k accepts
            self.ctx = ssl.create_default_context(cafile=cafile)
            if insecure:
                self.ctx.check_hostname = False
                self.ctx.verify_mode = ssl.CERT_NONE
        self.latency = []
        self.keep = None
        self.stall = None       # [first seen, last seen, state] of the job's stall
        self.gave_up = False    # the BMC gave the job's upload up, see refused()

    def connection(self, timeout=20):
        if self.ctx is None:
            return http.client.HTTPConnection(self.addr, self.port, timeout=timeout)
        return Https(self.addr, self.port, self.name, self.ctx, timeout)

    def req(self, method, path, body=None, auth=True, timeout=20):
        headers = {}
        if auth:
            headers["Authorization"] = self.auth
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, str)) else json.dumps(body)
            headers["Content-Type"] = "application/json"
        start = time.monotonic()
        c = self.connection(timeout)
        try:
            c.request(method, path, body=data, headers=headers)
            r = c.getresponse()
            out = r.read()
            return r.status, out
        finally:
            c.close()
            self.latency.append(time.monotonic() - start)

    def poll(self):
        """GET /sd on one kept-alive connection: no TLS handshake per poll."""
        for _ in (0, 1):
            try:
                if self.keep is None:
                    self.keep = self.connection()
                start = time.monotonic()
                self.keep.request("GET", "/sd", headers={"Authorization": self.auth})
                r = self.keep.getresponse()
                out = r.read()
                self.latency.append(time.monotonic() - start)
                if r.status == 200:
                    return json.loads(out)
            except NETERR:
                pass
            self.drop()
        return None

    def drop(self):
        if self.keep is not None:
            try:
                self.keep.close()
            except OSError:
                pass
            self.keep = None

    def status(self):
        code, out = self.req("GET", "/sd")
        if code != 200:
            raise Fail(f"GET /sd: HTTP {code}", "login" if code == 401 else "firmware")
        return json.loads(out)

    def job(self, command, done, timeout=45):
        """A job that brings no image is started in the BMC's shell:
        command is typed on the console. Returns None once the shell has
        started the job, which may be over by then and may have failed, as
        the status says. Where the shell did not start it, returns the
        shell's words for why."""
        self.stall = None
        name = command.split()[1]
        mark = X.con.mark()
        X.con.send(command)
        end = time.monotonic() + timeout
        while True:
            hit = X.con.wait(rf"{done}|sd {name} failed: |sd {name} still |sd {name} is over |"
                             "must wait for boot|Subcommands:|specify a subcommand|command not found",
                             1, mark)
            if hit and "must wait for boot" in hit:
                # Just after a reboot: the shell takes jobs once the BMC is up
                if time.monotonic() > end:
                    raise Fail(f"`{command}` on the console: the BMC was still booting after "
                               f"{timeout} s", "firmware")
                time.sleep(1)
                mark = X.con.mark()
                X.con.send(command)
                continue
            if hit:
                break
            # The shell waits for a probe for up to 30 s. A job that stands
            # still meanwhile is noted, as wait_state() notes it
            try:
                st = self.status()
            except NETERR:
                st = None
            if st and st["stalled"]:
                self.stalled(st)
            if time.monotonic() > end:
                raise Fail(f"`{command}` on the console: the BMC's shell said nothing in "
                           f"{timeout} s", "tty")
        # A command this image does not have: hold is the test build's. The
        # shell prints the help of sd for a subcommand it does not know
        if any(w in hit for w in ("Subcommands:", "specify a subcommand", "command not found")):
            return f"sd {name} is not in this image"
        if f"sd {name} is over " in hit:
            return "another job has the slot"
        m = re.search(rf"sd {name} failed: (.*) \(err=-?\d+\)", hit)
        if m and (m.group(1) in TURNED_DOWN or m.group(1).startswith("1 to ")):
            return m.group(1)
        return None

    def probe(self):
        """`sd probe`, which returns when the job is over"""
        return self.job("sd probe", r"^card: \d+ sectors")

    def hold(self, seconds):
        """`sd hold`, which returns once the slot is held"""
        return self.job(f"sd hold {seconds}", r"held for \d+ s")

    def stalled(self, st):
        """A job that the BMC reports stalled may still end by itself: the
        SD controller gives up on data that does not come. Notes when the
        stall began and raises once it has lasted longer than that takes."""
        now = time.monotonic()
        if self.stall is None:
            self.stall = [now, now, st["state"]]
        self.stall[1] = now
        if now - self.stall[0] > X.stall_wait:
            raise Fail(f"the job is {st['state']}, the BMC reports that it does not move, and "
                       f"it did not end in the {X.stall_wait:.0f} s the test then waited",
                       "stalled")
        X.status.step(f"the job is {st['state']} and does not move: waiting up to "
                      f"{clock(X.stall_wait)} for it to end by itself")

    def abort(self):
        """`sd abort`: the job that runs, if one does, ends as aborted"""
        X.con.send("sd abort")

    def power(self, kind):
        """Redfish: On or ForceOff"""
        return self.req("POST", "/redfish/v1/Systems/system/Actions/ComputerSystem.Reset",
                        {"ResetType": kind}, timeout=40)[0]

    def reboot(self):
        """Redfish: reset the BMC. It resets without an answer: None then,
        and the HTTP status of a BMC that answered and so did not reset."""
        try:
            return self.req("POST", "/redfish/v1/Managers/bmc/Actions/Manager.Reset",
                            {"ResetType": "ForceRestart"}, timeout=15)[0]
        except NETERR:
            return None

    def wait_state(self, want, timeout, poll=0.3, stop_on_idle=False, patient=False):
        """The status once the slot is in a state of want. patient: a BMC
        that does not answer is asked again until the time is up, as one
        that resets."""
        end = time.monotonic() + timeout
        while True:
            try:
                st = self.status()
            except NETERR:
                if not patient or time.monotonic() > end:
                    raise
                time.sleep(1)
                continue
            if st["state"] in want or (stop_on_idle and st["state"] == "idle"):
                return st
            if st["stalled"]:
                self.stalled(st)
                end = max(end, self.stall[0] + X.stall_wait + 10)
                time.sleep(1)
                continue
            if time.monotonic() > end:
                raise Fail(f"still {st['state']} after {timeout:.0f} s, expected "
                           f"{'/'.join(want)}", "firmware")
            time.sleep(poll)


class Upload:
    """One POST /sd/write, the image as its body: from here on the card
    may be written. The BMC writes the body as it arrives and answers
    when it has all of it, or before that to turn it down."""

    # When the BMC's web server closed a connection behind an answer of
    # its own. The BMC's TCP keeps such a connection for 1.5 s more, and it
    # has few to spare: with the others in use, none is left for the next
    # request, which the BMC then resets.
    closed = []

    def __init__(self, size, auth=True, writes=True, piece=None, on=None):
        # writes=False: one that the BMC must turn down before any write.
        # piece: the value of a Content-Range, for a request that brings
        # one piece of an image. on: the connection of the piece before
        if writes:
            X.dirty = True
        X.bmc.stall = None
        X.bmc.gave_up = False
        while len([t for t in Upload.closed if time.monotonic() - t < 1.6]) >= 3:
            time.sleep(0.1)
        self.size = size
        self.sent = 0
        self.closed = False
        self.turned_down = False
        self.c = on
        if on is None:
            self.c = X.bmc.connection(60)
            self.c.connect()
            # A send after close() is an error, not a new connection
            self.c.auto_open = 0
            # Otherwise megabytes sit in this computer's send buffer, and
            # what is sent says nothing about what the BMC has
            self.c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
        self.c.putrequest("POST", "/sd/write")
        if auth:
            self.c.putheader("Authorization", X.bmc.auth)
        self.c.putheader("Content-Type", "application/octet-stream")
        self.c.putheader("Content-Length", str(size))
        if piece:
            self.c.putheader("Content-Range", piece)
        self.c.endheaders()

    def answered(self):
        """The BMC has sent something: before it has the whole image, that
        is to turn the image down. That takes a BMC that sends nothing
        else on the connection, a TLS session ticket for one: it sends
        none, and scripts/test-tls-resumption.sh notices if it ever does."""
        sock = self.c.sock
        if self.closed or sock is None:
            return True     # nothing more is to be sent either way
        try:
            return (hasattr(sock, "pending") and sock.pending() > 0) or \
                bool(select.select([sock], [], [], 0)[0])
        except (OSError, ValueError):
            return True     # closed by another thread meanwhile

    def room(self):
        """Wait until the connection takes more of the image: False once
        the BMC has answered or the connection is gone. The BMC reads the
        rest of an image that it has turned down and drops it: to send
        that rest would only take time."""
        if self.answered():
            return False
        sock = self.c.sock
        try:
            readable, writable, _ = select.select([sock], [sock], [], 60)
        except (OSError, ValueError):
            return False    # closed by another thread meanwhile
        return bool(writable) and not readable

    def send(self, data, step=None, pause=0):
        """Send data, a piece at a time. False once the BMC has answered or
        the connection has died: nothing more is sent then."""
        view = memoryview(data)
        try:
            for off in range(0, len(data), PIECE):
                if not self.room():
                    return False
                if step and self.sent % MIB == 0:
                    X.status.step(step, self.sent // MIB, self.size // MIB)
                self.c.send(view[off:off + PIECE])
                self.sent += len(view[off:off + PIECE])
                if pause:
                    time.sleep(pause)
        except NETERR:
            # The BMC's web server closes the connection behind an answer
            # of its own, and a BMC that resets drops it
            return False
        return True

    def answer(self, timeout=60):
        """The HTTP status of the BMC's answer, which has no body. None:
        the connection died without an answer."""
        try:
            self.c.sock.settimeout(timeout)
            r = self.c.getresponse()
        except NETERR + (AttributeError,):  # no socket: closed meanwhile
            return None
        if self.sent < self.size:
            # An answer that comes before the request has ended has no end
            # yet: the BMC's web server ends it when the request ends. Its
            # own answer, to a second upload, it does end: with a close
            self.turned_down = True
            if r.will_close:
                Upload.closed.append(time.monotonic())
            return r.status
        try:
            r.read()
        except NETERR:
            pass
        return r.status

    def close(self):
        self.closed = True
        try:
            if self.turned_down and self.c.sock is not None:
                # The request has its answer and has not ended. The BMC's
                # web server keeps POST /sd/write for it, and answers every
                # other client 409, until the BMC sees this connection
                # close. It then lets go and closes its own end: wait for
                # that, so that the next request finds the BMC free
                self.c.sock.settimeout(10)
                self.c.sock.shutdown(socket.SHUT_WR)
                while self.c.sock.recv(4096):
                    pass
        except OSError:
            pass
        try:
            self.c.close()
        except OSError:
            pass


def early(u, th=None):
    """The answer that the upload u got before its image had gone: its
    HTTP status. Raises where no job was started. th: the thread that
    sends the image, which stops at an answer."""
    if th:
        th.join(10)
    code = u.answer(20)
    refused(code)
    return code


def started(u, what="", th=None):
    """The status once the job of the upload u shows in it. The BMC
    starts the job when it gets to the request, which is later than the
    request was sent: until then the slot still shows the job before."""
    end = time.monotonic() + 30
    while True:
        if u.answered():
            # Before the image has gone, an answer turns it down
            code = early(u, th)
            st = X.bmc.wait_state(("idle",), 60, patient=True)
            if st["result"] == "failed":
                raise job_failed(st, what + "the upload was turned down in mid-image; ", code)
            raise Fail(f"{what}the upload was answered HTTP {code} before its image had "
                       "gone", "firmware" if code else "gone")
        st = X.bmc.status()
        if st["state"] != "idle":
            return st
        if time.monotonic() > end:
            raise Fail(f"{what}no job showed within 30 s of an upload's first bytes",
                       "firmware")
        time.sleep(0.1)


def refused(code, what="POST /sd/write"):
    """Raises for an upload that the BMC turned down before any job. The
    answer does not say why: the status of the slot does."""
    if code in (None, 204):
        return
    st = X.bmc.status() if code in (409, 500) else None
    if code == 500:
        # The write has failed. Or the card took no data for 5 s and the
        # BMC gave the upload up: the job is then still there, and its end
        # says more
        X.bmc.gave_up = st["state"] != "idle"
        return
    key = {401: "login", 409: "power-busy"}.get(code, "firmware")
    if code == 409 and not st["host_off"]:
        key = "host-on"
    elif code == 409 and st["state"] != "idle":
        key = "busy"
    raise Fail(f"{what}: HTTP {code}", key)


def upload(data, step=None):
    """A whole write: the image uploaded, the BMC's answer, and the job
    waited for. Returns the HTTP status of the answer, None if none came,
    and the status of the slot once it is idle."""
    u = Upload(len(data))
    try:
        u.send(data, step)
        if step:
            X.status.step(step + ": waiting for the BMC's answer")
        code = u.answer()
    finally:
        u.close()
    refused(code)
    if step and code == 204:
        X.status.step(step + ": waiting for the read-back")
    return code, X.bmc.wait_state(("idle",), max(60, len(data) / 20000), patient=True)


def job_failed(st, what="", code=None):
    """The Fail for a job that did not end well and that no test meant to
    end so. code: the answer to its upload, where it was one"""
    if st["result"] == "none":
        # Only a boot leaves the BMC with no job to report
        return Fail(f"{what}the BMC knows of no job where one was running: it has reset",
                    "reset")
    key = ERRORS.get(st["error"], "log")
    after = ""
    if X.bmc.stall:
        # 15 s had passed when the BMC first reported it
        first, last, state = X.bmc.stall
        stood = last - first + 15
        after = f", after the job had stood still for about {stood:.0f} s"
        # The SD controller's wait for data is minutes long; a card that
        # never comes out of its initialisation is given up on sooner
        if state == "starting" and st["error"] == "card init failed" and stood > 120:
            key = "no-data"
    if code == 500 and (X.bmc.gave_up or st["error"] == "upload ended early"):
        # The BMC waits 5 s for the card to take the data it has, then
        # gives the upload up; the job ends as the card lets it
        what += "the BMC gave the upload up with HTTP 500, the card took no data for 5 s; "
        if st["error"] == "upload ended early":
            key = "slow"
    return Fail(f"{what}the BMC says: {st['error']}{after}", key)


def start(why, what):
    """A job that the BMC's shell did not start: why is its word for it"""
    if why is None:
        return
    raise Fail(f"`{what}` on the console: the BMC says: {why}",
               TURNED_DOWN.get(why, "firmware"))


def expect_ok(data, code, st, what=""):
    """A write that must have worked: code is the answer to its upload,
    st the status once the job was over"""
    if st["result"] != "ok":
        raise job_failed(st, what, code)
    if code != 204:
        raise Fail(f"{what}the BMC " + (f"answered the upload with HTTP {code}" if code else
                                        "gave the upload no answer") +
                   " where 204 was expected, and its status says ok",
                   "firmware" if code else "upload")
    if st["crc32"] != crc(data) or st["size"] != len(data):
        raise Fail(f"{what}the BMC says ok for {st['size']} bytes with crc32 {st['crc32']}, "
                   f"and was sent {len(data)} with crc32 {crc(data)}", "upload")


def expect_failed(st, error):
    """A job that must have failed in one way"""
    if st["result"] == "none":
        raise job_failed(st)
    if st["result"] != "failed" or st["error"] != error:
        got = st["error"] if st["result"] == "failed" else st["result"]
        raise Fail(f"expected the job to fail with {error!r}, the BMC says: {got}",
                   ERRORS.get(st["error"]) if st["result"] == "failed" and
                   ERRORS.get(st["error"]) in BOARD else "firmware")


def probe(what=""):
    """One probe: the card is initialised and sector 0 read. Returns the
    status, which has the card's size, card detect and whether sector 0
    ends in 55 AA."""
    start(X.bmc.probe(), "sd probe")
    st = X.bmc.wait_state(("idle",), 40, patient=True)
    if st["result"] != "ok":
        raise job_failed(st, what)
    return st


def console_errors(mark):
    """The warnings and errors on the console since mark"""
    if not X.con:
        return []
    time.sleep(1.2)     # the BMC's log thread prints late
    return [line for line in X.con.since(mark) if re.search(r"<(wrn|err)> ", line)]


# ------------------------------------------------------------------- tests

def t_probe(arg):
    """The card is initialised and sector 0 read, probe:N times (3): each
    time the slot is powered, card detect read, the mux turned to the BMC
    and back. Nothing is written."""
    n = int(arg or 3)
    sizes, times = [], []
    for i in range(n):
        X.status.step("probing the card", i, n)
        began = time.monotonic()
        st = probe(f"probe {i + 1} of {n}: ")
        times.append(time.monotonic() - began)
        sizes.append(st["card_size"])
    if len(set(sizes)) != 1:
        raise Fail(f"the card's size changed from probe to probe: {sizes}", "read")
    return (f"{n} probes, {sum(times) / n:.1f} s each: a card of {sizes[0]} bytes "
            f"({amount(sizes[0])})" + (", card detect says present each time"
                                       if st["card_detect"] else ""))


def t_detect(arg):
    """Somebody takes the card out and puts it back: card detect must
    follow, and a card must initialise after a job that found none."""
    ask(f"Take the card out of {X.where}.")
    X.status.step("probing the empty slot")
    start(X.bmc.probe(), "sd probe")
    out = X.bmc.wait_state(("idle",), 40)
    if out["result"] == "ok":
        raise Fail("a card answered although it was to be taken out: nothing can be said "
                   "about card detect", False)
    if out["error"] not in ("no card", "card init failed"):
        raise job_failed(out, "with the card out, ")
    ask(f"Put the card back into {X.where}.")
    X.status.step("probing the card again")
    # A card pushed into a live socket can reset the BMC, and a driver
    # fresh from a boot proves nothing about one that has failed an init
    if X.bmc.wait_state(("idle",), 60, patient=True)["result"] == "none":
        raise Fail("the BMC reset when the card was put back: it knows of no job any more",
                   "reset")
    back = None
    for i in range(2):
        start(X.bmc.probe(), "sd probe")
        back = X.bmc.wait_state(("idle",), 40)
        if back["result"] != "ok":
            break
    wired = out["card_detect"] != "" or back["card_detect"] != ""
    if not wired:
        if back["result"] != "ok":
            raise job_failed(back, "with the card back in, ")
        return ("card out: card init failed; card back in: it initialises again, twice. "
                "This image has no card detect")
    if out["error"] == "card init failed" and back["error"] == "no card":
        raise Fail("card detect reads the wrong way round: with the card out the BMC went on "
                   "and failed to initialise a card, with the card in it says `no card`",
                   "detect")
    if out["error"] == "card init failed":
        raise Fail("with the card out, card detect still said present: the BMC went on and "
                   "failed to initialise a card", "detect")
    if back["result"] != "ok":
        raise job_failed(back, "card detect said absent with the card out, and with the card "
                         "back in, ")
    return ("card out: card detect says absent and the job stops there; card back in: "
            "present, and the card initialises twice")


def t_patterns(arg):
    """Six megabytes, each of one data pattern, are written and read back:
    the data lines held still, all four switching together at every clock,
    neighbours switching against each other, one line high at a time, and
    random data."""
    size = int(arg or 1) * MIB
    bad, good = [], []
    first = None
    for i, (name, make) in enumerate(PATTERNS):
        X.status.step(f"writing {name}", i, len(PATTERNS))
        data = make(size)
        st = None
        try:
            code, st = upload(data)
            expect_ok(data, code, st)
            good.append(name)
        except Fail as e:
            bad.append(f"{name}: {st['error'] if st and st['result'] == 'failed' else e}")
            first = first or e
    if bad and good:
        raise Fail(f"{len(bad)} of {len(PATTERNS)} patterns failed ({'; '.join(bad)}) and "
                   f"{len(good)} were written and read back ({', '.join(good)})", "pattern")
    if bad:
        raise Fail(f"none of the {len(PATTERNS)} patterns was written and read back: "
                   f"{'; '.join(bad)}", first.advice)
    return (f"{len(PATTERNS)} patterns of {amount(size)} written and read back: "
            f"{', '.join(good)}")


def t_client(arg):
    """scripts/sd-write.py, the tool an image is written with, writes a
    megabyte that names itself."""
    data = signed(MIB, seed=5)
    with tempfile.TemporaryDirectory(prefix="test-sd-") as tmp:
        img = os.path.join(tmp, "test.img")
        pw = os.path.join(tmp, "password")
        with open(img, "wb") as f:
            f.write(data)
        with open(os.open(pw, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(X.password + "\n")
        # The name, which the writer checks the certificate against; with -k, the address the name
        # gave at the start, as every other request
        url = f"{urllib.parse.urlsplit(X.url).scheme}://{X.host if X.insecure else X.name}:{X.port}"
        cmd = [sys.executable, SD_WRITE, *tls_options(), "--password-file", pw, url, img]
        X.dirty = True
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    out = (r.stdout + r.stderr).replace("\r", "\n").strip().splitlines()
    last = out[-1] if out else ""
    if r.returncode != 0 or last != "ok, crc32 " + crc(data):
        # Where the BMC's job failed, the tool's last line is the BMC's word
        said = last[len("sd-write: "):] if last.startswith("sd-write: ") else ""
        raise Fail(f"sd-write.py ended with status {r.returncode}: "
                   f"{' | '.join(out[-3:]) or 'it printed nothing'}",
                   ERRORS.get(said, "client"))
    X.card = ("client", len(data), 5)
    return last


def t_interlock(arg):
    """While a job has the slot the BMC refuses host power on, and a power
    off as long as the job holds the slot's rail. The job is a hold:
    nothing is written."""
    mark = X.con.mark()
    try:
        why = X.bmc.hold(60)
    except BaseException:
        # Typed, and not yet answered: Ctrl-C, or a shell that said nothing.
        # The hold may be running, so it is not left up for a minute
        try:
            X.bmc.abort()
        except NETERR + (Fail,):  # a console that was lost too: the stop stays the stop
            pass
        raise
    if why == "sd hold is not in this image":
        raise Skip("sd hold is a command of the board validation build, and this image has no "
                   "such command: the interlock is checked with the board's test variant "
                   "(docs/board-test.md)")
    start(why, "sd hold 60")
    try:
        st = X.bmc.wait_state(("holding",), 30, stop_on_idle=True)
        if st["state"] != "holding":
            raise job_failed(st, "the hold ended before the slot was held; ")
        code = X.bmc.power("On")
        if code != 503:
            off = X.bmc.status()["host_off"]
            raise Fail(f"Redfish On while a job held the slot: HTTP {code}, expected 503" +
                       ("" if off else "; THE HOST IS ON"), "interlock")
        if not X.bmc.status()["host_off"]:
            raise Fail("Redfish On was answered 503 and the host is on", "interlock")
        off = X.bmc.power("ForceOff")
        if off != 503 and not (X.nucleo and off == 204):
            raise Fail(f"Redfish ForceOff while a job held the slot: HTTP {off}, expected "
                       "503: the BMC is to keep the slot's rail up", "interlock")
        st = X.bmc.status()
        if st["state"] != "holding":
            raise Fail(f"after the ForceOff the hold is {st['state']}: "
                       f"{st['error'] or st['result']}",
                       ERRORS.get(st["error"], "firmware"))
    finally:
        X.bmc.abort()
        st = X.bmc.wait_state(("idle",), 15)
        # Not before the job has ended: a power off is refused until then
        if not st["host_off"]:
            X.bmc.power("ForceOff")
    expect_failed(st, "aborted")
    logged = ""
    if X.con:
        logged = (", logged" if X.con.wait(r"Host power on locked out", 3, mark)
                  else ", NOT logged on the console")
    return (f"the slot held: Redfish On answered 503{logged}, the host stayed off; ForceOff "
            f"answered {off}" + (", refused: the BMC holds the slot's rail" if off == 503
                                 else ": this slot has power of its own"))


def t_big(arg):
    """A larger image that names itself, big:MIB[,POLL] (64 MiB), with the
    rate of each phase, pings and the time of GET /sd meanwhile, which is
    asked every POLL seconds (1). It is what --check-card compares a card
    with."""
    parts = (arg or "64").split(",")
    mib = int(parts[0])
    every = max(0.2, float(parts[1])) if len(parts) > 1 else 1.0
    X.status.step("making the image")
    data = signed(mib * MIB, seed=mib)
    mark = X.con.mark() if X.con else 0
    X.bmc.latency = []
    ping = None
    if shutil.which("ping"):
        ping = subprocess.Popen(["ping", "-n", "-i", "0.2", "-q", X.bmc.addr],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    res = {}
    samples = []        # (when, bytes read back) of each look at the read-back
    u = Upload(len(data))

    def sender():
        u.send(data, "sending")
        # The BMC answers when it has the last byte: it then finishes the
        # write and reads the card back
        res["code"] = u.answer()
        res["answered"] = time.monotonic()

    began = time.monotonic()
    th = threading.Thread(target=sender, daemon=True)
    th.start()
    try:
        while th.is_alive():
            X.bmc.poll()
            th.join(every)
        code = res.get("code")
        refused(code)
        limit = time.monotonic() + 120 + len(data) / (64 * 1024)
        while code == 204 and time.monotonic() < limit:
            st = X.bmc.poll()
            # A job that is over or stands still is seen to below
            if st and (st["state"] == "idle" or st["stalled"]):
                break
            if st and st["state"] == "verifying":
                samples.append((time.monotonic(), st["done"]))
                X.status.step("read back", st["done"] // MIB, mib)
            time.sleep(every)
    finally:
        X.bmc.drop()
        u.close()
        pout = ""
        if ping:
            ping.send_signal(2)
            try:
                pout = ping.communicate(timeout=5)[0]
            except subprocess.TimeoutExpired:
                ping.kill()
    st = X.bmc.wait_state(("idle",), 60, patient=True)
    end = time.monotonic()
    rx = 0
    if X.con:
        time.sleep(0.5)
        rx = X.con.count(RXERR, mark)
    loss = re.search(r"(\d+) packets transmitted, (\d+) received.* ([\d.]+)% packet loss", pout)
    rtt = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)/", pout)
    lat = X.bmc.latency
    detail = f"{mib} MiB, "
    if code == 204:
        t_written = res["answered"]
        # The read-back by what was read between two looks: its end is
        # only seen at the next one
        back = mib * 1024 / max(end - t_written, 0.001)
        if len(samples) > 1 and samples[-1][0] - samples[0][0] >= 1:
            back = (samples[-1][1] - samples[0][1]) / 1024 / (samples[-1][0] - samples[0][0])
        detail += (f"written at {mib * 1024 / (t_written - began):.0f} KiB/s "
                   f"({t_written - began:.1f} s), read back at {back:.0f} KiB/s "
                   f"({end - t_written:.1f} s), ")
    detail += f"{end - began:.1f} s in all"
    if X.con:
        detail += f", {rx} RX buffer errors on the console"
    if loss:
        detail += f", {int(loss.group(1)) - int(loss.group(2))} of {loss.group(1)} pings lost"
    if rtt:
        detail += f" (avg {rtt.group(1)} max {rtt.group(2)} ms)"
    if lat:
        detail += (f", GET /sd avg {1000 * sum(lat) / len(lat):.0f} max "
                   f"{1000 * max(lat):.0f} ms over {len(lat)}")
    expect_ok(data, code, st, detail + "; ")
    X.card = ("big", len(data), mib)
    return detail


def t_hold(arg):
    """Keeps the slot powered and the mux at the BMC for hold:SECONDS (60),
    the card left alone, for a meter or a scope, and says what the BMC
    reads on card detect meanwhile. Needs no card, and writes nothing."""
    seconds = int(arg or 60)
    began = time.monotonic()
    seen = []       # what card detect said, each change once
    mine = False    # a hold of this test may be running in the BMC
    try:
        while time.monotonic() - began < seconds:
            # The BMC holds the slot for ten minutes at most at a time
            left = max(1, min(600, round(seconds - (time.monotonic() - began))))
            mine = True
            why = X.bmc.hold(left)
            mine = why is None
            start(why, f"sd hold {left}")
            st = X.bmc.wait_state(("holding",), 30, stop_on_idle=True)
            end = time.monotonic() + left + 30
            while st["state"] == "holding":
                if time.monotonic() > end:
                    raise Fail(f"the slot is still held 30 s after the {left} s that were "
                               "asked for", "firmware")
                said = st["card_detect"]
                if said and seen[-1:] != [said]:
                    seen.append(said)
                # Short: with the count and the clock it must fit 80 columns
                X.status.step((f"card detect says {said}: " if said else "") +
                              "measure now", int(time.monotonic() - began), seconds)
                time.sleep(0.5)
                st = X.bmc.status()
            mine = False
            if st["result"] != "ok":
                raise job_failed(st, "the hold ended before its time; ")
    finally:
        # After Ctrl-C as well: the slot is not left powered for minutes
        if mine:
            try:
                X.bmc.abort()
            except NETERR + (Fail,):  # a console that was lost: what ended the hold is what is said
                pass
    X.bmc.wait_state(("idle",), 15)
    return (f"the slot was held for {seconds} s" +
            (f"; card detect said {', then '.join(seen)}" if seen else
             "; this image has no card detect"))


def t_shell(arg):
    """The shell's sd probe, sd status after a write, sd hold and sd
    abort. Types on the console."""
    con = X.con
    hit, m = con.run("sd probe", r"^card: \d+ sectors|sd probe failed|sd probe still", 40)
    if not hit or not hit.startswith("card:"):
        raise Fail(f"sd probe: {hit}", "firmware")
    if not con.wait(r"sector 0 (ends|does not end) in 55 AA", 5, m):
        raise Fail("sd probe logged nothing about sector 0", "firmware")
    data = STRIPES
    code, st = upload(data)
    expect_ok(data, code, st)
    hit, _ = con.run("sd status", r"last job: .*")
    if not hit or f"last job: ok, {len(data)} bytes, crc32 {crc(data)}" not in hit:
        raise Fail(f"sd status: {hit}", "firmware")
    X.bmc.stall = None      # a job of its own, started on the console
    hit, _ = con.run("sd hold 30", r"held for 30 s, sd abort|sd hold failed|sd hold still|"
                     r"specify a subcommand|command not found", 40)
    if hit and ("specify a subcommand" in hit or "command not found" in hit):
        return ("sd probe and sd status after a write on the shell; sd hold is the test "
                "build's and not in this image")
    if not hit or "held for" not in hit:
        raise Fail(f"sd hold: {hit}", "firmware")
    con.send("sd abort")
    expect_failed(X.bmc.wait_state(("idle",), 15), "aborted")
    return "sd probe, sd status after a write, sd hold and sd abort on the shell"


def t_sizes(arg):
    """Odd image sizes: the padding of the last sector and the edges of
    the BMC's buffer."""
    sizes = [1, 511, 512, 513, 8191, 8192, 8193, 16384, 131071, 131073]
    for i, n in enumerate(sizes):
        X.status.step(f"writing {n} bytes", i, len(sizes))
        data = image(n, seed=7)
        code, st = upload(data)
        expect_ok(data, code, st, f"{n} bytes: ")
    return f"sizes {' '.join(str(n) for n in sizes)}"


def t_loop(arg):
    """Writes in a row, loop:N (20): every one powers the slot and
    initialises the card again."""
    n = int(arg or 20)
    data = STRIPES
    mark = X.con.mark() if X.con else 0
    times = []
    for i in range(n):
        X.status.step("writing 128 KiB", i, n)
        began = time.monotonic()
        code, st = upload(data)
        expect_ok(data, code, st, f"job {i + 1} of {n}: ")
        times.append(time.monotonic() - began)
    detail = (f"{n} jobs, {min(times):.2f}/{sum(times) / n:.2f}/{max(times):.2f} s "
              "min/avg/max")
    if X.con:
        time.sleep(0.5)
        detail += f", {X.con.count(RXERR, mark)} RX buffer errors on the console"
    return detail


def writing(data, name, done=256 * 1024):
    """Start a slow upload and return once done bytes are on the card:
    (the upload, the thread that sends it, the status)"""
    u = Upload(len(data))
    # At most 800 KiB/s: slow enough for a request to come in between
    th = threading.Thread(target=u.send, args=(data, None, 0.005), daemon=True)
    th.start()
    try:
        st = started(u, f"{name}: ", th)
        end = time.monotonic() + 30
        while not (st["state"] == "writing" and st["done"] >= done):
            code = None
            if u.answered():
                # Turned down in mid-image: the job says why once it is over
                code = early(u, th)
                st = X.bmc.wait_state(("idle",), 60, patient=True)
            if st["state"] == "idle" and st["result"] != "ok":
                raise job_failed(st, f"{name}: the upload ended before {amount(done)} were "
                                 "written; ", code)
            if st["state"] == "idle" or time.monotonic() > end:
                raise Fail(f"{name}: {amount(done)} were not written within 30 s, the job "
                           f"is {st['state']} at {st['done']} bytes", "firmware")
            time.sleep(0.3)
            st = X.bmc.status()
    except BaseException:
        u.close()
        th.join(5)
        raise
    return u, th, st


def t_http(arg):
    """The status codes of the endpoints, and what is turned down while an
    image is on its way."""
    checks = []
    n = len(STRIPES)

    def want(code, got, what):
        checks.append(f"{what} {got}")
        if got != code:
            raise Fail(f"{what}: HTTP {got}, expected {code}", "firmware")

    def said(why, got, what):
        checks.append(f"{what}: {got}")
        if got != why:
            raise Fail(f"{what}: the BMC's shell says {got}, expected `{why}`", "firmware")

    def turned_down(what, **how):
        u = Upload(n, writes=False, **how)
        try:
            return u.answer(20)
        finally:
            u.close()

    want(401, X.bmc.req("GET", "/sd", auth=False)[0], "GET /sd no login")
    want(401, turned_down("no login", auth=False), "POST /sd/write no login")
    want(405, X.bmc.req("GET", "/sd/write")[0], "GET /sd/write")
    want(416, turned_down("a range that is none", piece=f"bytes 0-{n - 1}"),
         "POST /sd/write with a Content-Range that is none")
    want(400, turned_down("a range of another length", piece=f"bytes 0-{n}/{2 * n}"),
         "with a Content-Range of another length")
    want(409, turned_down("a piece that nothing waits for", piece=f"bytes {n}-{2 * n - 1}/{2 * n}"),
         "with a piece that no write waits for")
    # A probe, a hold and an abort are the shell's, and not on the network
    for path in ("/sd/probe", "/sd/hold", "/sd/abort"):
        want(404, X.bmc.req("POST", path, {})[0], f"POST {path}")
    why = X.bmc.hold(0)
    no_hold = why == "sd hold is not in this image"  # the test build's: its checks are skipped on another
    if not no_hold:
        said("1 to 600 seconds", why, "sd hold 0")
    st = X.bmc.status()
    for key in ("slot", "state", "stalled", "host_off", "size", "done", "card_size",
                "result", "error", "crc32", "card_detect", "boot_signature"):
        if key not in st:
            raise Fail(f"GET /sd has no {key}", "firmware")
    # Four megabytes: the requests below take longer than one megabyte does
    u, th, st = writing(image(4 * MIB, seed=2), "http", 64 * 1024)
    try:
        want(409, turned_down("a second image"), "a second upload meanwhile")
        said("a job is already running", X.bmc.probe(), "sd probe meanwhile")
        if not no_hold:
            said("a job is already running", X.bmc.hold(5), "sd hold meanwhile")
        X.bmc.abort()
        st = X.bmc.wait_state(("idle",), 15)
        th.join(15)
        want(500, u.answer(15), "the upload that was aborted")
    finally:
        u.close()
        th.join(5)
    expect_failed(st, "aborted")
    return ", ".join(checks)


def t_hoston(arg):
    """POWERS THE HOST ON: with the host on a write and a probe are
    refused, and after a power off a write works again."""
    try:
        code = X.bmc.power("On")
        off = code == 503 or X.bmc.status()["host_off"]
    except BaseException:
        # Whether the host came on is not known: it is not left on behind a
        # request that died or a Ctrl-C
        try:
            X.bmc.power("ForceOff")
        except NETERR:
            pass
        raise
    if code == 503:
        raise Fail("Redfish On with no job running: HTTP 503", "power-busy")
    if off:
        X.bmc.power("ForceOff")
        raise Skip(f"the host did not power on (Redfish On: HTTP {code}): this test needs "
                   "one that does")
    try:
        u = Upload(len(STRIPES), writes=False)
        try:
            code = u.answer(20)
        finally:
            u.close()
        if code != 409 or X.bmc.status()["host_off"]:
            raise Fail(f"POST /sd/write with the host on: HTTP {code}, expected 409 and a "
                       "status that says the host is not off", "firmware")
        why = X.bmc.probe()
        if why != "host is not off":
            raise Fail(f"`sd probe` with the host on: the BMC's shell says {why}, expected "
                       "`host is not off`", "firmware")
    finally:
        off = X.bmc.power("ForceOff")
    if not X.bmc.status()["host_off"]:
        raise Fail(f"the host is still on after Redfish ForceOff (HTTP {off})", "firmware")
    code, st = upload(STRIPES)
    expect_ok(STRIPES, code, st, "after the power off: ")
    return "host on: a write answered 409, a probe refused; host off again: a write works"


def t_short(arg):
    """The sender closes in the middle of an image: the job fails, and
    sector 0, which is written last, is left zeroed."""
    data = image(131072, seed=3, mbr=True)
    code, st = upload(data)
    expect_ok(data, code, st, "the good image: ")
    if not probe()["boot_signature"]:
        raise Fail("after a good write of an image that ends sector 0 in 55 AA, a probe "
                   "does not find 55 AA there", "verify")
    data2 = image(131072, seed=4, mbr=True)
    u = Upload(len(data2))
    try:
        u.send(data2[:65536])
        started(u)
    finally:
        u.close()
    st = X.bmc.wait_state(("idle",), 40)
    expect_failed(st, "upload ended early")
    if probe()["boot_signature"]:
        raise Fail("sector 0 ends in 55 AA after the write that failed: it was to be "
                   "left zeroed", "firmware")
    return f"{st['error']} at {st['done']} of {len(data2)} bytes; sector 0 held back"


def t_stall(arg):
    """The sender goes silent in the middle of an image: the BMC's web
    server closes a connection that brings nothing for 30 s, and the job
    ends with it."""
    data = STRIPES
    u = Upload(len(data))
    try:
        u.send(data[:65536])
        began = time.monotonic()
        started(u)
        st = X.bmc.wait_state(("idle",), 75, poll=2)
        took = time.monotonic() - began
    finally:
        u.close()
    expect_failed(st, "upload ended early")
    if took > 45 or took < 8:
        raise Fail(f"the BMC gave the silent sender up after {took:.0f} s, expected 30",
                   "firmware")
    return f"upload ended early after {took:.0f} s of silence"


def t_toolarge(arg):
    """An image one sector larger than the card is turned down before any
    write."""
    size = probe()["card_size"]
    u = Upload(size + SECTOR, writes=False)
    try:
        # The BMC answers a piece of the body, once it knows the card
        u.send(bytes(PIECE))
        code = u.answer(40)
    finally:
        u.close()
    refused(code)
    st = X.bmc.wait_state(("idle",), 30)
    if st["done"]:
        X.dirty = True
    expect_failed(st, "image larger than card")
    if st["done"]:
        raise Fail(f"{st['done']} bytes of an image larger than the card were written before "
                   "it was turned down", "firmware")
    if code != 500:
        raise Fail(f"an image larger than the card was answered HTTP {code}, expected 500",
                   "firmware")
    return f"card of {size} bytes, {size + SECTOR} answered 500"


def t_abort_writing(arg):
    """Abort in the middle of the upload."""
    data = image(4 * MIB, seed=5)
    u, th, st = writing(data, "abort_writing")
    try:
        began = time.monotonic()
        X.bmc.abort()
        st2 = X.bmc.wait_state(("idle",), 15)
        took = time.monotonic() - began
        th.join(15)
        code = u.answer(15)
    finally:
        u.close()
        th.join(5)
    expect_failed(st2, "aborted")
    if code != 500:
        raise Fail(f"the upload that was aborted was answered HTTP {code}, expected 500",
                   "firmware")
    return (f"aborted at {st['done']} of {len(data)} bytes, idle {took:.1f} s later, the "
            f"upload answered {code}")


def t_abort_verifying(arg):
    """Abort during the read-back: sector 0 is wiped."""
    # Large enough for the read-back to last through two requests
    data = image(16 * MIB, seed=6, mbr=True)
    u = Upload(len(data))
    try:
        u.send(data, "sending")
        code = u.answer()
    finally:
        u.close()
    refused(code)
    if code == 204:
        # The BMC has the last byte, and the card may still be busy with
        # the last of the image: the read-back follows
        st = X.bmc.wait_state(("verifying",), 60, stop_on_idle=True)
    else:
        st = X.bmc.wait_state(("idle",), 60, patient=True)
    if st["state"] != "verifying":
        if st["result"] == "failed":
            raise job_failed(st, "the write ended before its read-back; ", code)
        raise Fail(f"the upload was answered HTTP {code} and the job was {st['state']}: "
                   "no read-back to abort", "firmware")
    began = time.monotonic()
    X.bmc.abort()
    st2 = X.bmc.wait_state(("idle",), 20)
    took = time.monotonic() - began
    expect_failed(st2, "aborted")
    if probe()["boot_signature"]:
        raise Fail("sector 0 still ends in 55 AA after the abort: it was to be wiped",
                   "firmware")
    return (f"aborted at {st2['done']} of {len(data)} bytes read back, idle {took:.1f} s "
            "later; sector 0 wiped")


def t_second(arg):
    """A second upload while one is on its way is turned away, and the
    first goes on."""
    data = STRIPES
    a = Upload(len(data))
    try:
        a.send(data[:len(data) // 2])
        started(a, "the first upload: ")
        b = Upload(len(data))
        try:
            second = b.answer(20)
        finally:
            b.close()
        a.send(data[len(data) // 2:])
        code = a.answer()
    finally:
        a.close()
    st = X.bmc.wait_state(("idle",), 30)
    expect_ok(data, code, st, f"the second upload was answered HTTP {second}; the first: ")
    if second != 409:
        raise Fail(f"a second upload while one was on its way: HTTP {second}, expected 409",
                   "firmware")
    return f"second upload: HTTP {second}; the first: HTTP {code}, written and read back"


def t_reboot(arg):
    """RESETS THE BMC in the middle of an upload, over Redfish; the card
    must then initialise again."""
    # Asked again: the look takes a policy that it could not read for disabled
    code, out = X.bmc.req("GET", "/redfish/v1/Systems/system")
    if X.auto_on or code != 200 or \
            json.loads(out).get("PowerRestorePolicy") != "AlwaysOff":
        raise Skip("auto power-on is enabled, or the BMC did not say: after its reset the "
                   "BMC would power the host "
                   "on, against a card that holds test data. `config host auto_poweron "
                   "disable` first")
    data = image(4 * MIB, seed=9)
    u, th, st = writing(data, "reboot")
    try:
        X.reboots = True
        mark = X.con.mark() if X.con else 0
        # From the request on: a BMC that resets leaves it to time out
        began = time.monotonic()
        code = X.bmc.reboot()
        if code is not None:
            raise Fail(f"Manager.Reset was answered HTTP {code}: a BMC that resets does not "
                       "answer", "firmware")
        while True:
            try:
                st = X.bmc.status()
                break
            except NETERR + (Fail,):
                if time.monotonic() - began > 90:
                    raise Fail("no answer to GET /sd 90 s after the BMC was reset",
                               "gone") from None
                time.sleep(2)
        took = time.monotonic() - began
    finally:
        u.close()
        th.join(5)
    if st["state"] != "idle" or st["result"] != "none":
        raise Fail(f"after the reset the slot is {st['state']} and the last job "
                   f"{st['result']}: the BMC did not reset", "firmware")
    if X.con and not X.con.wait(BOOT, 5, mark):
        raise Fail("the BMC reset, and its console shows no boot banner", "tty")
    st = probe("after the reset, ")
    code, st = upload(STRIPES)
    expect_ok(STRIPES, code, st, "the write after the reset: ")
    return (f"reset in mid-write, back after {took:.0f} s; then the card initialises and "
            "takes a write")


def t_pieces(arg):
    """A megabyte in pieces, pieces:KIB each (64): every piece a request
    with a Content-Range, as a browser has to send an image. One that is
    out of its turn is turned down, and the write goes on."""
    step = int(arg or 64) * 1024
    data = image(MIB, seed=13)
    total = len(data)
    count = -(-total // step)
    u = None
    try:
        for i, at in enumerate(range(0, total, step)):
            X.status.step("sending pieces", i, count)
            part = data[at:at + step]
            u = Upload(len(part), on=u.c if u else None,
                       piece=f"bytes {at}-{at + len(part) - 1}/{total}")
            u.send(part)
            code = u.answer()
            if at + step < total and code != 204:
                refused(code)
                raise Fail(f"piece {i + 1} of {count} was answered HTTP {code}, expected 204",
                           "firmware")
            if i == 0 and count > 2:
                # One that leaves a gap, on a connection of its own
                o = Upload(len(part), writes=False,
                           piece=f"bytes {at + 2 * step}-{at + 2 * step + len(part) - 1}/{total}")
                try:
                    gap = o.answer(20)
                finally:
                    o.close()
                if gap != 409:
                    raise Fail(f"a piece out of its turn was answered HTTP {gap}, expected 409",
                               "firmware")
    finally:
        if u:
            u.close()
    refused(code)
    st = X.bmc.wait_state(("idle",), 60, patient=True)
    expect_ok(data, code, st)
    return f"{count} pieces of {amount(step)}: 204 for each; written and read back"


def t_stacks(arg):
    """Reports thread stack use (an image with CONFIG_THREAD_ANALYZER and
    the kernel shell). Types on the console."""
    con = X.con
    hit, m = con.run("kernel thread stacks", r"command not found|unused \d+", 5)
    if not hit or "not found" in hit:
        raise Skip("no kernel shell in this image")
    time.sleep(1.5)
    out = []
    for line in con.since(m):
        mm = re.search(r"(\S+)\s+\(real size\s+(\d+)\):\s+unused\s+(\d+)\s+usage\s+(\d+)"
                       r"\s*/\s*(\d+)", line)
        if mm:
            out.append((mm.group(1), int(mm.group(4)), int(mm.group(5))))
    sd = [o for o in out if o[0].startswith("sd")]
    worst = sorted(out, key=lambda o: -o[1] * 100 // max(o[2], 1))[:4]
    return (f"sd threads: {', '.join('%s %d of %d' % o for o in sd) or 'not named'}; "
            f"fullest: {', '.join('%s %d/%d' % o for o in worst)}")


def t_handshakes(arg):
    """New HTTPS connections all through the read-back, handshakes:MIB
    (32): each is a TLS handshake that takes the CPU from the card
    writer."""
    if X.bmc.ctx is None:
        raise Skip("no TLS on this BMC: nothing keeps the sd thread off the CPU")
    data = image(int(arg or 32) * MIB, seed=12)
    stop = threading.Event()
    asked = []

    def asker():
        while not stop.is_set():
            try:
                X.bmc.req("GET", "/sd")         # every one a TLS handshake
                asked.append(1)
            except NETERR:
                time.sleep(0.1)

    askers = [threading.Thread(target=asker, daemon=True) for _ in range(3)]
    u = Upload(len(data))
    try:
        u.send(data, "sending")
        code = u.answer()
    finally:
        u.close()
    refused(code)
    try:
        if code == 204:
            X.status.step("read back under TLS handshakes")
            for th in askers:
                th.start()
        # The handshakes keep the sd thread off the CPU: a tenth of the usual rate
        st = X.bmc.wait_state(("idle",), 120 + len(data) / (64 * 1024), poll=1, patient=True)
    finally:
        stop.set()
    for th in askers:
        if th.ident:
            th.join(30)
    if st["result"] == "failed" and st["error"] == "read failed":
        raise Fail(f"read failed after {len(asked)} requests on new connections: the SD "
                   "driver's race with a TLS handshake, which src/sd.c is to keep out. The "
                   "driver is then out of step with the card until the BMC is reset",
                   "handshake")
    expect_ok(data, code, st, f"after {len(asked)} requests: ")
    if not asked:
        raise Fail("no request was answered while the card was read back", "firmware")
    return (f"{len(data) // MIB} MiB read back through {len(asked)} requests on new "
            "connections")


TESTS = [
    ("probe", t_probe), ("detect", t_detect), ("patterns", t_patterns),
    ("client", t_client), ("interlock", t_interlock), ("big", t_big), ("hold", t_hold),
    ("shell", t_shell), ("sizes", t_sizes), ("loop", t_loop), ("http", t_http),
    ("hoston", t_hoston), ("short", t_short), ("toolarge", t_toolarge),
    ("abort_writing", t_abort_writing), ("abort_verifying", t_abort_verifying),
    ("second", t_second), ("pieces", t_pieces),
    ("stacks", t_stacks),
    ("handshakes", t_handshakes), ("stall", t_stall), ("reboot", t_reboot),
]
# A set is named where a test is. "board" validates a board and is what
# runs when nothing is named: it ends with big, whose image is what
# --check-card compares a card with. "firmware" is the regression of
# src/sd.c, the same on every board. "all" adds the tests that wait out a
# time limit of the BMC's; hold, which only waits, is in no set.
SETS = {
    "board": ("probe", "detect", "patterns", "client", "interlock", "big"),
    "firmware": ("probe", "shell", "sizes", "loop", "http", "interlock", "short", "toolarge",
                 "abort_writing", "abort_verifying", "second", "pieces", "client"),
    "all": ("probe", "detect", "patterns", "shell", "sizes", "loop", "http", "interlock",
            "hoston", "short", "toolarge", "abort_writing", "abort_verifying", "second",
            "pieces", "stacks", "handshakes", "stall", "reboot", "client", "big"),
}
SET_IS = {
    "board": "validates the SD card path of a board; what runs when nothing is named",
    "firmware": "what the service does with requests, the same on every board: for a "
                "change to src/sd.c",
    "all": "every test but hold; hoston powers the host on, reboot resets the BMC",
}
# The tests of what the service does with requests: a failure there that
# nothing else explains is the firmware's
FIRMWARE = ("shell", "sizes", "loop", "http", "hoston", "short", "toolarge", "abort_writing",
            "abort_verifying", "second", "pieces", "stacks", "handshakes", "stall",
            "reboot")
# For the estimate: about the seconds each takes, as the bench of
# docs/sd-nucleo.md took them (detect: a guess, it waits for a person),
# and the jobs it starts, each of which brings the slot's rail up and
# down on an SLT
ABOUT = {"probe": (1, 3), "detect": (30, 3), "patterns": (13, 6), "client": (3, 1),
         "interlock": (2, 1), "big": (102, 1), "hold": (60, 1), "shell": (3, 3),
         "sizes": (4, 10), "loop": (12, 20), "http": (4, 1), "hoston": (2, 1),
         "short": (3, 4), "toolarge": (1, 2), "abort_writing": (2, 1),
         "abort_verifying": (22, 2), "second": (2, 1), "pieces": (3, 1),
         "stacks": (2, 0),
         "handshakes": (102, 1), "stall": (32, 1), "reboot": (17, 3)}
# The tests that write to the card, and the megabytes of card each needs
WRITES = {"patterns": 1, "client": 1, "big": 64, "shell": 1, "sizes": 1, "loop": 1,
          "http": 4, "hoston": 1, "short": 1, "abort_writing": 4, "abort_verifying": 16,
          "second": 1, "pieces": 1, "handshakes": 32, "stall": 1, "reboot": 4}
# The tests that leave the card alone: where only such are named, the look
# does not ask for one
NO_CARD = ("hold",)
# The entries of ADVICE that are findings about the board
BOARD = ("rails", "no-card", "no-answer", "no-data", "card", "read", "write", "verify",
         "pattern", "detect", "stalled")


def megabytes(item):
    """The megabytes of card TEST[:ARG] needs"""
    name, _, arg = item.partition(":")
    if arg and name in ("big", "handshakes", "patterns"):
        return int(arg.split(",")[0])
    return WRITES[name]


# ------------------------------------------------------------ explanations

LEASE = ("The BMC's console ({console}) prints the address of a lease when the BMC gets one: "
         "`New lease`, then `Address: a.b.c.d`.")
BANNER = ("The BMC's console ({console}): a boot banner means it reset. `Rebooting BMC` before "
          "the banner is a reboot the firmware made; nothing before it is a reset from "
          "outside, the button or the supply.")
KEPT = " The lines are in test-sd-console.log."
HOLD = ("`{run}{target} hold` keeps the slot powered and the mux at the BMC for a minute, "
        "the card left alone, and writes nothing")
APART = "each side of U20 by itself: the mux passes nothing without its supply"
GIVEN = "The BMC has given the slot back to the SoC and taken the slot's rail down."
SECTOR0 = ("A card that holds part of an image has zeros in sector 0, which gets its content "
           "last. A write that ends before the BMC has written anything leaves the card as it "
           "was. ")
DRIVER = ("The BMC's console ({console}) has the SD driver's own line before the one of the "
          "card writer.")

# What a failure means and what to check next, by a name that the test or
# the BMC's error picks: "means", then the checks on an Atlantis SLT
# ("slt") and those on the NUCLEO stand-in where they differ ("nucleo",
# and "nucleo_means" where the meaning does), the state things are left in
# ("now") and where the tree says so ("see": a file and a heading in it).
# Written from the hardware reference of the SLT, docs/sd-slt.md and
# docs/sd-nucleo.md, and from nothing else but the console lines of the
# firmware and of Zephyr's SD driver: a check or a meaning whose link to
# the failure those do not state says "(inferred)". No Atlantis board has
# run this yet.
HW = "boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst"
ADVICE = {
    "name": dict(
        means="The name {name} does not resolve to an address.",
        slt=["Give the BMC's address instead. " + LEASE],
        see="docs/sd-slt.md, Before you start"),
    "unreachable": dict(
        means="Nothing answers at {host}: the BMC has no power, is not on the network, or has "
              "another address.",
        slt=["12 V: the LED DS3 (12V Ready) is lit while the board has it, and the BMC and its "
             "Ethernet PHY run whenever it does.",
             "The cable on J20 and the link LEDs there; `ping {host}`.",
             LEASE + " `No PHY found` there means the Ethernet PHY U25 did not answer at the "
             "MDIO address the devicetree gives, and the BMC has no network: Troubleshooting "
             "in docs/board-test-slt.md."],
        nucleo=["The Nucleo's USB power and its Ethernet cable; `ping {host}`.", LEASE],
        see="docs/sd-slt.md, Before you start"),
    "refused": dict(
        means="{host} is there, but nothing listens on port {port}: the BMC is still booting, "
              "or its web server is on another port.",
        slt=["Wait for `BMC boot complete` on the BMC's console and run this again.",
             "A firmware built with CONFIG_APP_HTTPS serves port 443 and one built without it "
             "port 80: the address alone asks 443, then 80, and `http://{name}` asks 80 alone, "
             "which needs --insecure either way."],
        see="docs/sd-slt.md, Before you start"),
    "certificate": dict(
        means="The BMC's certificate is not one the system's CAs, or the CA of --cafile, signed, or "
              "it is not for the name {name}.",
        slt=["A new BMC has a certificate that it made itself: -k takes it unchecked, as the "
             "password then goes to whatever answers at {host}.",
             "A BMC with a certificate from your own CA takes --cafile with that CA's certificate, "
             "and its name, not its address, so that the certificate's name can be checked."],
        see="docs/https-certificates.md, Trusting the certificate"),
    "login": dict(
        means="The BMC answers and does not take the password (HTTP 401). The endpoints of "
              "the card writer need the login of the user admin, as Redfish does.",
        slt=["--password-file F names a file that holds the password; without the option "
             "the test asks for it.",
             "A BMC whose settings were wiped has the default password of its build again: "
             "CONFIG_DEFAULT_ADMIN_PASSWORD in the build's .config, random unless the build "
             "set it."],
        see="docs/sd-slt.md, Before you start"),
    "no-service": dict(
        means="The BMC answers and has no /sd (HTTP 404): its firmware was built without the "
              "card writer, which is there only where the devicetree has an enabled "
              "`wallabmc,sd-slot` node, or without the writer's HTTP endpoints, which "
              "CONFIG_APP_SD_HTTP builds.",
        slt=["Of the Atlantis images that of the SLT, atlantis_slt_mcu, has the writer: the "
             "slot is enabled at the end of boards/atlantis_slt_mcu.overlay."],
        nucleo=["The stand-in's image is the atlantis_slt_mcu one with the two Nucleo "
                "overlays (docs/sd-nucleo.md, section 3)."],
        see="docs/sd-card.md, Boards, devicetree and Kconfig"),
    "redirect": dict(
        means="The BMC answers plain HTTP with a redirect: this firmware serves its "
              "endpoints over HTTPS, and port 80 only sends clients there.",
        slt=["Give the address without http:// in front."],
        see="docs/sd-slt.md, Before you start"),
    "stranger": dict(
        means="What answers at {url} does not answer as a BMC with the card writer does: "
              "GET /sd gave neither the status nor a refusal of the password.",
        slt=["Is {host} the BMC? Its web interface is at the same address."],
        see="docs/sd-card.md, HTTP endpoints"),
    "host-on": dict(
        means="The host is on. The BMC takes the card slot only while the host is off, and "
              "refuses host power on for the length of a job. Where the run had begun, the "
              "host was off at its start: somebody has powered it on since, or the BMC reset "
              "with auto power-on enabled.",
        slt=["Power the host off: `power off` in the BMC's shell, which is on its console "
             "({console}), or ForceOff over Redfish; the BMC logs `System Power State changed "
             "to: OFF`. Then run this again.",
             "A host that is on again after every reset of the BMC has auto power-on enabled: "
             "`config host auto_poweron disable`."],
        now="What the tests before this wrote, if any, is on the card, and the SoC may have "
            "tried to boot from it.",
        see="docs/sd-card.md, What the BMC does during a write"),
    "power-busy": dict(
        means="The BMC did not take the job, and its slot was idle: a host power on or power "
              "off was running in it at that moment, or its boot flash writer had a job, "
              "which holds host power for as long as it lasts: host power has one borrower "
              "at a time. The BMC also turns an upload down so, with HTTP 409, while another "
              "client's upload is on its way to it, where the card writer did not start when "
              "the BMC booted, and after a host power off that did not complete.",
        slt=["Run this again in a few seconds, or once the boot flash writer's job is over: "
             "`nor status` in the BMC's shell says whether it has one, and what it is doing.",
             "If it stays so: the boot log on the BMC's console ({console}) has `SD init "
             "failed` where the writer did not start, a fault of the firmware or its "
             "devicetree.",
             "Or a host power off did not complete, and the BMC takes the host for neither "
             "on nor off. `power off` in its shell, and its console for why."],
        see="docs/sd-card.md, HTTP endpoints"),
    "busy": dict(
        means="The slot has a job that this run did not start: another client is writing the "
              "card (scripts/sd-write.py, a second test, curl), or holds the slot for a "
              "measurement.",
        slt=["A write in progress ends by itself, and so does a hold, after ten minutes at "
             "most: run this again then.",
             "`sd abort` in the BMC's shell stops a job: only if it is yours to stop."],
        see="docs/sd-card.md, HTTP endpoints"),
    "mux": dict(
        means="The BMC could not turn the slot's mux, U20, to itself: something else holds it "
              "(slot mux held), or setting its select lines failed and left them on no route "
              "(slot mux not routed).",
        slt=["`mux SD` in the BMC's shell says where the mux is and who holds it.",
             "The BMC's console ({console}) has `mux SD could not be held: <err>`, after the "
             "select lines' GPIO error where routing failed."],
        see="docs/sd-card.md, HTTP endpoints"),
    "tty": dict(
        means="Nothing of this BMC was seen on {tty}: the BMC logs a request that it turns "
              "down, one was sent, and no such line came there. Or its shell did not answer "
              "a command that was typed there.",
        slt=["The BMC's console is channel C of the USB bridge behind the USB-C port J39 "
             "(115200 8N1), and the header J70.",
             "The board has a second bridge of the same kind behind J71: its ports are not "
             "the BMC's, and one of its lines resets the SoC.",
             "Another program that reads the same port takes part of what the BMC prints: "
             "close it."],
        nucleo=["The BMC's console is the ST-LINK's serial port.",
                "Another program that reads the same port takes part of what the BMC prints: "
                "close it."],
        see="docs/sd-slt.md, The BMC's console and shell"),
    "standin": dict(
        means="The firmware at {host} has no card-detect line for its slot. The slot of an "
              "Atlantis SLT has one, SDIO1_DET on PA9; the image of the NUCLEO stand-in has "
              "it taken out, and other boards never had one.",
        slt=["Is {host} the board you mean? For the stand-in of docs/sd-nucleo.md say "
             "--nucleo."],
        see="docs/sd-nucleo.md, 5. The hardware test"),
    "card-small": dict(
        means="The card is smaller than an image the tests named write.",
        slt=["A card of 64 MiB or more for the validation; `big:N` writes N MiB in place of "
             "64."],
        see="docs/sd-slt.md, Before you start"),
    "rails": dict(
        means="The BMC could not bring up the supply of the slot. Slot S2, its mux U20 and "
              "their pull-ups are on DVDD_3V3, an output of the MPM54304 (U53), which is off "
              "while the host is off. For a job the BMC walks the host's power-on sequence "
              "as far as that regulator with the SoC held in reset: P5V, VCORE_0V8, then the "
              "MPM54304. One of the three steps failed, and the BMC took them all down "
              "again.",
        nucleo_means="The firmware tried to bring up host rails for the slot, and the "
                     "stand-in has none: its breakout is on the Nucleo's 3V3. The image was "
                     "built without nucleo_f756zg_sd.overlay, which takes the rail off the "
                     "slot.",
        slt=["The BMC's console ({console}) names the step: `<ENABLE>: <PG> not good after "
             "1000 ms` where the rail did not come up or its power-good input does not read "
             "high, `<ENABLE>: <PG> still good after 1000 ms` where power good was high "
             "before the enable, then `Power on failed at <ENABLE>, powering off`." + KEPT,
             "They are the first three steps of `power on`, which fails at the same one. "
             "The hardware reference has the power-good input of each in its table of "
             "rails: PWR_GOOD_5V (PG6) for POWER_5V_EN, PG_PH1 (PC7) for VCORE_0V8_EN, "
             "MPM54304_GPIO (PF10) for MPM54304_EN. The bring-up notes beside it, "
             "bringup.rst, say what to measure for the last two, where the LED DS2 can hold PG_PH1 too low for the "
             "MCU to read, and that the jumper J17 must give the VCORE enable to the MCU.",
             "`{run}{target} probe` tries again: each try holds the rails that do come up "
             "for up to a second, long enough to measure."],
        nucleo=["Build the image as docs/sd-nucleo.md, section 3, says: both overlays for "
                "the application."],
        now="Nothing was written in that job. The rails are down and the SoC is in reset.",
        see=HW + ", SoC rails controlled by the MCU"),
    "release": dict(
        means="At the end of a job the BMC could not take a rail of the host down, and a "
              "rail of the slot may still be up. The BMC reports that in place of the job's "
              "own result, so its status does not say how the job itself ended. Until a "
              "power off has worked, the BMC refuses host power on and turns every job down "
              "as if the host were on.",
        slt=["`power off` in the BMC's shell, which is on its console ({console}), or "
             "ForceOff over Redfish: either tries again to take the rails down, and `power "
             "off` prints `power off failed` if it could not. Then run this again.",
             "The BMC's console names the enable that it could not drive: `Could not "
             "deassert <ENABLE>` and an error number, before `S2: slot power not "
             "released`." + KEPT,
             "The hardware reference has every enable of an SLT on a pin of the MCU, in its "
             "table of rails, and driving a pin of the MCU is not expected to fail: this is "
             "then a fault of the firmware or of its devicetree, not of the board "
             "(inferred)."],
        now="A rail of the slot may still be up, until a power off has worked. The BMC's "
            "status does not say what the job did to the card: a write that had ended well "
            "has left the whole image on it, sector 0 included.",
        see="docs/sd-card.md, When a write fails or stalls"),
    "no-card": dict(
        means="With the slot's supply up, the BMC read card detect (SDIO1_DET, PA9) and it "
              "says the slot is empty. The BMC goes no further: the mux is not turned and no "
              "card is tried.",
        slt=["Is a card in slot S2, and pushed home? S1 is the other slot: it is wired "
             "straight to the SoC, and the BMC does not read even its card detect.",
             "The level is an assumption of the firmware: PA9 low means a card "
             "(`sdio1_det` in boards/tenstorrent/common/atlantis_mcu.dtsi, GPIO_ACTIVE_LOW). "
             "Take the card out and run `{run}{target} probe`: if the BMC then says `card "
             "init failed` in place of `no card`, the line reads the other way round on this "
             "board and the node needs GPIO_ACTIVE_HIGH.",
             HOLD + ", and says what the BMC reads on the line: PA9 and DVDD_3V3 can be "
             "measured then, with the card in and out. The pull-up is on DVDD_3V3, so "
             "without that rail the line reads low, card or no card."],
        now="Nothing was written in that job. " + GIVEN,
        see=HW + ", Boot flash and SD muxes"),
    "no-answer": dict(
        means="The BMC powered the slot, turned the mux U20 to itself and tried to "
              "initialise the card, and did not get through: no answer came on the command "
              "line, or the card's configuration, the first data it sends, came wrong, or "
              "the switch to four data lines failed. A slot that is empty where card detect "
              "says otherwise, a card without supply, a mux that did not turn and a break "
              "in CMD or CLK look the same from here.",
        nucleo_means="The firmware tried to initialise the card and did not get through: no "
                     "answer came on the command line, or the card's configuration, the "
                     "first data it sends, came wrong, or the switch to four data lines "
                     "failed.",
        slt=[DRIVER + " `failed to init stm32_sdmmc (ErrorCode 0x4)`: nothing answered on "
             "the command line at all. `failed to configure wide bus operation (ErrorCode "
             "...)`: a card answered, and its configuration, read over D0 at the full "
             "clock, or the switch to four data lines failed." + KEPT,
             "Another card, to rule this one out. A job that stood still for the better "
             "part of a minute before it failed is a card that answered and did not come "
             "out of its initialisation.",
             HOLD + ", with a card or without. Measure then: 3.3 V at the slot (DVDD_3V3), "
             "PE8 (SDIO_MUX_EN) low and PG3 and PG4 (IN1, IN2) high at U20. The jumpers J79 "
             "and J56 strap IN1 and IN2, and the MCU's outputs must override them.",
             "Power off, continuity of CMD (PD2), CLK (PC12) and D0 (PC8), " + APART + ".",
             "With a scope, triggered on PG3 rising while `{run}{target} probe` runs: the "
             "clock on PC12 at the MCU and at the slot, 400 kHz while the card is "
             "identified."],
        nucleo=["docs/sd-nucleo.md, section 4: no card in the socket, or 3V3, GND, CMD, CLK "
                "or D0.",
                DRIVER + " `failed to init stm32_sdmmc (ErrorCode 0x4)`: nothing answered on "
                "the command line at all."],
        now="Nothing was written in that job. " + GIVEN,
        see=HW + ", Boot flash and SD muxes"),
    "no-data": dict(
        means="The card answered on the command line, and the first data the BMC asked "
              "for, the card's configuration, never came. The job stood still, which the "
              "BMC reports as stalled, until its SD controller gave up on the data: after "
              "about three minutes at 24 MHz, six at 12 MHz. That data comes on D0 alone, "
              "at the full clock. This is how the driver's source reads; no board has shown "
              "it.",
        slt=["Power off, continuity of D0 (PC8), " + APART + ".",
             DRIVER + " `failed to configure wide bus operation (ErrorCode 0x8)` is that "
             "time limit." + KEPT,
             "Another card, to rule this one out."],
        nucleo=["docs/sd-nucleo.md, section 1: D0, the lead to CN8 pin 2."],
        now="Nothing was written in that job. " + GIVEN,
        see="docs/sd-slt.md, A job that stands still"),
    "card": dict(
        means="A card answered and the BMC cannot use it: it does not report 512-byte "
              "sectors, or not a size.",
        slt=["Another card: an SD, SDHC or SDXC card. The tree knows of no card that "
             "answers so."],
        now="Nothing was written in that job. " + GIVEN,
        see="docs/sd-card.md, When a write fails or stalls"),
    "read": dict(
        means="The card initialised, which takes the command line, the clock and data line "
              "0, and a read of sectors then failed: the SD driver reported an error for "
              "the transfer, a checksum that did not match on a data line, data that did "
              "not come in time, or a card that stopped answering. Reads use all four data "
              "lines, so where the very first read fails, at a probe, D1, D2 and D3 are the "
              "first to suspect.",
        slt=[DRIVER + " `sd read error` or `sd read block failed`, then `S2: read of N "
             "sectors at M failed`." + KEPT,
             "Power off, continuity and shorts of D1 (PC9), D2 (PC10) and D3 (PC11), " +
             APART + ".",
             "A build with `bus-width = <1>` in `&sdmmc1` uses D0 alone: a card that then "
             "probes and is written, slowly, has its fault on D1 to D3 (inferred).",
             "A read that fails only now and then, or only far into the read-back of a "
             "write, points at the quality of the signals at the 24 MHz of this board's "
             "`sdmmc1` (inferred): `{run}{target} patterns` says whether it depends on the "
             "data, and a build with `clk-div = <2>` in `&sdmmc1`, 12 MHz, whether it "
             "depends on the clock.",
             "Another card, to rule this one out."],
        nucleo=["docs/sd-nucleo.md, section 4: D1 to D3, where the first read fails; "
                "section 2 for leads that are too long.",
                DRIVER + " `sd read error` or `sd read block failed`."],
        now=SECTOR0 + GIVEN,
        see=HW + ", Boot flash and SD muxes"),
    "write": dict(
        means="The card initialised and was read, and a write of sectors then failed: the "
              "SD driver reported an error for the transfer. The card checks every block "
              "it receives against a checksum per data line and refuses one that does not "
              "match; a card that stops answering looks the same.",
        slt=[DRIVER + " `sd write error` or `sd write block failed`, then `S2: write of N "
             "sectors at M failed`." + KEPT,
             "Another card: one that is worn out or write-protected refuses writes too "
             "(inferred).",
             "The signals at the 24 MHz of this board's `sdmmc1` (inferred): "
             "`{run}{target} patterns` says whether it depends on the data, and a build "
             "with `clk-div = <2>` in `&sdmmc1`, 12 MHz, whether it depends on the clock.",
             "3.3 V at the slot while a write runs: writing is when a card draws most "
             "(inferred)."],
        nucleo=["docs/sd-nucleo.md, section 2: the leads, and the card's supply.",
                DRIVER + " `sd write error` or `sd write block failed`."],
        now=SECTOR0 + GIVEN,
        see=HW + ", Boot flash and SD muxes"),
    "verify": dict(
        means="Every write and every read of the read-back went through with no error on "
              "the bus, and what the BMC read back is not what it had received: the CRC-32 "
              "over the read-back differs. The bus checks each block, so this is data the "
              "card did not keep: a card at the end of its life, or one that reports more "
              "capacity than it has (inferred).",
        slt=["Another card.",
             "`{run}{target} patterns big` once more: a fault of the card stays with the "
             "card."],
        now="The BMC has zeroed sector 0, so the card has no partition table. " + GIVEN,
        see="docs/sd-card.md, What the BMC does during a write"),
    "pattern": dict(
        means="Some data patterns were written and read back and others were not. They all "
              "go to the same sectors of the card, so what differs is what the data lines "
              "carry: `zeros` and `ones` hold all four still through a block, `0f` switches "
              "all four together at every clock, `5a` switches every line at every clock "
              "and neighbours against each other, `walking` raises one line at a time, and "
              "`random` is what an image looks like.",
        slt=["Which failed, and how, is in the result line. Patterns that fail the same way "
             "in a second run are the board's; ones that move are marginal signals "
             "(inferred).",
             "With a scope during `{run}{target} patterns`: D0 to D3 (PC8 to PC11) and the "
             "clock (PC12) at the slot, and DVDD_3V3 there, which lines that switch "
             "together load most (inferred).",
             "A build with `clk-div = <2>` in `&sdmmc1`, 12 MHz: patterns that pass there "
             "and fail at 24 MHz are a matter of timing (inferred)."],
        nucleo=["docs/sd-nucleo.md, section 2: shorter leads, the second ground lead, a "
                "series resistor in the clock."],
        now=SECTOR0 + GIVEN,
        see=HW + ", Boot flash and SD muxes"),
    "detect": dict(
        means="Card detect (SDIO1_DET, PA9) did not follow the card. The BMC reads it once "
              "per job, when the slot has its supply: active, it goes on to the card; "
              "inactive, the job ends with `no card`.",
        slt=["Reading the wrong way round: the firmware takes PA9 low for a card "
             "(`sdio1_det` in boards/tenstorrent/common/atlantis_mcu.dtsi, GPIO_ACTIVE_LOW), "
             "which is an assumption. A slot whose switch opens with a card in needs "
             "GPIO_ACTIVE_HIGH there.",
             "Always present: PA9 stays low with the slot empty. The pull-up of the line is "
             "on DVDD_3V3. " + HOLD + ", and says what the BMC reads on the line: take the "
             "card out and put it back with a meter on PA9 and on the rail at the slot.",
             "PA9 is the right slot's line: PA8 is S1's."],
        now="Nothing was written by this test. " + GIVEN,
        see=HW + ", Boot flash and SD muxes"),
    "stalled": dict(
        means="A job stood still: the BMC reports one stalled when it has not moved for "
              "15 s, and the test then waited {stall} s for it to end by itself. A job that "
              "waits for data does end, as a failed init, read or write, when the BMC's SD "
              "controller gives up on the data: after about three minutes at 24 MHz, six at "
              "12 MHz. One that is still there waits for the card after a transfer, where "
              "the SD driver has no time limit: the card stopped answering then. It was "
              "pulled out, lost its supply, or a signal to it failed. The BMC still holds "
              "the slot: host power on is refused, and on an SLT the slot's rail stays up.",
        slt=["Only a reset of the BMC ends it ({reset}). It takes the rails down and gives "
             "the slot back to the SoC.",
             "Then `{run}{target} probe`: a card that answers again was not the cause by "
             "itself.",
             "The BMC's console ({console}) from the minute before, for the SD driver's "
             "errors." + KEPT + " A rail that dropped leaves no line there: the BMC reads "
             "the power-good inputs only while it brings the rails up. " + HOLD + ", to "
             "measure DVDD_3V3 at the slot."],
        nucleo=["Only a reset of the BMC ends it ({reset}).",
                "docs/sd-nucleo.md, section 2: a card pushed into a live socket, the "
                "leads."],
        now="Until the reset the BMC holds the slot. " + SECTOR0.rstrip(),
        see="docs/sd-slt.md, If a job is stuck"),
    "interlock": dict(
        means="The BMC did not refuse a host power operation while it held the card slot: "
              "a power on, which puts a running SoC beside a mux that is turned to the "
              "BMC, or a power off, which takes the slot's rail away under the job. Where "
              "the host had come on, the test asked for a power off at once. Both refusals "
              "are the firmware's, src/power.c: this is a fault of the firmware, not of the "
              "board.",
        slt=["`power state` in the BMC's shell, and `power off` if the host is on.",
             "Do not write a card on this firmware until it is understood: "
             "scripts/run_qemu_ci.py checks both refusals on QEMU."],
        see="docs/sd-card.md, What the BMC does during a write"),
    "handshake": dict(
        means="A read of the card failed while new HTTPS connections were being made. That "
              "is a known race in Zephyr's STM32 SD driver, which starts a read with the "
              "card's interrupt on: a TLS handshake that takes the CPU at that moment lets "
              "the interrupt handler finish the read behind the driver's back. "
              "sd_card_read() in src/sd.c is there to keep it out, and did not.",
        slt=["Reset the BMC before anything else ({reset}): until then the driver is out of "
             "step with the card and every job fails.",
             "A fault of the firmware, not of the board: docs/sd-nucleo.md, section 6, has "
             "what was measured."],
        now=SECTOR0.rstrip(),
        see="docs/sd-nucleo.md, 6. What it measured"),
    "upload": dict(
        means="The image did not reach the BMC whole: the connection it was uploaded on "
              "ended before the image did, brought nothing more for a minute, or brought "
              "other bytes than were sent, which the CRC-32 the BMC works out over what it "
              "receives shows. The BMC's web server closes a connection that is silent for "
              "30 s. That is the network between this computer and the BMC, or the BMC's "
              "network stack: the card has no part in it.",
        slt=["`ping {host}` while a write runs, and the BMC's console ({console}) for "
             "`Failed to obtain RX buffer`, which is its Ethernet driver dropping frames." +
             KEPT,
             "Whatever else talks to the BMC at the same time: its web server has one "
             "thread, and an upload shares it with every browser and script."],
        now=SECTOR0 + GIVEN,
        see="docs/sd-card.md, When a write fails or stalls"),
    "slow": dict(
        means="The BMC gave the upload up (HTTP 500) because the card did not take the "
              "data the BMC had for it within 5 s: the BMC's web server serves nobody else "
              "while it waits for the card, so it does not wait for longer. Nothing else "
              "failed, and the job ended only because its image stopped coming. The card "
              "took seconds to initialise, or stopped for seconds in the middle of a "
              "write, as cards do that are worn or are tidying up (inferred).",
        slt=["`{run}{target} probe` says how long a probe takes: several seconds for one "
             "is a card that is slow to initialise.",
             "Run the test again: a pause that does not come back was the card's own "
             "business.",
             "Another card, where it comes back."],
        now=SECTOR0 + GIVEN,
        see="docs/sd-card.md, When a write fails or stalls"),
    "reset": dict(
        means="The BMC reset during the test, which no part of the test asked for: its "
              "console shows a boot banner, or its status shows no job where one was "
              "running.",
        slt=[BANNER + " `Halting system!` and no banner is a BMC that stopped on a fatal "
             "error and stays so until it is reset." + KEPT,
             "A reset from outside during a job: the supply. Each job on an SLT switches "
             "P5V, VCORE and the MPM54304 on, and a 12 V supply that sags under them resets "
             "the BMC with everything else (inferred)."],
        nucleo=[BANNER + KEPT,
                "docs/sd-nucleo.md, section 2, rule 2: a card pushed into the live socket "
                "can reset the MCU."],
        now=SECTOR0 + "A reset of the BMC takes the rails down and gives the slot back to "
            "the SoC.",
        see="docs/sd-slt.md, When a test fails"),
    "gone": dict(
        means="The BMC stopped answering over the network in the middle of the run.",
        slt=["`ping {host}`; the link LEDs at J20; the LED DS3 for 12 V.",
             BANNER + KEPT,
             "A BMC that still pings and takes no HTTPS connection: its web server has no "
             "connection left, or no memory for another TLS session, as when browsers hold "
             "them. Close them and run this again.",
             "A BMC that answers neither the network nor its console: a card that stops "
             "answering in the middle of a read can keep the BMC from doing anything else "
             "(inferred from src/sd.c). The slot's rail then stays up: press the button B3."],
        nucleo=["`ping {host}`; the Nucleo's USB power.", BANNER + KEPT],
        now="Not known: the BMC does not say. If a job was running, the BMC may still hold "
            "the slot.",
        see="docs/sd-slt.md, When a test fails"),
    "aborted": dict(
        means="The job ended `aborted` and this test had not asked for that: somebody else "
              "did, with `sd abort` in the BMC's shell.",
        slt=["Another test, or somebody at the BMC's console: stop it and run this again."],
        now=SECTOR0 + GIVEN,
        see="docs/sd-card.md, Writing an image"),
    "client": dict(
        means="scripts/sd-write.py, the tool an image is written with, failed, and the BMC "
              "reports no failed job of its own: its message is in the result line.",
        slt=["Run it by hand as README.md, \"Writing an SD card\", says, with an image of "
             "your own.",
             "Where the test's own uploads work and the tool's does not, the tool and the "
             "firmware disagree: a fault of one of them, not of the board."],
        see="docs/sd-card.md, Writing an image"),
    "firmware": dict(
        means="The BMC did not answer a request as src/sd.c and src/sd_http.c answer it, and "
              "nothing it said explains that otherwise: the firmware and the test disagree.",
        slt=["Do the firmware and this test come from the same tree? The test is written "
             "for the firmware beside it.",
             "`{run}{target} firmware` goes through what the service does with requests; "
             "the log has what the BMC answered here."],
        see="docs/sd-slt.md, Other ways to run the test"),
    "log": dict(
        means="No explanation fits what happened.",
        slt=["The log has every line of the run, and what the BMC printed is beside it, in "
             "test-sd-console.log."],
        see="docs/sd-slt.md, The log"),
    "testbuild": dict(
        means="sd hold is a command of the board validation build, CONFIG_APP_BOARD_TEST, "
              "and this image has no such command.",
        slt=["Build the BMC as the board's test variant, atlantis_slt_mcu/stm32f746xx/test, "
             "and flash that for the hold. The other steps run on either build."],
        see="docs/board-test.md, The test build"),
    "no-image": dict(
        means="The card does not start with the header of an image that names itself, which "
              "the tests `client` and `big` write, and the write check of board-test.py, "
              "however the data lines are swapped. Another "
              "test wrote the card last, the write did not end well (the card then has zeros "
              "in sector 0, or is as it was if the BMC had written nothing), something else "
              "has written the card since, or its first sector does not read as it was "
              "written.",
        slt=["Run `{run}{target} big` on the board, then compare again.",
             "First bytes that are neither zeros nor the header: is this the card, and the "
             "whole card, not a partition of it (/dev/sdX, not /dev/sdX1)?"],
        see="docs/sd-slt.md, Step 4: read the card in another reader"),
    "swapped": dict(
        means="The card holds the image with the bits of every half byte in another order: "
              "data lines are swapped between the BMC and the slot. A byte crosses the "
              "four data lines as two groups of four bits, bit 3 of a group on D3 and bit 0 "
              "on D0. The BMC reads back through the same swapped lines, so its own check "
              "passes, and any other reader sees other data than the BMC wrote. The SoC "
              "does too where the lines are swapped between the MCU and U20; where it is between "
              "U20 and the slot, the SoC reads what the BMC wrote and misreads a card "
              "written anywhere else.",
        slt=["The data lines D1 to D3 from the MCU (PC9, PC10, PC11) to U20 and from U20 to "
             "slot S2: the result line says which line of the BMC reaches which of the "
             "card."],
        nucleo=["The leads on CN8: docs/sd-nucleo.md, section 1."],
        see="docs/sd-slt.md, Step 4: read the card in another reader"),
    "card-differs": dict(
        means="The card starts with the header of the test's image and does not hold all of "
              "the image: bytes differ from what the BMC wrote, although the BMC's own "
              "read-back matched, block by block and line by line. So the difference is "
              "not the board's: this reader returns other bytes than the card holds, or the "
              "card has changed since, by itself or because something wrote to it.",
        slt=["Read the card again, in another reader if there is one: a reader or a card "
             "that returns other bytes each time is its own fault.",
             "Was the card written to since the test, by a computer that mounted it?",
             "A copy that ends early is a copy that was cut short, or of a partition and "
             "not of the whole card."],
        see="docs/sd-slt.md, Step 4: read the card in another reader"),
}


def explain(key, logged=(), again=None, start=False):
    """Under a failure: what the BMC's console logged, then the entry of
    ADVICE. again: the test under which this run has printed that entry
    already. start: nothing has been written yet, so there is no state to
    speak of."""
    nucleo = getattr(X, "nucleo", False)
    v = dict(name=X.name, host=X.host, port=X.port, url=X.url, target=X.target,
             tty=X.tty or "DEV",
             stall=f"{getattr(X, 'stall_wait', 400):.0f}",
             reset="`bmc reboot` in its shell, or " +
                   ("the black reset button" if nucleo else "the button B3"),
             console="the ST-LINK's serial port" if nucleo
                     else "channel C of the USB bridge behind the USB-C port J39, 115200 8N1",
             run="scripts/bringup/test-sd.py " + ("--nucleo " if nucleo else "") +
                 tls_words() + f"--tty {X.tty or 'DEV'} ")
    # Without their times, so that a line that repeats counts once; the
    # first is the nearest to the cause
    lines = list(dict.fromkeys(re.sub(r"^\[[\d:.,]+\] ", "", line) for line in logged))
    for line in lines[:2] + lines[2:][-2:]:
        tell("     Its console: ", line, 9)
    a = ADVICE[key]
    if again:
        say(f"     What it means ({key}): as under {again}, above.")
        return
    tell(f"     What it means ({key}): ",
         ((nucleo and a.get("nucleo_means")) or a["means"]).format(**v), 9)
    say("     What to check:")
    for check in (nucleo and a.get("nucleo")) or a["slt"]:
        tell("       - ", check.format(**v), 9)
    now = a.get("now", "")
    if nucleo:
        # The stand-in has no mux, no SoC and no rail for the slot
        now = now.replace(GIVEN, "").replace("The rails are down and the SoC is in reset.", "")
        now = now.replace(" to the SoC", "").strip()
    if now and not start:
        tell("     Now: ", now.format(**v), 9)
    file, _, heading = a["see"].partition(", ")
    say(f"     See: {file}, \"{heading}\"")


# ------------------------------------------------------- the card, by itself

def table_for(perm):
    """The 256 bytes that put, in each half of a byte, bit perm[i] where
    bit i is"""
    def half(x):
        return sum(((x >> perm[i]) & 1) << i for i in range(4))
    return bytes(half(b >> 4) << 4 | half(b & 15) for b in range(256))


def check_card(path):
    """--check-card: compare a card, or a copy of one, with the image that
    names itself in its first sector: one that signed() made, or one that
    the BMC's sd fill made as named. Returns the exit status."""
    X.name = X.host = X.target = "BMC"
    X.url, X.port = "https://BMC", 443
    X.status = Status()
    X.results = open(os.devnull, "w")

    def fail(text, key):
        tell("FAIL card  ", text, 11)
        explain(key, start=True)
        return 1

    try:
        f = open(path, "rb")
    except OSError as e:
        print(f"test-sd: {path}: {e.strerror}" +
              (". A card is read as root: sudo, or `sudo dd if=DEV of=card.img bs=1M "
               "count=N` and then the copy" if isinstance(e, PermissionError) else ""),
              file=sys.stderr)
        return 2
    with f:
        first = f.read(SECTOR)
        back = magic = None
        for perm in itertools.permutations(range(4)):
            magic = next((m for m in (MAGIC, FILL_MAGIC) if first.translate(table_for(perm)).startswith(m)), None)
            if magic:
                back = perm
                break
        if back is None:
            return fail(f"{path} does not start with the header of a test image; its first "
                        f"16 bytes are {first[:16].hex(' ')}", "no-image")
        undo = table_for(back)
        head = first.translate(undo)
        m = re.match(rb"size=(\d+) seed=(\d+)\n", head[len(magic):])
        if not m or head[len(magic) + m.end():].strip(b"\0"):
            return fail(f"{path} starts with the header of a test image and the rest of its "
                        "first sector is not as the test writes it", "card-differs")
        size, seed = int(m.group(1)), int(m.group(2))
        filled = magic == FILL_MAGIC
        want = fill_header(size, seed) if filled else header(size, seed)
        bad = 0             # bytes that differ
        where = None        # the offset of the first
        lines = [0] * 4     # bits that differ, by data line
        off = 0
        short = False
        while off < size:
            n = min(MIB, size - off)
            got = (first + f.read(n - SECTOR) if off == 0 else f.read(n)).translate(undo)
            if len(got) < n:
                short = True
                break
            exp = test_data("random", size, seed, off, n) if filled else body(seed, off, n)
            if off == 0:
                exp = want + exp[SECTOR:]
            if got != exp:
                for i in range(n):
                    x = got[i] ^ exp[i]
                    if x:
                        bad += 1
                        if where is None:
                            where = off + i
                        for bit in range(8):
                            if x >> bit & 1:
                                lines[bit % 4] += 1
            off += n
    what = f"an image of {size} bytes ({amount(size)}), seed {seed}"
    if short:
        return fail(f"{path} names {what} and ends after {off + len(got)} bytes: a copy "
                    "that was cut short, or not the whole card", "card-differs")
    if bad:
        only = [f"D{i}" for i in range(4) if lines[i]]
        return fail(f"{path} names {what}, and {bad} of its bytes differ, the first at "
                    f"offset {where} (sector {where // SECTOR}); bits that differ, by data "
                    f"line: {', '.join(f'D{i} {lines[i]}' for i in range(4))}" +
                    (f": only {only[0]}" if len(only) == 1 else ""), "card-differs")
    if back != (0, 1, 2, 3):
        # The image's bit i is the card's bit back[i]: what the BMC sent
        # on its line i went to the card's line back[i]
        moved = ", ".join(f"the BMC's D{i} reaches the card's D{back[i]}"
                          for i in range(4) if back[i] != i)
        return fail(f"{path} holds {what}, with data lines swapped: {moved}", "swapped")
    tell("PASS card  ", f"{path} holds {what}, as the BMC {'made' if filled else 'was sent'} it: what the "
         "BMC wrote reads the same in this reader", 11)
    return 0


# ----------------------------------------------------------------- the run

def first_look(told, names):
    """Before anything is written: is the BMC there with the card writer,
    the host off, the slot free, and does a card answer. Adds to told what
    was found. Raises Setup where the run is not ready to start and Fail
    where the card path does not work."""
    try:
        code, out = X.bmc.req("GET", "/sd")
    except ssl.SSLCertVerificationError as e:
        raise Setup("certificate", f"{X.name} answers on port {X.port} with a certificate that does "
                    f"not verify: {e.verify_message}") from None
    except NETERR as e:
        refused = isinstance(e, ConnectionRefusedError)
        raise Setup("refused" if refused else "unreachable",
                    f"no connection to {X.host} port {X.port}: "
                    f"{getattr(e, 'strerror', None) or e}") from None
    if code == 401:
        raise Setup("login", f"{X.host} answers and refuses the password: HTTP 401")
    if code == 404:
        raise Setup("no-service", f"{X.host} answers and has no /sd: HTTP 404")
    if code in (301, 302, 303, 307, 308):
        raise Setup("redirect", f"{X.host} answers on port {X.port} with a redirect: "
                    f"HTTP {code}")
    try:
        st = json.loads(out) if code == 200 else None
        slot = st["slot"]
        st["state"], st["stalled"], st["host_off"]
    except (ValueError, KeyError, TypeError):
        raise Setup("stranger", f"GET /sd at {X.url} answered HTTP {code} and no status of "
                    "the card writer") from None
    told.append(f"{X.host} answers on port {X.port} and takes the password")
    # Is the console this BMC's: it logs a request that it turns down, and
    # this one it turns down before anything is written
    mark = X.con.mark()
    u = Upload(SECTOR, writes=False, piece=f"bytes 0-{SECTOR - 1}")
    try:
        code = u.answer(20)
    finally:
        u.close()
    if not X.con.wait(r"SD write: bad content-range", 5, mark):
        if code == 409:
            # The web server turned it away itself: another client's upload has
            # the resource, and the card writer saw and logged nothing
            raise Setup("busy", "another client is uploading an image to this BMC: the "
                        "request that shows whose console this is was answered HTTP 409")
        raise Setup("tty", f"the console on {X.tty} shows nothing of this BMC")
    told.append(f"the console on {X.tty} is this BMC's")
    # What the BMC logs from here on is not of the look's own making
    X.looked = X.con.mark()
    version = ""
    try:
        code, out = X.bmc.req("GET", "/redfish/v1/Managers/bmc")
        if code == 200:
            version = f"firmware {json.loads(out).get('FirmwareVersion')}, "
        # Auto power-on: every reset of the BMC then powers the host on
        code, out = X.bmc.req("GET", "/redfish/v1/Systems/system")
        X.auto_on = code == 200 and json.loads(out).get("PowerRestorePolicy") == "AlwaysOn"
    except NETERR:
        pass
    began = time.monotonic()
    waited = 0
    while st["state"] != "idle":
        if st["stalled"]:
            # Left by an earlier run: it may still end by itself
            try:
                X.bmc.stalled(st)
            except Fail as e:
                raise Setup("stalled", f"a job was left in the BMC: {e}") from None
            time.sleep(3)
            waited = time.monotonic() - began
            st = X.bmc.status()
            continue
        if time.monotonic() - began > 75:
            raise Setup("busy", f"the slot was {st['state']} for 75 s: somebody else's job")
        # Somebody else's job: a short one is over soon
        X.status.step(f"the slot is {st['state']}: waiting up to 75 s for it to be free")
        time.sleep(3)
        waited = time.monotonic() - began
        st = X.bmc.status()
    if not st["host_off"]:
        raise Setup("host-on", "the BMC says the host is not off")
    told.append(f"{version}slot {slot}: idle, the host is off" +
                (f" (the slot was busy for the first {waited:.0f} s)" if waited else ""))
    if all(item.partition(":")[0] in NO_CARD for item in names):
        told.append(f"no card is asked for: {' '.join(names)} leaves it alone")
        return None
    X.status.step("probing the card")
    for tries in range(5):
        why = X.bmc.probe()
        if why != "host power operation in progress":
            break
        time.sleep(2)
    if why == "host power operation in progress":
        raise Setup("power-busy", f"the BMC did not take a probe in five tries: {why}")
    if why is not None:
        raise Setup(TURNED_DOWN.get(why, "firmware"), f"the BMC did not take a probe: {why}")
    st = X.bmc.wait_state(("idle",), 40, patient=True)
    if st["result"] != "ok":
        if st["error"] == "slot power failed" and X.nucleo:
            raise Setup("rails", f"the BMC says: {st['error']}")
        raise job_failed(st)
    if not X.nucleo and st["card_detect"] == "":
        raise Setup("standin", "this firmware has no card detect for its slot, as the image "
                    "of the stand-in")
    told.append(f"a card answers: {st['card_size']} bytes ({amount(st['card_size'])})" +
                {"present": "; card detect says present",
                 "": "; this image has no card detect"}.get(st["card_detect"], ""))
    need = max([megabytes(item) for item in names if item.partition(":")[0] in WRITES] or [0])
    if st["card_size"] < need * MIB:
        raise Setup("card-small", f"the card has {amount(st['card_size'])} and the tests "
                    f"named write up to {need} MiB")
    return st


def settle():
    """After a test: the slot must be idle again. Returns the entry of
    ADVICE and the words for what stops the run, or None, and the status
    of the slot once it is idle."""
    try:
        for attempt in range(3):        # one lost request is not a BMC that is gone
            try:
                st = X.bmc.status()
                break
            except NETERR + (Fail,):
                if attempt == 2:
                    raise
                time.sleep(2)
        if st["state"] == "idle":
            return None, st
        if not st["stalled"]:
            X.bmc.abort()
        # A job that stands still is waited for as long as it may still end
        return None, X.bmc.wait_state(("idle",), 100, poll=1)
    except Fail as e:
        # advice False, a console that was lost, stays False: no entry is printed
        return ("firmware" if e.advice is None else e.advice,
                f"the slot did not come back to idle: {e}"), None
    except NETERR as e:
        return ("gone", f"the BMC no longer answers: {getattr(e, 'strerror', None) or e}"), None


def list_tests():
    for name, fn in TESTS:
        text = textwrap.wrap(" ".join(fn.__doc__.split()), 80)
        print(f"{name:<17}{text[0]}")
        for line in text[1:]:
            print(f"{'':<17}{line}")
    print("\nThe sets, named where a test is:")
    for name, tests in SETS.items():
        text = textwrap.wrap(" ".join(tests), 80)
        print(f"{name:<17}{text[0]}")
        for line in text[1:] + textwrap.wrap(SET_IS[name], 80):
            print(f"{'':<17}{line}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("bmc", nargs="?", metavar="BMC",
                    help="host name or address of the BMC; https, or http when only\n"
                         "port 80 answers, which needs --insecure")
    ap.add_argument("tests", nargs="*", metavar="TEST[:ARG]",
                    help="tests and sets to run in place of the set board")
    ap.add_argument("--list", action="store_true", help="name the tests and the sets, and exit")
    ap.add_argument("--explain", action="store_true",
                    help="print what the test says under each kind of failure\n"
                         "(or under those named where the BMC goes), and exit")
    ap.add_argument("--check-card", metavar="DEV",
                    help="compare a card in this computer's reader, or a copy of\n"
                         "one, with the image the test wrote last, and exit")
    ap.add_argument("--nucleo", action="store_true",
                    help="the board is the NUCLEO-F756ZG stand-in of\n"
                         "docs/sd-nucleo.md: no card detect and no rail are\n"
                         "expected and what to check is worded for its wiring")
    ap.add_argument("-k", "--insecure", action="store_true",
                    help="reach the BMC insecurely: over http, the password in the\n"
                         "clear, or over https without checking its certificate")
    ap.add_argument("--cafile", metavar="PEM",
                    help="the CA certificate to check the BMC's against, in place\n"
                         "of the system's")
    ap.add_argument("--yes", action="store_true",
                    help="do not ask before the card is overwritten, and skip\n"
                         "what needs somebody at the board")
    ap.add_argument("--password-file", metavar="F",
                    help="file with the admin password; without it, asked for")
    ap.add_argument("--tty", metavar="DEV",
                    help="the BMC's serial console: the shell's sd commands are\n"
                         "typed there, and what the BMC prints is read")
    ap.add_argument("--stall-wait", type=float, default=400, metavar="S",
                    help="seconds to wait for a job that the BMC reports stalled to\n"
                         "end by itself (400: the SD controller gives up on data\n"
                         "that does not come after 179 s at 24 MHz, 358 s at 12)")
    ap.add_argument("--log-dir", metavar="DIR",
                    help="keep test-sd-results.log and test-sd-console.log there,\n"
                         "appended to; without it, in a new temporary directory")
    a = ap.parse_intermixed_args()

    X.nucleo = a.nucleo
    X.yes = a.yes
    X.tty = a.tty
    X.stall_wait = a.stall_wait
    X.con = None
    table = dict(TESTS)
    if a.list:
        list_tests()
        return 0
    if a.check_card:
        if a.bmc or a.tests:
            ap.error("--check-card reads a card in this computer and takes no BMC")
        return check_card(a.check_card)
    if a.explain:
        # What follows the option names explanations, not a BMC and tests
        names = ([a.bmc] if a.bmc else []) + a.tests
        for name in names:
            if name not in ADVICE:
                ap.error(f"{name}: no such explanation, there are: {' '.join(ADVICE)}")
        X.name = X.host = X.target = "BMC"
        X.url, X.port = "https://BMC", 443
        X.status = Status()
        X.results = open(os.devnull, "w")
        for key in names or ADVICE:
            explain(key)
            print()
        return 0
    if not a.bmc or a.bmc in table or a.bmc in SETS:
        ap.error("the BMC's address is missing: test-sd.py --tty DEV ADDRESS validates the "
                 "board there, --help says more")
    todo = []
    for item in a.tests or ["board"]:
        name, _, arg = item.partition(":")
        if item in SETS:
            have = [test.partition(":")[0] for test in todo]
            todo += [test for test in SETS[item] if test not in have]
            continue
        if name not in table:
            ap.error(f"{item}: unknown test, --list names them and the sets")
        if arg:
            try:
                if name not in ("probe", "patterns", "big", "hold", "loop", "handshakes",
                                "pieces") or \
                        any(float(part) < 0 for part in arg.split(",")) or \
                        int(arg.split(",")[0]) < 1 or \
                        arg.count(",") > (1 if name == "big" else 0):
                    raise ValueError
            except ValueError:
                ap.error(f"{item}: {name} takes " +
                         ("a number, as --list says" if name in
                          ("probe", "patterns", "big", "hold", "loop", "handshakes", "pieces")
                          else "no argument"))
        if arg and name in todo:
            # After a set: the argument for the set's own run of that test
            todo[todo.index(name)] = item
        else:
            todo.append(item)
    names = [item.partition(":")[0] for item in todo]
    X.target = a.bmc
    X.url = (a.bmc if "://" in a.bmc else "https://" + a.bmc).rstrip("/")
    try:
        u = urllib.parse.urlsplit(X.url)
        X.name = X.host = u.hostname
        X.port = u.port or (443 if u.scheme == "https" else 80)
        if u.scheme not in ("http", "https") or not u.hostname or u.path.strip("/"):
            raise ValueError
    except ValueError:
        ap.error(f"{a.bmc}: a host name or an address, with http:// in front, and --insecure, for a BMC "
                 "without HTTPS and :PORT behind for another port")
    if "://" not in a.bmc and u.port is None:
        try:
            u = urllib.parse.urlsplit(f"{probe_scheme(u.hostname, a.insecure)}://{a.bmc}")
        except ValueError as e:
            ap.error(str(e))
        X.url = u.geturl().rstrip("/")
        X.port = 443 if u.scheme == "https" else 80
    if u.scheme == "http" and not a.insecure:
        ap.error(f"{a.bmc}: http:// sends the admin password in the clear: "
                 "give --insecure if that is meant")
    X.insecure = a.insecure
    X.cafile = a.cafile
    if not a.tty:
        ap.error("the BMC's serial console is missing: a probe, a hold and an abort are "
                 "typed there, --tty DEV names it")

    try:
        if a.log_dir:
            os.makedirs(a.log_dir, exist_ok=True)
        X.log_dir = a.log_dir or tempfile.mkdtemp(prefix=time.strftime("test-sd-%Y%m%d-%H%M%S-"))
        X.results = open(os.path.join(X.log_dir, "test-sd-results.log"), "a")
    except OSError as e:
        # Nothing was tried: not the status of a failed test
        print(f"=== NOT READY: the log directory {e.filename}: {e.strerror}")
        return 3
    X.status = Status()
    X.where = "the socket" if X.nucleo else "slot S2"
    X.keys = []             # (test, entry of ADVICE) for each explanation given
    X.dirty = False         # the test in progress may have written to the card
    X.wrote = []            # the tests of which that is so
    X.card = None           # the image that names itself and was written last
    X.reboots = False       # the test in progress resets the BMC itself
    X.auto_on = False       # the BMC powers the host on whenever it boots
    tell("=== ", f"{time.strftime('%F %T')} test-sd {a.bmc}, the SD card path of "
         f"{'the NUCLEO-F756ZG stand-in' if a.nucleo else 'an Atlantis SLT board'}: "
         f"{' '.join(todo)}")
    say(f"    Log: {os.path.join(X.log_dir, 'test-sd-results.log')}")
    began = time.monotonic()
    done = []       # (verdict, test), in the order they ended

    def not_ready(e):
        X.status.end()
        tell("=== NOT READY: ", str(e))
        if e.advice:
            explain(e.advice, start=True)
        return finish(done, todo, began, None, ready=False)

    # The password, then a look that writes nothing
    try:
        if a.password_file:
            with open(a.password_file) as f:
                X.password = f.read().rstrip("\r\n")
        elif sys.stdin.isatty():
            X.password = getpass.getpass(f"Admin password of the BMC at {X.host}: ")
        else:
            return not_ready(Setup("login", "no password: --password-file F names a file "
                                   "that holds it, and there is no terminal to ask on"))
    except OSError as e:
        return not_ready(Setup(None, f"the password file {e.filename}: {e.strerror}"))
    except (EOFError, KeyboardInterrupt):
        print()
        done.append(("STOP", "question"))
        return finish(done, todo, began, None)
    told = []
    say("First, a look that writes nothing:")
    mark = 0
    try:
        try:
            # Once: every BMC may answer to the same name, and a lease can change
            X.host = socket.gethostbyname(X.name)
        except (OSError, UnicodeError) as e:
            raise Setup("name", f"{X.name}: {getattr(e, 'strerror', None) or e}") from None
        if X.host != X.name:
            told.append(f"{X.name} is {X.host}")
        X.bmc = Bmc(X.url, X.host, X.password, X.name, X.insecure, X.cafile)
        try:
            X.con = Console(X.tty, os.path.join(X.log_dir, "test-sd-console.log"))
        except ImportError:
            raise Setup(None, "the console needs pyserial: pip install pyserial") from None
        except OSError as e:
            raise Setup(None, f"the console {X.tty}: {e.strerror or e}") from None
        mark = X.con.mark()
        X.status.begin("look", f"asking {X.host}")
        try:
            first_look(told, todo)
        finally:
            X.status.end()
            for line in told:
                tell("  ok    ", line)
        if X.auto_on:
            tell("  note  ", "auto power-on is enabled: whenever the BMC is reset it powers "
                 "the host on, against a card that holds test data. `config host "
                 "auto_poweron disable` in its shell turns that off")
        if X.nucleo and "detect" in names and "card detect says present" in told[-1]:
            tell("  note  ", "this image has a card-detect line, which the stand-in's has not: "
                 "is this an Atlantis board?")
    except Setup as e:
        return not_ready(e)
    except Fail as e:
        if e.advice is False and X.con and X.con.lost:
            # Not the board's and not the BMC's: the run has lost its console
            return not_ready(Setup("tty", str(e)))
        X.status.end()
        detail, key = str(e), e.advice or "log"
        if X.con and X.con.count(BOOT, mark):
            detail += "; the BMC reset during the look, says its console"
            key = "reset"
        tell(f"FAIL {'look':<16} {time.monotonic() - began:6.1f} s  ", detail, 32)
        explain(key, logged=console_errors(getattr(X, "looked", mark)), start=True)
        done.append(("FAIL", "look"))
        X.keys.append(("look", key))
        return finish(done, todo, began, "the first look failed")
    except NETERR as e:
        return not_ready(Setup("gone", "the BMC answered the look and then stopped: "
                               f"{getattr(e, 'strerror', None) or e}"))
    except KeyboardInterrupt:
        X.status.end()
        done.append(("STOP", "look"))
        return finish(done, todo, began, None)

    # What will be overwritten, and the question
    writes = [item for item in todo if item.partition(":")[0] in WRITES]
    # A hold lasts as long as it is asked to
    seconds = sum(int(arg) if name == "hold" and arg else ABOUT[name][0]
                  for name, _, arg in (item.partition(":") for item in todo))
    jobs = sum(ABOUT[n][1] for n in names)
    tell("To run: ", f"{' '.join(todo)}. About "
         f"{'a minute' if seconds < 90 else f'{round(seconds / 60)} minutes'}" +
         (", the big image aside"
          if any(":" in item and not item.startswith("hold:") for item in todo) else "") +
         ", going by what a card on the stand-in took: no Atlantis board has been "
         "timed.")
    if not X.nucleo:
        tell("", f"Each job brings up P5V, VCORE_0V8 and the MPM54304 with the SoC held in "
             f"reset, and takes them down again: about {jobs} "
             f"time{'' if jobs == 1 else 's'} in this run, for as long as the job lasts.")
    if "hoston" in names:
        say("hoston POWERS THE HOST ON, and off again.")
    if "reboot" in names:
        say("reboot RESETS THE BMC.")
    if writes:
        tell("", f"EVERYTHING ON THE CARD IN {X.where.upper()} WILL BE OVERWRITTEN with test "
             "data. Nothing puts back what it held.")
        say("Host power on is refused while a job runs.")
        if not a.yes:
            if not sys.stdin.isatty():
                return not_ready(Setup(None, "this run overwrites the card and there is no "
                                       "terminal to ask on: say --yes"))
            try:
                answer = input(f"Overwrite the card in {X.where} of the board at {X.host}? "
                               "Type yes to go on: ")
            except EOFError:
                print()
                answer = ""
            except KeyboardInterrupt:
                print()
                done.append(("STOP", "question"))
                return finish(done, todo, began, None)
            if answer.strip().lower() != "yes":
                return not_ready(Setup(None, "not answered with yes"))
        say("Asked, and answered with yes." if not a.yes else "Not asked: --yes.", show=False)

    stopped = None
    explained = {}      # entries of ADVICE already printed, and under which test
    for i, item in enumerate(todo):
        name, _, arg = item.partition(":")
        if X.con and (X.con.lost or not X.con.th.is_alive()):
            stopped = X.con.lost or "the console's reader stopped"
            break
        mark = 0
        if X.con:
            X.con.note("TEST " + item)
            mark = X.con.mark()
        X.dirty = X.reboots = False
        X.bmc.stall = None
        before = X.card
        advice = after = verdict = detail = None
        logged = []
        t0 = time.monotonic()
        try:
            X.status.begin(name, "starting")
            try:
                detail = table[name](arg or None)
                verdict = "PASS"
            except Skip as e:
                detail, verdict = str(e), "SKIP"
            except Fail as e:
                detail, verdict, advice = str(e), "FAIL", e.advice
            except subprocess.TimeoutExpired as e:
                detail, verdict, advice = f"{e.cmd[1]} did not end in {e.timeout:.0f} s", \
                    "FAIL", "client"
            except NETERR as e:
                verdict = "FAIL"
                if getattr(e, "filename", None):    # a file of this computer
                    detail, advice = f"{e.filename}: {e.strerror}, on this computer", False
                else:
                    detail = ("no answer from the BMC: "
                              f"{getattr(e, 'strerror', None) or e or type(e).__name__}")
                    advice = "gone"
            except Exception as e:  # a test that falls over is a failure with a reason
                detail, verdict, advice = (f"the test itself fell over, {e.__class__.__name__}: "
                                           f"{e}; the log has where"), "FAIL", False
                say(traceback.format_exc(), show=False)
            if verdict != "SKIP":
                X.status.step("waiting for the slot to be idle")
                after, st = settle()
                if after:
                    detail += ("; then " if verdict == "PASS" else "; and then ") + after[1]
                    verdict = "FAIL"
                    advice = advice if advice in BOARD else after[0]
                elif (verdict == "FAIL" and advice is not False and advice not in BOARD
                      and st["result"] == "failed" and ERRORS.get(st["error"]) in BOARD
                      and (X.bmc.stall or (advice == "gone" and X.dirty))):
                    # The test met a job that stood still, or lost the
                    # connection of one that failed: what the job ended
                    # as says more about the board than what the test saw
                    e = job_failed(st, "of the job that was running, ")
                    if advice == "gone":    # it answers: what died was one connection
                        detail = detail.replace("no answer from the BMC",
                                                "a connection to the BMC was lost", 1)
                    detail += f"; {e}"
                    advice = e.advice
                if X.con:
                    if not X.reboots and X.con.count(BOOT, mark):
                        detail += "; the BMC reset during the test, says its console"
                        verdict, advice = "FAIL", "reset"
                    if verdict == "FAIL":
                        logged = console_errors(mark)
        except KeyboardInterrupt:
            X.status.end()
            tell(f"STOP {item:<16} {time.monotonic() - t0:6.1f} s  ", "interrupted" +
                 (f" after it had failed: {detail}" if verdict == "FAIL" else ""), 32)
            done.append(("STOP", item))
            if X.dirty or name in WRITES:
                X.wrote.append(name)
                X.card = None
            return finish(done, todo[i + 1:], began, None)
        X.status.end()
        tell(f"{verdict} {item:<16} {time.monotonic() - t0:6.1f} s  ", detail, 32)
        done.append((verdict, item))
        if X.dirty:
            X.wrote.append(name)
            # An image that named itself is gone, unless this test wrote one
            if X.card is before:
                X.card = None
        if verdict == "FAIL":
            if advice is not False:
                key = advice or ("firmware" if name in FIRMWARE else "log")
                explain(key, logged, explained.get(key))
                explained.setdefault(key, name)
                X.keys.append((item, key))
            # The tests that follow say more about the same card, unless
            # the BMC has stopped answering or holds a job that is stuck
            if after:
                stopped = "the BMC does not answer as it should"
                break
    return finish(done, todo[len([d for d in done if d[1] != "look"]):], began, stopped)


def finish(done, left, began, stopped, ready=True):
    """The end of a run: what was not run, the result, what the card holds
    now, what this run cannot see. Returns the exit status: 0 if the look
    and every test passed, 1 if the look or a test failed, 3 if nothing
    failed and the run was not ready to start or left something out, 130
    if it was interrupted."""
    if X.con:
        X.con.close()
    failed = [item for verdict, item in done if verdict == "FAIL"]
    skipped = [item for verdict, item in done if verdict == "SKIP"]
    cut = [item for verdict, item in done if verdict == "STOP"]
    passed = [item for verdict, item in done if verdict == "PASS"]
    wrote = list(dict.fromkeys(X.wrote))
    names = [item.partition(":")[0] for item in passed]
    whole = not (failed or cut) and all(test in names for test in SETS["board"])
    run = (f"scripts/bringup/test-sd.py {'--nucleo ' if X.nucleo else ''}"
           f"{tls_words()}--tty {X.tty} "
           f"{X.target}")
    if ready:
        if left:
            tell("NOT RUN: ", " ".join(left) + (f" ({stopped})" if stopped else ""))
        counts = f"{len(passed)} passed" + \
            (f", {len(skipped)} skipped ({' '.join(skipped)})" if skipped else "") + \
            (f", {len(left)} not run" if left else "") + \
            f", in {length(time.monotonic() - began)}"
        if cut:
            where = {"look": "during the look", "question": "at the question"}.get(
                cut[0], f"during {cut[0]}")
            tell("=== ", f"INTERRUPTED {where}: " +
                 (f"{' '.join(failed)} failed; " if failed else "") + counts)
            if cut[0] not in ("question", "look"):
                tell("    ", "A BMC that still answers ends a write whose sender has gone "
                     "and a hold that was this run's, and gives the slot back; a read-back "
                     f"it finishes. `{run} probe` says whether it has: it waits for a slot "
                     "that is taken, and names a job that is stuck.")
        elif failed:
            tell("=== ", f"FAIL: {' '.join(failed)} failed; {counts}")
        elif skipped or left:
            tell("=== ", f"INCOMPLETE: {counts}")
        else:
            tell("=== ", f"PASS: {counts}")
    if X.keys:
        # Where to look, for a reader who starts at the end
        by_key = {}
        for item, key in X.keys:
            by_key.setdefault(key, []).append(item)
        tell("    ", "Explained above: " +
             ", ".join(f"{key} (under {' '.join(items)})" for key, items in by_key.items()) +
             f". `scripts/bringup/test-sd.py {'--nucleo ' if X.nucleo else ''}--explain` with such "
             "a name prints it again." +
             ("" if X.nucleo else " What to check comes from the documents, not from a board "
              "that failed: take it as a start."))
    # What the card holds now
    if not wrote:
        tell("    ", "Nothing was written to the card.")
    elif X.card:
        test, size, seed = X.card
        tell("    ", f"The card holds the test image of {test}: {amount(size)} that name "
             "themselves. `scripts/bringup/test-sd.py --check-card DEV`, on a computer with a card "
             "reader, compares the card with it.")
    else:
        tell("    ", f"The card holds test data, from {' '.join(wrote)}." +
             (" A write that did not end well has left it with zeros in sector 0, unless "
              "the BMC had written nothing of that image or a later write ended well."
              if failed or cut else ""))
    if whole and not X.nucleo:
        tell("    ", "That is the BMC's side of the SD card path. Four things this run "
             "cannot see, and docs/sd-slt.md, \"What a pass does not show\", says how to "
             "check each: that another reader finds on the card what the BMC wrote, the "
             "levels at the mux and the slot while the BMC has it, what the MCU's pins do "
             "to a mux without supply, and that the SoC reads the card.")
    if ready and passed and not (failed or cut or whole):
        # A PASS of something else must not read as a board that is validated
        tell("    ", "This was not the validation of the board: that is every test of "
             f"`{run}`, passed in one run.")
    if wrote and not X.nucleo:
        tell("    ", "The card is to be written again before the SoC boots from it: "
             "scripts/sd-write.py.")
    if hasattr(X, "log_dir"):
        say(f"    Log: {os.path.join(X.log_dir, 'test-sd-results.log')}")
    return 130 if cut else 1 if failed else 3 if not ready or skipped or left else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
