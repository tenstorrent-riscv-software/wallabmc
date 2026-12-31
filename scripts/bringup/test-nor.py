#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""test-nor.py [options] BMC [TEST[:ARG] ...]

Hardware validation of the boot flash path of an Atlantis SLT board, for
board bring-up. The procedure is docs/nor-slt.md: read it first.

Checks the boot flash path as far as the board's BMC can see it: the mux
in front of the flash, the signals to the flash, every sector of the flash
and the BMC's boot flash writer (src/nor.c). On a board whose host is off
it uploads images to the BMC over HTTPS and compares what the BMC reports
with what was sent. The jobs that bring no image, a probe of the flash and
a hold of its mux, are started in the BMC's shell, and so is an abort: the
test types them on the BMC's serial console, which every run is given with
--tty.

THE BOOT FLASH IS OVERWRITTEN with test data, and nothing puts back what
it held. Host power on is refused while a job runs.

The steps for a board, in order. TTY is the BMC's serial console; -k
takes the BMC's certificate unchecked, or its plain HTTP on the test
build, which step 1 needs:

    test-nor.py -k --tty TTY BMC hold
                                    1: the mux turned to the BMC for a
                                    minute, for a meter; needs no flash
    test-nor.py -k --tty TTY BMC probe
                                    2: a first look and three more probes
                                    of the flash; nothing is written
    test-nor.py -k --tty TTY BMC    3: validate the board: a first look
                                    that writes nothing, a question, then
                                    the tests of the set board; the flash
                                    is left blank
    test-nor.py -k --tty TTY BMC unique
                                    4: data of its own in every page;
                                    then, after the board's power was off
                                    and on,
    test-nor.py -k --tty TTY BMC reread
                                    must find it there: the flash keeps
                                    its data without power. Nothing reads
                                    a soldered flash outside its board,
                                    so no step compares the flash with
                                    what the test wrote

Other forms, each with --tty TTY as well:

    test-nor.py --password-file F --log-dir DIR BMC
                                    for a first board: the password from
                                    a file, the logs kept in DIR
    test-nor.py --yes --password-file F BMC
                                    for a script: nothing is asked
    test-nor.py BMC unique reread   tests by name, in place of the set
    test-nor.py BMC firmware        the set for a change to src/nor.c: what
                                    the writer does with requests
    test-nor.py BMC all             every test but hold: hoston POWERS THE
                                    HOST ON and reboot RESETS THE BMC
    test-nor.py --nucleo BMC all    on the NUCLEO-F756ZG stand-in of
                                    docs/nor-nucleo.md
    test-nor.py --list              the tests and the sets
    test-nor.py --explain [NAME ...] what is said under each kind of failure

To try it without a board, scripts/bringup/nor_sim.py is a simulated one.
It does not run the firmware: docs/nor.md, "Testing the flash writer",
says how a change to src/nor.c is tested.

BMC is the host name or address of the board's BMC. It is taken as https,
or http when nothing answers on port 443, and so is https:// or http:// in
front; http needs --insecure, as the password then crosses the network in
the clear. An https BMC's certificate is checked against the system's CAs,
or the CA of --cafile, unless -k says not to, as nor-write.py checks it. The
admin password comes from the file of --password-file, or is asked for.

Before anything is written the run takes a first look. It checks that the
BMC answers and has the boot flash writer, that the host is off and the
flash free, and that the flash answers: for that probe, `nor probe` on the
console, the BMC turns the mux, starts its flash driver if no job has done
so since it booted, and reads the flash's ID and size. A BMC that does not
answer, a host that is on or a flash that is taken stops the run there as
NOT READY. A flash that does not answer is a failure, and so is one that
is not the part of an Atlantis SLT, ID c2 20 18, unless --nucleo says that
the board is the stand-in. Where the look's probe finds no flash, it
probes once more, two seconds later. A flash that only that second probe
finds fails the look too. But where no job had reached the flash before,
that does not stop the run: the tests follow. Then, where a test that
writes to the flash is named, the run asks, unless --yes is given. A run
of hold alone takes the look without the probe: it needs no flash.

A test that fails says what the BMC said, what that means for the board,
what to check next and what state the flash is in. The run goes on with
the next test unless the BMC has stopped answering, a job is stuck in it,
the console of --tty is lost, or interlock has found that the BMC does not
refuse host power on during a job: nothing more is written then. A job
that the BMC reports as stalled is waited for, --stall-wait seconds: the
BMC's flash driver waits for the flash without a time limit, so a job goes
on when the flash answers again, and only a job that still stands then is
stuck.

The exit status is 0 if the first look and every test passed, 1 if the
look or a test failed, 2 for a command line that makes no sense, 3 if
nothing failed and the run was not ready to start or left a test out, and
130 if it was interrupted.

The console of --tty is read as well, for the BMC's own errors, its
resets and the Ethernet driver running out of buffers. The log of a run
is kept in a new temporary directory unless --log-dir names one. Needs
Python 3.8 or later and pyserial; ping for the figures of zero, unique and
erase.
"""
import argparse
import base64
import getpass
import hashlib
import http.client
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

NOR_WRITE = os.path.join(os.path.dirname(HERE), "nor-write.py")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# On the console: the STM32 Ethernet driver out of receive buffers, and a
# BMC that boots
RXERR = r"Failed to obtain RX buffer"
BOOT = r"\*\*\* Booting |BMC boot complete"
MIB = 1024 * 1024
# What the flash of a board erases at a time, CONFIG_APP_NOR_SECTOR_SIZE.
# It stands in until the look knows the flash. From then on every size and
# offset of a test comes from what the BMC says of the flash that answers:
# X.size, its bytes, and X.sector, the bytes of one of its sectors
SECTOR = 4096
# What the flash programs at a time, NOR_PAGE in src/nor.c
PAGE = 256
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


# The flash of an Atlantis SLT, an MX25L12833F: its ID and its bytes
SLT = ("c2 20 18", 16 * MIB)
# The job errors of a sector that did not take its data. A pass over the
# flash notes such a sector and goes on behind it
REFUSALS = ("verify mismatch", "unstable read")
RESEND = 8          # refused sectors of a pass that are sent once more
GIVE_UP = 200       # refused sectors after which a pass gives up
SHOWN = 12          # refused ranges in a result line; the log has all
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
    """The run is not ready to start, for a reason that is not the flash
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
    """A number of bytes as 16 MiB"""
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
                if self.name is None:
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


# ------------------------------------------------------------------ images
# Test data is a function of a seed and of the offset in the image, a
# megabyte at a time, so that every run sends a test the same bytes.

def body(seed, off, n):
    """n bytes of the test data of seed from offset off: no megabyte of
    it is like another"""
    first = off // MIB
    out = bytearray()
    for c in range(first, (off + n - 1) // MIB + 1):
        out += hashlib.shake_256(b"test-nor %d %d" % (seed, c)).digest(MIB)
    start = off - first * MIB
    return bytes(out[start:start + n])


def image(n, seed=1):
    """n bytes of test data"""
    return body(seed, 0, n)


def unique(n):
    """n bytes that differ in every page of the flash: a page starts with
    its own address, and a hash of that address fills it"""
    return b"".join(at.to_bytes(4, "big") +
                    hashlib.shake_256(b"test-nor page %d" % at).digest(PAGE - 4)
                    for at in range(0, n, PAGE))[:n]


def stripes(n, flip=False):
    """The image of the tests of the service: n bytes in stripes of a
    page, 0x55 then 0xAA. flip: 0xAA then 0x55, of which every bit differs:
    the one written over the other makes the flash erase every sector."""
    a, b = (b"\xaa", b"\x55") if flip else (b"\x55", b"\xaa")
    return ((a * PAGE + b * PAGE) * (n // (2 * PAGE) + 1))[:n]


def crc(data):
    return f"{zlib.crc32(data):08x}"


def sectors(offset, n):
    """The sectors of the flash that n bytes at offset reach into"""
    return (offset + n - 1) // X.sector - offset // X.sector + 1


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


# What the shell says of a job that it did not start, as src/nor.c has it,
# and the entry of ADVICE for each. The last two come without "failed:". A
# BMC that has not finished its boot takes no nor command. And where
# another job has the flash by the time the shell looks, the status is
# that job's: the job that was typed is over, and its result is gone
TURNED_DOWN = {
    "a job is already running": "busy", "host is not off": "host-on",
    "host power operation in progress": "power-busy",
    "boot flash writer not initialised": "firmware",
    "must wait for boot to finish": "firmware", "another job has the flash": "busy",
    "nor hold is not in this image": "testbuild",
}


# --------------------------------------------------------------------- BMC

# The job errors of src/nor.c and the entry of ADVICE for each, where a test
# did not provoke it
ERRORS = {
    "flash mux held": "mux", "flash mux not routed": "mux",
    "no flash": "no-flash", "unsupported flash": "unsupported", "read failed": "driver",
    "erase failed": "driver", "write failed": "driver", "unstable read": "unstable",
    "verify mismatch": "cells", "image beyond the flash": "firmware",
    "aborted": "aborted", "upload stalled": "upload", "upload ended early": "upload",
    "no hold in this build": "testbuild",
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
        self.keep = None
        self.asking = threading.RLock()     # one request on keep at a time
        self.said = None        # the shell's line for the job that was typed last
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
        c = self.connection(timeout)
        try:
            c.request(method, path, body=data, headers=headers)
            r = c.getresponse()
            out = r.read()
            return r.status, out
        finally:
            c.close()

    def poll(self):
        """GET /nor on one kept-alive connection: no TLS handshake per poll."""
        with self.asking:
            for _ in (0, 1):
                try:
                    if self.keep is None:
                        self.keep = self.connection()
                    self.keep.request("GET", "/nor", headers={"Authorization": self.auth})
                    r = self.keep.getresponse()
                    out = r.read()
                    if r.status == 200:
                        st = json.loads(out)
                        X.written = X.written or st.get("sectors_written", 0) > 0
                        return st
                except NETERR:
                    pass
                self.drop()
        return None

    def drop(self):
        with self.asking:
            if self.keep is not None:
                try:
                    self.keep.close()
                except OSError:
                    pass
                self.keep = None

    def status(self):
        code, out = self.req("GET", "/nor")
        if code != 200:
            raise Fail(f"GET /nor: HTTP {code}", "login" if code == 401 else "firmware")
        st = json.loads(out)
        # The counts are the last job's: of this run, once the look has
        # started one
        X.written = X.written or st.get("sectors_written", 0) > 0
        return st

    def job(self, command, done, timeout=45):
        """A job that brings no image is started in the BMC's shell:
        command is typed on the console. Returns None once the shell has
        started the job, which may be over by then and may have failed, as
        the status says. Where the shell did not start it, returns the
        shell's words for why, and so where another job has the flash by
        the time the shell looks: the status is then not this job's."""
        self.stall = None
        self.said = None
        name = command.split()[1]
        mark = X.con.mark()
        X.con.send(command)
        end = time.monotonic() + timeout
        while True:
            hit = X.con.wait(rf"{done}|nor {name} failed: |nor {name} still |nor {name} is over "
                             "and another job has the flash|must wait for boot to finish|"
                             "Subcommands:|specify a subcommand|command not found", 1, mark)
            if hit and "must wait for boot to finish" in hit and time.monotonic() < end:
                # The BMC has not finished its boot: the command is typed
                # again until it has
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
        self.said = hit
        # A command this image does not have: hold is the test build's. The
        # shell prints the help of nor for a subcommand it does not know
        if any(w in hit for w in ("Subcommands:", "specify a subcommand", "command not found")):
            return f"nor {name} is not in this image"
        m = re.search(rf"nor {name} failed: (.*) \(err=-?\d+\)", hit)
        if m and (m.group(1) in TURNED_DOWN or m.group(1).startswith("1 to ")):
            return m.group(1)
        for why in ("must wait for boot to finish", "another job has the flash"):
            if why in hit:
                return why
        return None

    def probe(self):
        """`nor probe`, which returns when the job is over"""
        return self.job("nor probe", r"^flash: .*, \d+ sectors")

    def hold(self, seconds):
        """`nor hold`, which returns once the flash is held"""
        return self.job(f"nor hold {seconds}", r"held for \d+ s")

    def stalled(self, st):
        """A job that the BMC reports stalled may still go on: the flash
        driver waits for the flash without a time limit, and the flash may
        answer again. Notes when the stall began and raises once it has
        lasted longer than --stall-wait."""
        now = time.monotonic()
        if self.stall is None:
            self.stall = [now, now, st["state"]]
        self.stall[1] = now
        if now - self.stall[0] > X.stall_wait:
            raise Fail(f"the job is {st['state']}, the BMC reports that it does not move, and "
                       f"it did not go on in the {X.stall_wait:.0f} s the test then waited",
                       "stalled")
        X.status.step(f"the job is {st['state']} and does not move: waiting up to "
                      f"{clock(X.stall_wait)} for it to go on")

    def abort(self):
        """`nor abort`: the job that runs, if one does, ends as aborted"""
        X.con.send("nor abort")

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
        """The status once the flash is in a state of want. patient: a BMC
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
    """One POST /nor/write, the image as its body: from here on the flash
    may be written. The BMC writes the body as it arrives, a sector at a
    time, and answers when it has all of it, or before that to turn it
    down."""

    # When the BMC's web server closed a connection behind an answer of
    # its own. The BMC's TCP keeps such a connection for 1.5 s more, and it
    # has few to spare: with the others in use, none is left for the next
    # request, which the BMC then resets.
    closed = []

    def __init__(self, size, offset=0, auth=True, writes=True, piece=None, on=None,
                 query=None):
        # offset: where in the flash the image goes. query: what follows
        # the path in place of "?offset=N", which is left out for 0.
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
        if query is None:
            query = f"?offset={offset}" if offset else ""
        self.c.putrequest("POST", "/nor/write" + query)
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

    def send(self, data, step=None, pause=0, piece=PIECE, of=None):
        """Send data, piece bytes at a time. False once the BMC has
        answered or the connection has died: nothing more is sent then.
        of: the bytes before this upload and the bytes in all of what it
        is a part of, for the line that says how far a test is, in
        megabytes."""
        view = memoryview(data)
        before, total = of or (0, self.size)
        try:
            for off in range(0, len(data), piece):
                if not self.room():
                    return False
                if step:
                    X.status.step(step, (before + self.sent) // MIB, total // MIB)
                self.c.send(view[off:off + piece])
                self.sent += len(view[off:off + piece])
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
                # web server keeps POST /nor/write for it, and answers every
                # other client 409, until it has seen this connection
                # close: close it, and wait for the BMC's end to close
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
        if self.turned_down:
            # The BMC's end has closed, which is its TCP's doing: it answers
            # a close at once, by itself. The web server has let go only
            # when it has seen the close, and it goes through its
            # connections in turn. Once it has answered a request that was
            # sent after the close, it has been through them: the next
            # request finds POST /nor/write free, also on a connection that
            # was open all along
            with X.bmc.asking:
                kept = X.bmc.keep is not None
                X.bmc.poll()
                if not kept:
                    # Made for this one request, and no pass has its
                    # figures from it: the BMC has few connections
                    X.bmc.drop()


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
    request was sent: until then the flash still shows the job before."""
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


def refused(code, what="POST /nor/write"):
    """Raises for an upload that the BMC turned down before any job. The
    answer does not say why: the status of the flash does."""
    if code in (None, 204):
        return
    st = X.bmc.status() if code in (409, 500) else None
    if code == 500:
        # The write has failed. Or the flash took no data for 5 s and the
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


def upload(data, offset=0, step=None, of=None, query=None):
    """A whole write: the image uploaded for offset, the BMC's answer, and
    the job waited for. Returns the HTTP status of the answer, None if
    none came, and the status of the flash once it is idle. of and query:
    as Upload has them."""
    u = Upload(len(data), offset, query=query)
    try:
        u.send(data, step, of=of)
        if step:
            X.status.step(step + ": waiting for the BMC's answer")
        code = u.answer()
    finally:
        u.close()
    refused(code)
    # After the last byte the job ends within the time of one sector
    return code, X.bmc.wait_state(("idle",), 60, patient=True)


def flash(st):
    """The flash as the job of the status st found it, in words"""
    return (f"{st['flash_id'] or 'no ID'}, {st['flash_size']} bytes "
            f"({amount(st['flash_size'])})")


def job_failed(st, what="", code=None):
    """The Fail for a job that did not end well and that no test meant to
    end so. code: the answer to its upload, where it was one"""
    if st["result"] == "none":
        # Only a boot leaves the BMC with no job to report
        return Fail(f"{what}the BMC knows of no job where one was running: it has reset",
                    "reset")
    key = ERRORS.get(st["error"], "log")
    said = st["error"]
    if st["size"]:
        # Where the write stopped: the first sector that is not done
        said += f", at {st['offset'] + st['done']:#x}"
    if st["error"] in ("no flash", "unsupported flash"):
        said += f" (the ID read: {st['flash_id'] or 'none'})"
    if st["error"] == "no flash" and st["size"] and st["done"]:
        # A write reads the ID before its first sector and again behind
        # its last: this one had found a flash when it began
        said += (f", behind the last sector: the job had written {st['sectors_written']} "
                 f"sectors and found {st['sectors_unchanged']} unchanged")
    after = ""
    if X.bmc.stall:
        # 15 s had passed when the BMC first reported it
        first, last, state = X.bmc.stall
        after = f", after the job had stood still for about {last - first + 15:.0f} s"
    if code == 500 and (X.bmc.gave_up or st["error"] == "upload ended early"):
        # The BMC waits 5 s for the flash to take the data it has, then
        # gives the upload up; the job ends as the flash lets it
        what += "the BMC gave the upload up with HTTP 500, the flash took no data for 5 s; "
        if st["error"] == "upload ended early":
            key = "slow"
    return Fail(f"{what}the BMC says: {said}{after}", key)


def start(why, what):
    """A job that the BMC's shell did not start: why is its word for it"""
    if why is None:
        return
    raise Fail(f"`{what}` on the console: the BMC says: {why}",
               TURNED_DOWN.get(why, "firmware"))


def own(st, n, offset, code):
    """Raises unless the status st is that of the job of an upload of n
    bytes for offset: an upload that started no job leaves the status of
    the job before it"""
    if st["result"] == "none":
        raise job_failed(st)
    if (st["size"], st["offset"]) != (n, offset):
        raise Fail(f"POST /nor/write of {n} bytes for {offset:#x}: " +
                   (f"HTTP {code}" if code else "the connection was lost") +
                   ", and the BMC started no job for it", "firmware" if code else "upload")


def expect_ok(data, code, st, what="", offset=0):
    """A write that must have worked: code is the answer to its upload,
    st the status once the job was over"""
    if st["result"] != "ok":
        raise job_failed(st, what, code)
    if code != 204:
        raise Fail(f"{what}the BMC " + (f"answered the upload with HTTP {code}" if code else
                                        "gave the upload no answer") +
                   " where 204 was expected, and its status says ok",
                   "firmware" if code else "upload")
    if st["crc32"] != crc(data) or (st["size"], st["offset"]) != (len(data), offset):
        raise Fail(f"{what}the BMC says ok for {st['size']} bytes at {st['offset']:#x} with "
                   f"crc32 {st['crc32']}, and was sent {len(data)} for {offset:#x} with crc32 "
                   f"{crc(data)}", "upload")
    done = st["sectors_written"] + st["sectors_unchanged"]
    if done != sectors(offset, len(data)):
        raise Fail(f"{what}the BMC counts {done} sectors for {len(data)} bytes at "
                   f"{offset:#x}, which reach into {sectors(offset, len(data))} sectors of "
                   f"{X.sector} bytes", "firmware")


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
    """One probe: the BMC takes the flash and reads its ID and size.
    Returns the status, which has both."""
    start(X.bmc.probe(), "nor probe")
    st = X.bmc.wait_state(("idle",), 40, patient=True)
    if st["result"] != "ok":
        raise job_failed(st, what)
    return st


def second_probe(none, ask, first, what=""):
    """A probe found no flash, as its status none says: probe once more,
    with ask. Returns that status and, where it found a flash, the Fail
    for that: a flash that only one probe does not find is another finding
    than a flash that does not answer. first: no job had reached the flash
    before, as far as the BMC's status said, so the probe that found none
    may have been the one that starts the BMC's flash driver."""
    X.status.step("no flash answers: probing once more")
    time.sleep(2)
    st = ask()
    found = None
    if st["result"] == "ok":
        found = Fail(f"{what}the first probe found no flash (the ID read: "
                     f"{none['flash_id'] or 'none'}), and one 2 s later found {flash(st)}",
                     "cold" if first else "unstable")
    return st, found


def console_errors(mark):
    """The warnings and errors on the console since mark"""
    if not X.con:
        return []
    time.sleep(1.2)     # the BMC's log thread prints late
    return [line for line in X.con.since(mark) if re.search(r"<(wrn|err)> ", line)]


# ------------------------------------------------------------------- tests

def t_probe(arg):
    """The BMC takes the flash and reads its ID and size, probe:N times
    (3): each time the mux is turned to the BMC and back. Nothing is
    written."""
    n = int(arg or 3)
    seen, times = [], []
    for i in range(n):
        X.status.step("probing the flash", i, n)
        began = time.monotonic()
        st = probe(f"probe {i + 1} of {n}: ")
        times.append(time.monotonic() - began)
        seen.append(flash(st))
    if set(seen) != {X.flash}:
        raise Fail(f"the flash did not answer the same way each time: the look found "
                   f"{X.flash}, and the probes {'; '.join(dict.fromkeys(seen))}", "unstable")
    return f"{n} probes, {sum(times) / n:.1f} s each: {X.flash} each time"


def t_interlock(arg):
    """While a job has the flash the BMC refuses host power on. A power
    off it takes, and the job goes on: a flash job holds no rail of the
    host. The job is a hold: nothing is written."""
    mark = X.con.mark()
    try:
        why = X.bmc.hold(60)
    except BaseException:
        # Typed, and not yet answered: Ctrl-C, or a shell that said nothing.
        # The hold may be running, so the mux is not left at the BMC
        try:
            X.bmc.abort()
        except NETERR + (Fail,):
            pass
        raise
    if why == "nor hold is not in this image":
        raise Skip("nor hold is a command of the board validation build, and this image has no "
                   "such command: the interlock is checked with the board's test variant "
                   "(docs/board-test.md)")
    start(why, "nor hold 60")
    try:
        st = X.bmc.wait_state(("holding",), 30, stop_on_idle=True)
        if st["state"] != "holding":
            raise job_failed(st, "the hold ended before the flash was held; ")
        code = X.bmc.power("On")
        if code != 503:
            off = X.bmc.status()["host_off"]
            raise Fail(f"Redfish On while a job held the flash: HTTP {code}, expected 503" +
                       ("" if off else "; THE HOST IS ON"), "interlock")
        if not X.bmc.status()["host_off"]:
            raise Fail("Redfish On was answered 503 and the host is on", "interlock")
        off = X.bmc.power("ForceOff")
        if off != 204:
            raise Fail(f"Redfish ForceOff while a job held the flash: HTTP {off}, expected "
                       "204: a flash job holds no rail of the host, and a power off is not "
                       "refused for it", "firmware")
        st = X.bmc.status()
        if st["state"] != "holding":
            raise Fail(f"after the ForceOff the hold is {st['state']}: "
                       f"{st['error'] or st['result']}",
                       ERRORS.get(st["error"], "firmware"))
    finally:
        X.bmc.abort()
        st = X.bmc.wait_state(("idle",), 15)
        # A flash job holds no rail of the host: a power off is not refused
        if not st["host_off"]:
            X.bmc.power("ForceOff")
    expect_failed(st, "aborted")
    logged = ""
    if X.con:
        logged = (", logged" if X.con.wait(r"Host power on locked out", 3, mark)
                  else ", NOT logged on the console")
    return (f"the flash held: Redfish On answered 503{logged}, the host stayed off; ForceOff "
            f"answered {off}, and the hold went on")


class Found:
    """What a pass found on its way through the flash, in sectors"""

    def __init__(self):
        self.written = self.unchanged = 0
        self.taken = 0          # refused, and taken when sent once more
        self.refused = []       # the addresses of those that refused data


def refusals(found, what=""):
    """The Fail of a pass in which sectors did not take their data, with
    their ranges"""
    runs = []
    for at in sorted(set(found.refused)):
        if runs and at == runs[-1][1] + 1:
            runs[-1][1] += X.sector
        else:
            runs.append([at, at + X.sector - 1])
    runs = [f"{first:#x}-{last:#x}" for first, last in runs]
    say("     refused: " + ", ".join(runs), show=False)
    more = f" and {len(runs) - SHOWN} more ranges, all in the log" if len(runs) > SHOWN else ""
    count = len(found.refused)
    return Fail(f"{count} sector{'' if count == 1 else 's'} did not read back as written: " +
                ", ".join(runs[:SHOWN]) + more + f"; sent once more, {found.taken} of the "
                f"first {min(count, RESEND)} took the data{what}",
                "unstable" if found.taken else "cells")


def refuse(data, bad, found):
    """The sector at bad did not take its data: note it, send it once more
    by itself, and raise where the pass must not go on. data: what the
    pass writes, from the start of the flash."""
    def again(at):
        part = data[at:at + X.sector]
        code, st = upload(part, at)
        own(st, len(part), at, code)
        found.written += st["sectors_written"]
        if st["result"] != "ok" and st["error"] not in REFUSALS:
            raise job_failed(st, code=code)
        return st["result"] == "ok"

    found.refused.append(bad)
    count = len(found.refused)
    if count <= RESEND and again(bad):
        found.taken += 1
    if count == RESEND and not X.written and not again(len(data) - X.sector):
        # Nothing was written in the whole run, nor is it at the far end
        raise Fail(f"{refusals(found)}; the last sector of the flash did not take its data "
                   "either, and no sector was written in this run", "protected")
    if count >= GIVE_UP:
        # Explained as the same findings are at the end of a pass
        e = refusals(found)
        raise Fail(f"{e}; gave up at {bad:#x}", e.advice)


def sweep(data, first, end, found, step=None):
    """Write data[first:end] for first in one request. Where a sector does
    not take its data the BMC ends the job: note the sector and go on
    behind it with a new request. data: what the pass writes, from the
    start of the flash."""
    at = first
    while at < end:
        part = data[at:end]
        code, st = upload(part, at, step, of=(at, len(data)))
        own(st, len(part), at, code)
        found.written += st["sectors_written"]
        found.unchanged += st["sectors_unchanged"]
        if st["result"] == "ok":
            return expect_ok(part, code, st, offset=at)
        if st["error"] not in REFUSALS:
            raise job_failed(st, code=code)
        bad = (at + st["done"]) // X.sector * X.sector
        refuse(data, bad, found)
        at = bad + X.sector
    return None


def whole(data, step):
    """A pass over the whole flash: data in one request, and in more where
    sectors do not take theirs. Meanwhile the BMC is pinged, and the
    status is asked for once a second, to see how long the BMC takes to
    answer beside a write. Returns the detail of the pass, and raises
    where sectors refused."""
    mark = X.con.mark() if X.con else 0
    found = Found()
    over = threading.Event()
    lat = []

    def asker():
        while not over.wait(1):
            asked = time.monotonic()
            if X.bmc.poll():
                lat.append(time.monotonic() - asked)

    th = threading.Thread(target=asker, daemon=True)
    ping = None
    try:
        if shutil.which("ping"):
            ping = subprocess.Popen(["ping", "-n", "-i", "0.2", "-q", X.bmc.addr],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        # The connection that the status is asked on is made first: it is
        # not timed, and it is there when an upload is turned down
        X.bmc.poll()
        began = time.monotonic()
        th.start()
        sweep(memoryview(data), 0, len(data), found, step)
    finally:
        over.set()
        if th.ident:
            th.join(25)
        X.bmc.drop()
        pout = ""
        if ping:
            ping.send_signal(2)
            try:
                pout = ping.communicate(timeout=5)[0]
            except subprocess.TimeoutExpired:
                ping.kill()
    took = time.monotonic() - began
    loss = re.search(r"(\d+) packets transmitted, (\d+) received.* ([\d.]+)% packet loss", pout)
    rtt = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)/", pout)
    detail = f"{amount(len(data))} in {took:.1f} s: {found.written} sectors written"
    if found.written:
        detail += f", {1000 * took / found.written:.0f} ms each"
    if found.unchanged:
        detail += f", {found.unchanged} held the data already and prove nothing"
    if X.con:
        time.sleep(0.5)
        detail += f", {X.con.count(RXERR, mark)} RX buffer errors on the console"
    if loss:
        detail += f", {int(loss.group(1)) - int(loss.group(2))} of {loss.group(1)} pings lost"
    if rtt:
        detail += f" (avg {rtt.group(1)} max {rtt.group(2)} ms)"
    if lat:
        detail += (f", GET /nor avg {1000 * sum(lat) / len(lat):.0f} max "
                   f"{1000 * max(lat):.0f} ms over {len(lat)}")
    if found.refused:
        raise refusals(found, f" ({detail})")
    return detail


def t_zero(arg):
    """00 over the whole flash, in one request: every sector must program.
    A flash that is write-protected, or a cell that stays at 1, shows
    here."""
    return whole(bytes(X.size), "writing 00")


def t_unique(arg):
    """Data that differs in every 256-byte page, over the whole flash:
    every sector must take data of its own and, after zero, must erase
    for it."""
    X.status.step("making the data")
    return whole(unique(X.size), "writing data of its own to every page")


def t_reread(arg):
    """The data of unique again, a part of the flash at a time: nothing
    must have to be written, for every sector still holds its own data.
    Run alone after a power cycle of the board, it shows that the data
    survived it."""
    X.status.step("making the data")
    data = memoryview(unique(X.size))
    # A small part first: a flash that does not hold the data is known by
    # it, before the BMC has written all of it again
    first = max(X.sector, min(64 * 1024, X.size // 64) // X.sector * X.sector)
    part = max(X.sector, min(MIB, X.size // 16) // X.sector * X.sector)
    starts = sorted({0, first, *range(part, X.size, part)})
    found, changed = Found(), []
    for at, end in zip(starts, starts[1:] + [X.size]):
        before = found.written
        sweep(data, at, end, found, "comparing")
        if at == 0 and found.unchanged == 0 and not found.refused:
            raise Fail("the flash does not hold unique's data: no sector of the first part "
                       f"did, {at:#x}-{end - 1:#x}. The BMC has written that part, and the "
                       "rest was not compared", "changed")
        if found.written > before:
            changed.append(f"{found.written - before} in {at:#x}-{end - 1:#x}")
    text = "sectors that differed and were written again: " + ", ".join(changed)
    if found.refused:
        raise refusals(found, f"; {text}" if changed else "")
    if changed:
        raise Fail(text, "changed")
    return f"nothing was written: all {len(starts)} parts of the flash hold unique's data"


def t_client(arg):
    """scripts/nor-write.py, the tool an image is written with, writes a
    megabyte, or half of a smaller flash, at an offset inside a sector,
    twice: its second run must find nothing to write."""
    size = min(MIB, X.size // 2)
    offset = X.size // 4 + X.sector // 3
    data = image(size, seed=5)
    lines = []
    with tempfile.TemporaryDirectory(prefix="test-nor-") as tmp:
        img = os.path.join(tmp, "test.img")
        pw = os.path.join(tmp, "password")
        with open(img, "wb") as f:
            f.write(data)
        with open(os.open(pw, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(X.password + "\n")
        # The name, which the writer checks the certificate against; with -k, the address the name
        # gave at the start, as every other request
        url = f"{urllib.parse.urlsplit(X.url).scheme}://{X.host if X.insecure else X.name}:{X.port}"
        cmd = [sys.executable, NOR_WRITE, *tls_options(), "--password-file", pw,
               "--offset", hex(offset), url, img]
        X.dirty = True
        for which in ("first", "second"):
            X.status.step(f"the {which} run of nor-write.py")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            out = (r.stdout + r.stderr).replace("\r", "\n").strip().splitlines()
            last = out[-1] if out else ""
            m = re.fullmatch(rf"ok, crc32 {crc(data)} \((\d+) sectors written, (\d+) "
                             r"unchanged\)", last)
            if r.returncode != 0 or not m:
                # Where the BMC's job failed, the tool's last line starts
                # with the BMC's word. An upload that the BMC gave up has
                # the tool's own words
                said = last[len("nor-write: "):] if last.startswith("nor-write: ") else ""
                key = ERRORS.get(said.split(", after ")[0], "client")
                if said.startswith("the flash took no data for 5 s"):
                    key = "slow"
                raise Fail(f"the {which} run of nor-write.py ended with status "
                           f"{r.returncode}: {' | '.join(out[-3:]) or 'it printed nothing'}",
                           key)
            X.written = X.written or int(m.group(1)) > 0
            lines.append(last)
    if int(m.group(1)) or int(m.group(2)) != sectors(offset, size):
        raise Fail(f"the second run of nor-write.py found {m.group(2)} of the "
                   f"{sectors(offset, size)} sectors unchanged and wrote {m.group(1)}, "
                   f"where its first run had just written the same image: {lines[0]}",
                   "changed")
    return f"{size} bytes at {offset:#x}: {lines[0]}; then: {lines[1]}"


def t_erase(arg):
    """ff over the whole flash, in one request: every sector must erase.
    The flash is left blank."""
    return whole(b"\xff" * X.size, "writing ff")


def t_hold(arg):
    """Keeps the mux turned to the BMC for hold:SECONDS (60), the flash
    left alone, for a meter or a scope. Needs no flash, and writes
    nothing."""
    seconds = int(arg or 60)
    began = time.monotonic()
    mine = False    # a hold of this test may be running in the BMC
    try:
        while time.monotonic() - began < seconds:
            # The BMC holds the flash for ten minutes at most at a time
            left = max(1, min(600, round(seconds - (time.monotonic() - began))))
            mine = True
            why = X.bmc.hold(left)
            mine = why is None
            start(why, f"nor hold {left}")
            st = X.bmc.wait_state(("holding",), 30, stop_on_idle=True)
            end = time.monotonic() + left + 30
            while st["state"] == "holding":
                if time.monotonic() > end:
                    raise Fail(f"the flash is still held 30 s after the {left} s that were "
                               "asked for", "firmware")
                X.status.step("measure now", int(time.monotonic() - began), seconds)
                time.sleep(0.5)
                st = X.bmc.status()
            mine = False
            if st["result"] != "ok":
                raise job_failed(st, "the hold ended before its time; ")
    finally:
        # After Ctrl-C as well: the mux is not left turned for minutes
        if mine:
            try:
                X.bmc.abort()
            except NETERR + (Fail,):  # a console that was lost: what ended the hold is what is said
                pass
    X.bmc.wait_state(("idle",), 15)
    return f"the mux was turned to the BMC for {seconds} s"


def t_shell(arg):
    """The shell's nor probe, nor status after a write, nor hold and nor
    abort. Types on the console."""
    con = X.con
    hit, m = con.run("nor probe", r"^flash: .*, \d+ sectors|nor probe failed|nor probe still",
                     40)
    if not hit or not hit.startswith("flash:"):
        raise Fail(f"nor probe: {hit}", "firmware")
    want = (f"flash: {X.id or 'no ID'}, {X.size // X.sector} sectors "
            f"({X.size >> 20} MiB)")
    if want not in hit:
        raise Fail(f"nor probe: {hit}, expected `{want}`", "unstable")
    if not con.wait(rf"a flash of {X.size // X.sector} sectors answers", 5, m):
        raise Fail("nor probe logged nothing about the flash that answers", "firmware")
    data = stripes(X.small)
    code, st = upload(data)
    expect_ok(data, code, st)
    hit, _ = con.run("nor status", r"last job: .*")
    want = (f"last job: ok, {len(data)} bytes, crc32 {crc(data)}, at 0x0, "
            f"{st['sectors_written']} sectors written, {st['sectors_unchanged']} unchanged")
    if not hit or want not in hit:
        raise Fail(f"nor status: {hit}, expected `{want}`", "firmware")
    X.bmc.stall = None      # a job of its own, started on the console
    try:
        hit, _ = con.run("nor hold 30", r"held for 30 s, nor abort|nor hold failed|nor hold still|"
                         r"Subcommands:|specify a subcommand|command not found", 40)
        if hit and any(w in hit for w in ("Subcommands:", "specify a subcommand",
                                          "command not found")):
            return ("nor probe and nor status after a write on the shell; nor hold is the test "
                    "build's and not in this image")
        if not hit or "held for" not in hit:
            raise Fail(f"nor hold: {hit}", "firmware")
        con.send("nor abort")
        expect_failed(X.bmc.wait_state(("idle",), 15), "aborted")
    except KeyboardInterrupt:
        # Ctrl-C before the abort was seen to end the hold: the mux is not
        # left at the BMC for the rest of its 30 s. The hold or the abort
        # may be half typed: Ctrl-C drops that line, then the abort, which
        # does nothing when no hold is left
        try:
            con.send("\x03nor abort")
        except NETERR + (Fail,):  # a console that was lost too: the stop stays the stop
            pass
        raise
    return "nor probe, nor status after a write, nor hold and nor abort on the shell"


def t_sizes(arg):
    """Odd image sizes and offsets in the first four sectors: the edges of
    a sector and of a page, an image inside one sector, images that start
    and end inside sectors. The bytes around each must be kept: the same
    bytes, sent again as one image, must leave nothing to write."""
    s = X.sector
    model = bytearray(image(4 * s, seed=7))
    code, st = upload(model)
    expect_ok(model, code, st, "the four sectors, to begin with: ")
    # Where each image goes and its bytes
    cases = [(0, 1), (0, s - 1), (0, s), (0, s + 1), (s - 1, 2), (PAGE - 1, 2),
             (s + s // 4, s // 2), (s // 2, 2 * s), (2 * s - 1, 1), (2 * s, 1),
             (3 * s + 1, s - 1)]
    for i, (at, n) in enumerate(cases):
        what = f"{n} byte{'' if n == 1 else 's'} at {at:#x}"
        X.status.step("writing " + what, i, len(cases))
        data = image(n, seed=20 + i)
        # The offset as a decimal number and as a hexadecimal one, in turn
        code, st = upload(data, at, query=f"?offset={at:#x}" if i % 2 else None)
        expect_ok(data, code, st, what + ": ", at)
        model[at:at + n] = data
    X.status.step("comparing the four sectors")
    code, st = upload(model)
    expect_ok(model, code, st, "the four sectors, as the images left them: ")
    if st["sectors_written"]:
        raise Fail(f"{st['sectors_written']} of the first 4 sectors did not hold what the "
                   "images had left there: the BMC wrote them when the same bytes were sent "
                   "as one image. An image changed bytes that are not its own, or went "
                   "elsewhere")
    return (f"{' '.join(f'{n}@{at:#x}' for at, n in cases)}: each written, and the bytes "
            "around it kept")


def t_loop(arg):
    """Writes in a row, loop:N (20): every one takes the flash and reads
    its ID again. Each image differs from the one before in every bit, so
    every write erases its sectors."""
    n = int(arg or 20)
    mark = X.con.mark() if X.con else 0
    times = []
    for i in range(n):
        X.status.step(f"writing {amount(X.small)}", i, n)
        data = stripes(X.small, flip=i % 2)
        began = time.monotonic()
        code, st = upload(data)
        expect_ok(data, code, st, f"job {i + 1} of {n}: ")
        times.append(time.monotonic() - began)
        if i and st["sectors_unchanged"]:
            raise Fail(f"job {i + 1} of {n}: {st['sectors_unchanged']} sectors were found "
                       "unchanged where every bit of the image differs from the one before")
    detail = (f"{n} jobs, {min(times):.2f}/{sum(times) / n:.2f}/{max(times):.2f} s "
              "min/avg/max")
    if X.con:
        time.sleep(0.5)
        detail += f", {X.con.count(RXERR, mark)} RX buffer errors on the console"
    return detail


def writing(data, name, done=None):
    """Start a slow upload for the start of the flash and return once done
    bytes of it, a sector where none is named, are in the flash: (the
    upload, the thread that sends it, the status)"""
    done = done or X.sector
    u = Upload(len(data))
    # What the test waits for goes at once. The rest follows in 64 pieces
    # or more that take about 20 s: slow enough for requests to come in
    # between, on a flash of any size
    piece = max(1, min(PIECE, (len(data) - done) // 64))
    pause = 20 * piece / max(1, len(data) - done)

    def sender():
        if u.send(data[:done]):
            u.send(data[done:], None, pause, piece)

    th = threading.Thread(target=sender, daemon=True)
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
    n = X.small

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

    want(401, X.bmc.req("GET", "/nor", auth=False)[0], "GET /nor no login")
    want(401, turned_down("no login", auth=False), "POST /nor/write no login")
    want(405, X.bmc.req("GET", "/nor/write")[0], "GET /nor/write")
    want(416, turned_down("a range that is none", piece=f"bytes 0-{n - 1}"),
         "POST /nor/write with a Content-Range that is none")
    want(400, turned_down("a range of another length", piece=f"bytes 0-{n}/{2 * n}"),
         "with a Content-Range of another length")
    want(409, turned_down("a piece that nothing waits for", piece=f"bytes {n}-{2 * n - 1}/{2 * n}"),
         "with a piece that no write waits for")
    # A query that is not offset=N, with N a decimal number or a
    # hexadecimal one behind 0x
    for query in ("?offset=", "?offset=010", "?offset=0x", "?size=1"):
        want(400, turned_down("a query that is none", query=query), f"with {query}")
    # A probe, a hold and an abort are the shell's, and not on the network
    for path in ("/nor/probe", "/nor/hold", "/nor/abort"):
        want(404, X.bmc.req("POST", path, {})[0], f"POST {path}")
    why = X.bmc.hold(0)
    no_hold = why == "nor hold is not in this image"  # the test build's: its checks are skipped on another
    if not no_hold:
        said("1 to 600 seconds", why, "nor hold 0")
    st = X.bmc.status()
    for key in ("flash", "state", "stalled", "host_off", "size", "offset", "done",
                "flash_size", "result", "error", "crc32", "flash_id", "sectors_written",
                "sectors_unchanged"):
        if key not in st:
            raise Fail(f"GET /nor has no {key}", "firmware")
    u, th, st = writing(image(X.long, seed=2), "http")
    try:
        want(409, turned_down("a second image"), "a second upload meanwhile")
        said("a job is already running", X.bmc.probe(), "nor probe meanwhile")
        if not no_hold:
            said("a job is already running", X.bmc.hold(5), "nor hold meanwhile")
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
    data = stripes(X.small)
    try:
        u = Upload(len(data), writes=False)
        try:
            code = u.answer(20)
        finally:
            u.close()
        if code != 409 or X.bmc.status()["host_off"]:
            raise Fail(f"POST /nor/write with the host on: HTTP {code}, expected 409 and a "
                       "status that says the host is not off", "firmware")
        why = X.bmc.probe()
        if why != "host is not off":
            raise Fail(f"`nor probe` with the host on: the BMC's shell says {why}, expected "
                       "`host is not off`", "firmware")
    finally:
        off = X.bmc.power("ForceOff")
    if not X.bmc.status()["host_off"]:
        raise Fail(f"the host is still on after Redfish ForceOff (HTTP {off})", "firmware")
    code, st = upload(data)
    expect_ok(data, code, st, "after the power off: ")
    return "host on: a write answered 409, a probe refused; host off again: a write works"


def held(now, what, n):
    """After a write that was cut at n bytes: the flash must hold now, the
    sectors of the cut image that were done and behind them the image from
    before. Sent as one image, it must leave nothing to write."""
    code, st = upload(now)
    expect_ok(now, code, st, "the sectors that were done and the image from before, sent as "
              "one image: ")
    if st["sectors_written"]:
        raise Fail(f"after {what} at {n} of {len(now)} bytes, {st['sectors_written']} "
                   "sectors held neither the new image up to there nor the image from "
                   "before behind it: the BMC wrote them when both were sent as one image")


def t_short(arg):
    """The sender closes in the middle of an image: the job fails, the
    sectors that were whole by then hold the image, and the others what
    they held."""
    before = image(X.small, seed=3)
    code, st = upload(before)
    expect_ok(before, code, st, "the image to begin with: ")
    data = image(X.small, seed=4)
    # Whole sectors, and half of the next one
    cut = len(data) // 2 // X.sector * X.sector
    u = Upload(len(data))
    try:
        u.send(data[:cut + X.sector // 2])
        st = started(u)
        # The BMC writes a sector when it has all of it
        end = time.monotonic() + 30
        while st["state"] != "idle" and st["done"] < cut and time.monotonic() < end:
            time.sleep(0.2)
            st = X.bmc.status()
    finally:
        u.close()
    st = X.bmc.wait_state(("idle",), 40)
    expect_failed(st, "upload ended early")
    if st["done"] != cut:
        raise Fail(f"the job ended at {st['done']} of {len(data)} bytes, and the sender had "
                   f"sent whole sectors up to {cut} when it closed")
    held(data[:cut] + before[cut:], "an upload that ended", cut)
    return (f"{st['error']} at {st['done']} of {len(data)} bytes; up to there the flash "
            "holds the image, and behind it what it held before")


def t_stall(arg):
    """The sender goes silent in the middle of an image: the BMC's web
    server closes a connection that brings nothing for 30 s, and the job
    ends with it."""
    data = image(X.small, seed=11)
    u = Upload(len(data))
    try:
        u.send(data[:len(data) // 2])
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
    """An image one byte larger than the flash, and one that does not fit
    at its offset, are turned down before any sector is written."""
    last = X.size - X.sector
    keep = image(X.sector, seed=8)
    code, st = upload(keep, last)
    expect_ok(keep, code, st, "the last sector, to begin with: ", last)
    for n, at in ((X.size + 1, 0), (2 * X.sector, last)):
        u = Upload(n, at, writes=False)
        try:
            # The BMC answers a piece of the body, once it knows the flash
            u.send(bytes(min(PIECE, n)))
            code = u.answer(40)
        finally:
            u.close()
        refused(code)
        st = X.bmc.wait_state(("idle",), 30)
        touched = st["done"] or st["sectors_written"] or st["sectors_unchanged"]
        if touched:
            X.dirty = True
        expect_failed(st, "image beyond the flash")
        if touched:
            raise Fail(f"{st['done']} bytes of an image of {n} bytes for {at:#x} were "
                       f"written before it was turned down: the flash has {X.size}",
                       "firmware")
        if code != 500:
            raise Fail(f"an image of {n} bytes for {at:#x} in a flash of {X.size} was "
                       f"answered HTTP {code}, expected 500", "firmware")
    code, st = upload(keep, last)
    expect_ok(keep, code, st, "the last sector, as before: ", last)
    if st["sectors_written"]:
        raise Fail("the last sector of the flash did not hold what it held before the two "
                   "images that were turned down")
    return (f"flash of {X.size} bytes: {X.size + 1} bytes answered 500, and {2 * X.sector} "
            f"at {last:#x} answered 500; the last sector was not touched")


def t_abort_writing(arg):
    """Abort in the middle of the upload: the job ends between two
    sectors, the sectors that were done hold the image, and the others
    what they held."""
    before = image(X.long, seed=5)
    code, st = upload(before)
    expect_ok(before, code, st, "the image to begin with: ")
    data = image(X.long, seed=6)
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
    done = st2["done"]
    if not done or done % X.sector or done >= len(data):
        raise Fail(f"the job says that it was aborted at {done} of {len(data)} bytes: not "
                   f"between two sectors of {X.sector} bytes")
    held(data[:done] + before[done:], "an abort", done)
    return (f"aborted at {done} of {len(data)} bytes, idle {took:.1f} s later, the upload "
            f"answered {code}; up to there the flash holds the image, and behind it what it "
            "held before")


def t_second(arg):
    """A second upload while one is on its way is turned away, and the
    first goes on."""
    data = image(X.small, seed=10)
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
    return f"second upload: HTTP {second}; the first: HTTP {code}, written"


def t_reboot(arg):
    """RESETS THE BMC in the middle of an upload, over Redfish; the flash
    must then answer again."""
    # Asked again: the look takes a policy that it could not read for disabled
    code, out = X.bmc.req("GET", "/redfish/v1/Systems/system")
    if X.auto_on or code != 200 or \
            json.loads(out).get("PowerRestorePolicy") != "AlwaysOff":
        raise Skip("auto power-on is enabled, or the BMC did not say: after its reset the "
                   "BMC would power the host "
                   "on, against a flash that holds test data. `config host auto_poweron "
                   "disable` first")
    data = image(X.long, seed=9)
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
                    raise Fail("no answer to GET /nor 90 s after the BMC was reset",
                               "gone") from None
                time.sleep(2)
        took = time.monotonic() - began
    finally:
        u.close()
        th.join(5)
    if st["state"] != "idle" or st["result"] != "none":
        raise Fail(f"after the reset the flash is {st['state']} and the last job "
                   f"{st['result']}: the BMC did not reset", "firmware")
    if X.con and not X.con.wait(BOOT, 5, mark):
        raise Fail("the BMC reset, and its console shows no boot banner", "tty")
    # The first job after a boot: it starts the flash driver again
    def ask():
        start(X.bmc.probe(), "nor probe")
        return X.bmc.wait_state(("idle",), 40, patient=True)

    st = ask()
    if st["result"] == "failed" and st["error"] == "no flash":
        st, found = second_probe(st, ask, True, "after the reset, ")
        if found:
            raise found
    if st["result"] != "ok":
        raise job_failed(st, "after the reset, ")
    data = stripes(X.small)
    code, st = upload(data)
    expect_ok(data, code, st, "the write after the reset: ")
    return (f"reset in mid-write, back after {took:.0f} s; then the flash answers and "
            "takes a write")


def t_pieces(arg):
    """A megabyte, or half of a smaller flash, in pieces, pieces:KIB each
    (64, or a quarter of the image where that is less): every piece a
    request with a Content-Range and the image's offset, as a browser has
    to send an image. The image starts inside a sector, so its pieces end
    inside sectors. A piece that is out of its turn and one for another
    offset are turned down, and the write goes on."""
    data = image(min(MIB, X.size // 2), seed=13)
    total = len(data)
    offset = X.sector // 3
    step = int(arg) * 1024 if arg else min(64 * 1024, total // 4)
    count = -(-total // step)
    u = None
    try:
        for i, at in enumerate(range(0, total, step)):
            X.status.step("sending pieces", i, count)
            part = data[at:at + step]
            u = Upload(len(part), offset, on=u.c if u else None,
                       piece=f"bytes {at}-{at + len(part) - 1}/{total}")
            u.send(part)
            code = u.answer()
            if at + step < total and code != 204:
                refused(code)
                raise Fail(f"piece {i + 1} of {count} was answered HTTP {code}, expected 204",
                           "firmware")
            if i == 0 and count > 2:
                # One that leaves a gap, and the next one for another
                # offset: each on a connection of its own
                third = min(step, total - 2 * step)
                for what, first, n, where in (
                        ("out of its turn", 2 * step, third, offset),
                        ("for another offset", step, step, offset + X.sector)):
                    o = Upload(n, where, writes=False,
                               piece=f"bytes {first}-{first + n - 1}/{total}")
                    try:
                        got = o.answer(20)
                    finally:
                        o.close()
                    if got != 409:
                        raise Fail(f"a piece {what} was answered HTTP {got}, expected 409",
                                   "firmware")
    finally:
        if u:
            u.close()
    refused(code)
    st = X.bmc.wait_state(("idle",), 60, patient=True)
    expect_ok(data, code, st, offset=offset)
    return (f"{count} pieces of {amount(step)} for {offset:#x}: 204 for each" +
            ("; one out of its turn and one for another offset: 409" if count > 2 else "") +
            "; written")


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
    nor = [o for o in out if o[0].startswith("nor")]
    worst = sorted(out, key=lambda o: -o[1] * 100 // max(o[2], 1))[:4]
    return (f"nor threads: {', '.join('%s %d of %d' % o for o in nor) or 'not named'}; "
            f"fullest: {', '.join('%s %d/%d' % o for o in worst)}")


def t_soak(arg):
    """The flash's test of other traffic beside a job, where the card test
    has handshakes: one-sector writes of changing data for soak:SECONDS
    (300), over the first megabyte of the flash, while requests on new
    connections ask for the status all the time. It runs with and without
    TLS: over HTTPS each of those requests is a TLS handshake, which takes
    the CPU from the writer. No write may fail, and none may take longer
    than 3 s."""
    seconds = int(arg or 300)
    over = threading.Event()
    asked = []

    def asker():
        while not over.wait(0.3):
            try:
                X.bmc.req("GET", "/nor")        # over HTTPS a TLS handshake
                asked.append(1)
            except NETERR:
                pass

    th = threading.Thread(target=asker, daemon=True)
    count, slowest = 0, 0.0
    # The connection that the jobs are watched on is made before the first
    # write is timed
    X.bmc.poll()
    began = time.monotonic()
    th.start()
    try:
        while time.monotonic() - began < seconds:
            X.status.step(f"{count} sectors written so far", int(time.monotonic() - began),
                          seconds)
            at = count % (min(MIB, X.size) // X.sector) * X.sector
            data = image(X.sector, seed=100 + count)
            what = f"write {count + 1}, at {at:#x}, beside {len(asked)} requests: "
            u = Upload(len(data), at)
            try:
                # From the first byte of the request to the end of the job.
                # Not the connections: each is a handshake of its own, so
                # the job is watched on one that is kept
                sent = time.monotonic()
                u.send(data)
                code = u.answer()
                st = X.bmc.poll()
                while st and st["state"] != "idle" and not st["stalled"] and \
                        time.monotonic() - sent < 30:
                    time.sleep(0.05)
                    st = X.bmc.poll()
                took = time.monotonic() - sent
            finally:
                u.close()
            refused(code)
            if not st or st["state"] != "idle":
                st = X.bmc.wait_state(("idle",), 60, patient=True)
            if st["result"] == "failed" and (code == 500 or
                                             ERRORS.get(st["error"]) == "driver"):
                raise Fail(f"{what}HTTP {code}, and the BMC says: {st['error']}", "load")
            expect_ok(data, code, st, what, at)
            if took > 3:
                raise Fail(f"{what}the write of one sector took {took:.1f} s, expected 3 s "
                           "at most", "load")
            count += 1
            slowest = max(slowest, took)
    finally:
        over.set()
        th.join(30)
    if not asked:
        raise Fail("no request on a new connection was answered while the writes ran",
                   "firmware")
    return (f"{count} one-sector writes in {seconds} s, the slowest in "
            f"{1000 * slowest:.0f} ms; {len(asked)} requests on new connections meanwhile")


TESTS = [
    ("probe", t_probe), ("interlock", t_interlock), ("zero", t_zero), ("unique", t_unique),
    ("reread", t_reread), ("client", t_client), ("erase", t_erase), ("hold", t_hold),
    ("shell", t_shell), ("sizes", t_sizes), ("loop", t_loop), ("http", t_http),
    ("hoston", t_hoston), ("short", t_short), ("toolarge", t_toolarge),
    ("abort_writing", t_abort_writing), ("second", t_second), ("pieces", t_pieces),
    ("stacks", t_stacks),
    ("soak", t_soak), ("stall", t_stall), ("reboot", t_reboot),
]
# A set is named where a test is. "board" validates a board and is what
# runs when nothing is named: its passes go over every sector of the
# flash, and it ends with erase, which leaves the flash blank. "firmware"
# is the regression of src/nor.c, the same on every board. "all" adds the
# tests that wait out a time limit of the BMC's; hold, which only waits,
# is in no set.
SETS = {
    "board": ("probe", "interlock", "zero", "unique", "reread", "client", "erase"),
    "firmware": ("probe", "shell", "sizes", "loop", "http", "interlock", "short", "toolarge",
                 "abort_writing", "second", "pieces", "client"),
    "all": ("probe", "interlock", "zero", "unique", "reread", "shell", "sizes", "loop",
            "http", "hoston", "short", "toolarge", "abort_writing", "second", "pieces",
            "stacks", "soak", "stall", "reboot", "client", "erase"),
}
SET_IS = {
    "board": "validates the boot flash path of a board; what runs when nothing is named",
    "firmware": "what the service does with requests, the same on every board: for a "
                "change to src/nor.c",
    "all": "every test but hold; hoston powers the host on, reboot resets the BMC",
}
# The tests of what the service does with requests: a failure there that
# nothing else explains is the firmware's
FIRMWARE = ("shell", "sizes", "loop", "http", "hoston", "short", "toolarge", "abort_writing",
            "second", "pieces", "stacks", "soak", "stall", "reboot")
# For the estimate: about the seconds each takes on a flash of 16 MiB,
# going by the stand-in of docs/nor-nucleo.md on 2026-12-11. Those of
# zero, unique, reread and erase are what a sector took there, for every
# sector of the flash: the module of that bench has 64 sectors that
# refuse their data, each of which ends a job, and a run there took
# three minutes more. hold, soak and stall wait for as long as they say
ABOUT = {"probe": 1, "interlock": 2, "zero": 108, "unique": 290, "reread": 55, "client": 22,
         "erase": 240, "hold": 60, "shell": 4, "sizes": 11, "loop": 25, "http": 5,
         "hoston": 2, "short": 4, "toolarge": 3, "abort_writing": 7, "second": 2,
         "pieces": 15, "stacks": 2, "soak": 300, "stall": 32, "reboot": 18}
# The passes over the whole flash: their time grows with its size
WHOLE = ("zero", "unique", "reread", "erase")
# The tests that write to the flash
WRITES = ("zero", "unique", "reread", "client", "erase", "shell", "sizes", "loop", "http",
          "hoston", "short", "toolarge", "abort_writing", "second", "pieces", "soak", "stall",
          "reboot")
# The tests that leave the flash alone: where only such are named, the
# look does not ask for one
NO_FLASH = ("hold",)
# The entries of ADVICE that are findings about the board
BOARD = ("no-flash", "cold", "part", "unsupported", "driver", "cells", "protected",
         "unstable", "changed", "stalled")


# ------------------------------------------------------------ explanations

LEASE = ("The BMC's console ({console}) prints the address of a lease when the BMC gets one: "
         "`New lease`, then `Address: a.b.c.d`.")
BANNER = ("The BMC's console ({console}): a boot banner means it reset. `Rebooting BMC` before "
          "the banner is a reboot the firmware made; nothing before it is a reset from "
          "outside, the button or the supply.")
KEPT = " The lines are in test-nor-console.log."
HOLD = ("`{run}{target} hold` keeps the mux turned to the BMC for a minute, the flash left "
        "alone, and writes nothing")
APART = "each side of U21 by itself: the mux passes nothing without its supply"
GIVEN = "The BMC has given the flash back to the SoC."
BACK = ("A reset of the BMC gives the flash back to the SoC: its mux is at the SoC from the "
        "BMC's boot on. ")
PARTIAL = ("Nothing in a flash says that it holds only part of an image: the sectors that "
           "were written hold the image, and the others what they held before. A write "
           "that ends before the BMC has written a sector leaves the flash as it was. ")
BROKEN = ("The sector that was in progress may be erased or half written, with the bytes "
          "around the image's in it. ")
DRIVER = ("The BMC's console ({console}) has the flash driver's own line before the one of "
          "the writer.")
SLOW = ("boards/tenstorrent/atlantis_slt_mcu/support/nor_slow.overlay, whose first lines "
        "say how a build takes it: the flash at 1 MHz and with softer edges, where the "
        "board has 8 MHz")

# What a failure means and what to check next, by a name that the test or
# the BMC's error picks: "means", then the checks on an Atlantis SLT
# ("slt") and those on the NUCLEO stand-in where they differ ("nucleo",
# and "nucleo_means" where the meaning does), the state things are left in
# ("now") and where the tree says so ("see": a file and a heading in it).
# Written from the hardware reference of the SLT, docs/nor.md,
# docs/nor-slt.md and docs/nor-nucleo.md, and from nothing else but the
# console lines of the firmware and of Zephyr's flash driver: a check or
# a meaning whose link to the failure those do not state says
# "(inferred)". No Atlantis board has run this yet.
ADVICE = {
    "name": dict(
        means="The name {name} does not resolve to an address.",
        slt=["Give the BMC's address instead. " + LEASE],
        see="docs/nor-slt.md, Before you start"),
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
        see="docs/nor-slt.md, Before you start"),
    "refused": dict(
        means="{host} is there, but nothing listens on port {port}: the BMC is still booting, "
              "or its web server is on another port.",
        slt=["Wait for `BMC boot complete` on the BMC's console and run this again.",
             "A firmware built with CONFIG_APP_HTTPS serves port 443 and one built without it "
             "port 80: the address alone asks 443, then 80, and `http://{name}` asks 80 alone, "
             "which needs --insecure either way."],
        see="docs/nor-slt.md, Before you start"),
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
              "the boot flash writer need the login of the user admin, as Redfish does.",
        slt=["--password-file F names a file that holds the password; without the option "
             "the test asks for it.",
             "A BMC whose settings were wiped has the default password of its build again: "
             "CONFIG_DEFAULT_ADMIN_PASSWORD in the build's .config, random unless the build "
             "set it."],
        see="docs/nor-slt.md, Before you start"),
    "no-service": dict(
        means="The BMC answers and has no /nor (HTTP 404): its firmware was built without the "
              "boot flash writer, which is there only where the devicetree has an enabled "
              "`wallabmc,nor` node, or without the writer's HTTP endpoints, which "
              "CONFIG_APP_NOR_HTTP builds.",
        slt=["Of the Atlantis images that of the SLT, atlantis_slt_mcu, has the writer: the "
             "node, `boot_nor`, is at the end of boards/atlantis_slt_mcu.overlay. The flash "
             "of an EVB has no power while its host is off, and its image has no writer."],
        nucleo=["The stand-in's image is the atlantis_slt_mcu one with the Nucleo overlays "
                "(docs/nor-nucleo.md, section 3)."],
        see="docs/nor.md, Boards, devicetree and Kconfig"),
    "redirect": dict(
        means="The BMC answers plain HTTP with a redirect: this firmware serves its "
              "endpoints over HTTPS, and port 80 only sends clients there.",
        slt=["Give the address without http:// in front."],
        see="docs/nor-slt.md, Before you start"),
    "stranger": dict(
        means="What answers at {url} does not answer as a BMC with the boot flash writer "
              "does: GET /nor gave neither the status nor a refusal of the password.",
        slt=["Is {host} the BMC? Its web interface is at the same address."],
        see="docs/nor.md, HTTP endpoints"),
    "host-on": dict(
        means="The host is on. The BMC takes the boot flash only while the host is off, and "
              "refuses host power on for the length of a job. Where the run had begun, the "
              "host was off at its start: somebody has powered it on since, or the BMC reset "
              "with auto power-on enabled.",
        slt=["Power the host off: `power off` in the BMC's shell, which is on its console "
             "({console}), or ForceOff over Redfish; the BMC logs `System Power State changed "
             "to: OFF`. Then run this again.",
             "A host that is on again after every reset of the BMC has auto power-on enabled: "
             "`config host auto_poweron disable`."],
        now="What the tests before this wrote, if any, is in the flash, and the SoC may have "
            "tried to boot from it.",
        see="docs/nor.md, What the BMC does during a write"),
    "power-busy": dict(
        means="The BMC did not take the job, and its flash was idle: a host power on or power "
              "off was running in it at that moment, or its SD card writer had a job, "
              "which holds host power for as long as it lasts: host power has one borrower "
              "at a time. The BMC also turns an upload down so, with HTTP 409, while another "
              "client's upload is on its way to it, where the boot flash writer did not "
              "start when the BMC booted, and after a host power off that did not complete.",
        slt=["Run this again in a few seconds, or once the SD card writer's job is over: "
             "`sd status` in the BMC's shell says whether it has one, and what it is doing.",
             "If it stays so: the boot log on the BMC's console ({console}) has `NOR init "
             "failed` where the writer did not start, a fault of the firmware or its "
             "devicetree.",
             "Or a host power off did not complete, and the BMC takes the host for neither "
             "on nor off. `power off` in its shell, and its console for why."],
        see="docs/nor.md, HTTP endpoints"),
    "busy": dict(
        means="The flash has a job that this run did not start: another client is writing "
              "it (scripts/nor-write.py, a second test, curl), or holds it for a "
              "measurement.",
        slt=["A write in progress ends by itself, and so does a hold, after ten minutes at "
             "most: run this again then.",
             "`nor abort` in the BMC's shell stops a job: only if it is yours to stop."],
        see="docs/nor.md, HTTP endpoints"),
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
        see="docs/nor-slt.md, The BMC's console and shell"),
    "part": dict(
        means="A flash answers, and the BMC could write it, but it is not the boot flash of "
              "an Atlantis SLT: U19 there, an MX25L12833F, answers with the ID c2 20 18 and "
              "has 16 MiB. The run writes nothing to a flash that it does not know.",
        slt=["Is {host} the board you mean? For the stand-in of docs/nor-nucleo.md say "
             "--nucleo: it takes any flash that the BMC writes, also one whose driver gives "
             "no ID, as a simulated flash.",
             "The ID in the result line against the marking of U19. An ID that is another "
             "one in every run is not another part: the signals are at fault (inferred), "
             "and `scripts/bringup/test-nor.py --explain unstable` has what to check."],
        now="Nothing was written. " + GIVEN,
        see="docs/nor-slt.md, Step 2: check that the flash answers"),
    "mux": dict(
        means="The BMC could not take the flash's mux for the job, and the job ended before "
              "it touched the flash. The writer holds the mux, `BootFlash`, on its route "
              "to the BMC through the firmware's mux subsystem (src/muxes.c), for every "
              "job, a hold too. `flash mux held` says that something else in the firmware "
              "holds the mux. `flash mux not routed` says that the mux subsystem could not "
              "put the mux on that route: its controller was not ready when the BMC "
              "booted, or a line could not be set. The lines are pins of the MCU. So both "
              "point at the firmware or its devicetree, and neither at the flash or its "
              "wiring (inferred).",
        slt=["`mux BootFlash` in the BMC's shell, which is on its console ({console}): the "
             "route chosen for the mux, where its lines are if that is another, and who "
             "holds it. With no job it ends `not routed by hand`, and during a job of the "
             "writer it has `on BMC for` and the flash's name before that.",
             "The BMC's console at the job, which test-nor-console.log keeps: `could not "
             "be held:` and a number is the writer's line. -16: the mux is held, and `mux "
             "BootFlash` names the holder. -19: the mux's controller was not ready when the "
             "BMC booted, and the boot log has `mux controller of route ... not ready` and "
             "`Muxes init failed`. Another number: a line could not be set, and a line of "
             "`muxes` before it says `route BMC failed`.",
             "Reset the BMC ({reset}), then `{run}{target} hold`: a hold takes the mux and "
             "needs no flash. A hold that fails the same way is the image's fault: "
             "scripts/run_qemu_ci.py holds a mux for a job on QEMU."],
        now="Nothing was written in that job. Where `mux BootFlash` says `lines on no "
            "route`, the BMC does not know where the mux is. Reset the BMC before the host "
            "is powered on: a power on tries the route again only where the mux's "
            "controller was ready when the BMC booted, and it starts the host either way, "
            "with a warning in the BMC's log where the mux is still on no route.",
        see="docs/nor.md, When a write fails or stalls"),
    "no-flash": dict(
        means="No flash answered the BMC. It turned the mux U21 to itself and started its "
              "flash driver, if no job had started it since the BMC booted. The driver "
              "starts by asking the flash for its parameter table, and a driver that has "
              "started is asked for the flash's ID: one that begins 00 or ff is no flash's. "
              "A mux that did not turn, a flash without supply or held in reset, a flash "
              "that the SoC's firmware left in a mode that single-line commands do not "
              "reach, and a break in the chip select, the clock or a data line look the "
              "same from here. Where the flash had answered before in this run, it has "
              "stopped answering.",
        nucleo_means="No flash answered the firmware. Its flash driver starts by asking the "
                     "flash for its parameter table, and a driver that has started is asked "
                     "for the flash's ID: one that begins 00 or ff is no flash's. Where the "
                     "flash had answered before in this run, it has stopped answering.",
        slt=["The ID in the result line: none means that the flash driver could not start; "
             "00 00 00 that nothing drives the flash's data output, PF9 at the MCU, which "
             "the MCU pulls down; ff ff ff that the line is held high.",
             DRIVER + " `SFDP magic ... invalid`: the driver asked for the parameter table "
             "and what came was none. `the ID reads ...` is the writer's, of a driver that "
             "had started." + KEPT,
             HOLD + ", with a flash or without. Measure then at U21: PE5 (QSPI_MUX_EN) low, "
             "PE6 and PE7 (IN1, IN2) high. The jumpers J57 and J58 strap IN1 and IN2, and "
             "the MCU's outputs must override them.",
             "With no job running, 3.3 V at the supply pin of U21, pin 8: the mux is on "
             "P3V3, as the flash is, a rail that is there whenever the board has 12 V.",
             "After the host has run, cycle the board's power and probe again: the flash "
             "keeps its supply while the host is off, and the BMC does not reset it.",
             "Power off, continuity of the chip select (PB6), the clock (PB2), the data to "
             "the flash (PF8) and from it (PF9), " + APART + ".",
             "With a scope, triggered on PE6 rising while `{run}{target} probe` runs: the "
             "chip select, the clock and both data lines, at the MCU and at the flash."],
        nucleo=["docs/nor-nucleo.md, section 4: 3.3 V across the module's VCC and GND, "
                "the leads of CS, CLK, DI and DO, and HOLD high at the chip.",
                "The ID in the result line: none or 00 00 00 where nothing drives DO, "
                "ff ff ff where DO is held high.",
                DRIVER + " `SFDP magic ... invalid`: the driver asked for the parameter "
                "table and what came was none."],
        now="A probe wrote nothing, and nor did a write that found no flash before its first "
            "sector. A write that says so behind its last sector had found one: what it "
            "wrote before the flash stopped answering is in the flash, and what it read "
            "back after that is not to be trusted. " + GIVEN,
        see="docs/nor-slt.md, Step 2: check that the flash answers"),
    "cold": dict(
        means="No flash answered the first probe, and one answered the next, two seconds "
              "later. Before the first, the BMC's status showed no job that had reached the "
              "flash: none had run since the BMC booted, or the last one was a hold or had "
              "failed before it knew the flash. So the first probe may have been the job "
              "that starts the BMC's flash driver, as the first probe or write after a boot "
              "does. In that job the mux is turned to the MCU before the driver drives the "
              "flash's pins: until then only pull-ups hold the flash's chip select, the "
              "board's R212 and R139 and the MCU's own at PB6, and a chip select that is not "
              "held high would explain a "
              "probe that fails (inferred). In the first look this does not stop the run: "
              "the flash driver has started, the tests run, and the look counts as failed.",
        nucleo_means="No flash answered the first probe, and one answered the next, two "
                     "seconds later. Before the first, the BMC's status showed no job that "
                     "had reached the flash. The first probe or write after a boot starts "
                     "the firmware's flash driver: until then the MCU does not drive the "
                     "module's chip select, and only a pull-up holds it. In the first look "
                     "this does not stop the run: the flash driver has started, the tests "
                     "run, and the look counts as failed.",
        slt=["A run whose look failed is no validation of the board, whatever its tests "
             "did. Run this again: the flash driver has started now, and a look that finds "
             "the flash at once passes.",
             "`bmc reboot` in the BMC's shell, then `{run}{target} probe`: does the first "
             "probe after every reset fail so? It is a finding about the board to write "
             "down, not a reason to stop.",
             HOLD + ": after a reset of the BMC, measure the chip select at the flash "
             "meanwhile. It must read high: the board's R139 at the flash and R212 at the "
             "MCU's pin hold it, with the MCU's own pull-up."],
        nucleo=["docs/nor-nucleo.md, section 2, rule 2: the pull-up of 10 kΩ from the "
                "module's CS to 3V3.",
                "Run this again: the flash driver has started now."],
        now="Nothing was written by the two probes. " + GIVEN,
        see="docs/nor-slt.md, Step 2: check that the flash answers"),
    "unsupported": dict(
        means="A flash answers, and it is not one that the BMC writes: the last byte of its "
              "ID is not the size that the BMC's flash driver has for it, as a power of two "
              "(18 for 16 MiB), or the driver does not report sectors of the size that the "
              "firmware was built for, 4 KiB (CONFIG_APP_NOR_SECTOR_SIZE), nor, for the SPI NOR "
              "driver, which erases 4 KiB whatever it reports, pages of a multiple of it.",
        slt=["The ID in the result line against the marking of the part: the flash of an "
             "Atlantis SLT answers c2 20 18.",
             "The BMC's console ({console}) has what the flash driver gave, in the line "
             "before the error: `N bytes in sectors of M, where the writer has sectors of "
             "S`, and `the ID reads ...` where the driver gave an ID." + KEPT,
             "An ID that is another one in every run is not a part: the signals are at "
             "fault (inferred), and `scripts/bringup/test-nor.py --explain unstable` has "
             "what to check."],
        now="Nothing was written in that job. " + GIVEN,
        see="docs/nor.md, When a write fails or stalls"),
    "driver": dict(
        means="The BMC's flash driver reported an error for a read, an erase or a write: the "
              "MCU's QUADSPI controller did not get a transfer done. That is not about what "
              "the flash holds: a flash that does not keep its data shows as `verify "
              "mismatch`. A driver that has given up on a controller that stays busy refuses "
              "every command from then on, and every later probe and write fails with `read "
              "failed`, until the BMC is reset. That is how the sources read.",
        slt=["Reset the BMC before anything else ({reset}), then `{run}{target} probe`: a "
             "flash that answers again was not the cause by itself.",
             DRIVER + " `Failed to send QSPI instruction` or `Failed to read data`, with the "
             "number of the controller's error in front; then the writer's `read at 0x... "
             "failed`, `erase at 0x... failed` or `write at 0x... failed`." + KEPT,
             "`{run}{target} soak` writes a sector at a time while other requests are "
             "served: a controller that fails only under load shows there.",
             "The known cause of a controller that is left busy is a read of its "
             "memory-mapped window by the CPU, which the devicetree node `quadspi_memory` "
             "makes the MPU refuse (boards/atlantis_slt_mcu.overlay says why). "
             "docs/nor-nucleo.md, section 6, has what an image without it did, "
             "with an earlier form of the writer."],
        now=BROKEN + GIVEN,
        see="docs/nor.md, When a write fails or stalls"),
    "cells": dict(
        means="A sector did not read back as it was written, and the flash driver had "
              "reported no error: the BMC reads every sector back because the driver reports "
              "neither a failed erase nor a flash that is write-protected. In a pass over "
              "the whole flash the test sent such a sector once more by itself, and it "
              "failed again, while other sectors took their data: cells that do not program "
              "or do not erase, or a range of the flash that is protected.",
        slt=["Which sectors: the result line has their ranges, and the log all of them, in a "
             "line that starts `refused:`. Run the test again: the same sectors every time "
             "are the flash's own, other sectors every time are the signals (inferred). "
             "`scripts/bringup/test-nor.py --explain unstable` has what to check for "
             "those.",
             "The BMC's console ({console}) has the address of each: `verify mismatch at "
             "0x...`." + KEPT,
             "The block protection bits in the flash's status register protect a range of "
             "it. The BMC never writes that register, so bits that are set stay set."],
        nucleo=["docs/nor-nucleo.md, section 4: a used module can have block protection "
                "bits set, or cells that no longer program.",
                "The same sectors in every run are the module's own: another module, or "
                "keep clear of them."],
        now="A sector that did not take its data may hold neither the old data nor the "
            "new. " + GIVEN,
        see="docs/nor-slt.md, When a test fails"),
    "protected": dict(
        means="The flash takes commands and keeps no data, or none of it reads back right: "
              "the two look the same from here. No sector was written in this run: the "
              "first sectors of this pass failed their read-back, each of them twice, and "
              "so did the last sector of the flash.",
        slt=["The block protection bits in the flash's status register: the BMC never "
             "writes that register, so bits that are set stay set, and a flash that is "
             "protected takes every command and changes nothing.",
             "The flash's write-protect and reset pins, which PF7 and PF6 of the MCU reach "
             "through the mux: their levels during a write, with a scope. The QUADSPI "
             "drives PF7 low and PF6 high from the first probe or write on: docs/nor-slt.md, "
             "Questions to ask first, question 2.",
             "Signals that read back wrong look the same. A build with nor_slow.overlay, the "
             "flash at 1 MHz, tells the two apart (inferred): `scripts/bringup/test-nor.py "
             "--explain unstable` has it."],
        nucleo=["docs/nor-nucleo.md, section 4: block protection bits that are set, as "
                "on a used chip. Clear them with a programmer, or use another module.",
                "Its section 2, rule 4: WP and HOLD must be high at the module."],
        now="A flash that is protected holds what it held. One that is not holds neither "
            "the old data nor the new in the sectors that were tried. " + GIVEN,
        see="docs/nor-slt.md, When a test fails"),
    "unstable": dict(
        means="The flash did not answer the same way twice: a sector failed its read-back "
              "and took the same data when it was sent once more, two reads of bytes that "
              "no write had touched differed (`unstable read`), or the flash's ID or size "
              "changed from one probe to the next. A fault that moves is in the signals, "
              "not in the flash's cells (inferred).",
        slt=["A build with " + SLOW + ". A board that passes with it has a problem of its "
             "signals, not of its flash (inferred).",
             "With a scope while `{run}{target} zero` runs: the clock (PB2) and the data "
             "lines (PF8, PF9), at the MCU and at the flash.",
             "Run the test again and compare where it fails: the result line has the "
             "sectors."],
        nucleo=["docs/nor-nucleo.md, section 2, rule 5, and the table of section 4: "
                "shorter leads of one length and the second ground lead, then "
                "nor_slow.overlay, then a resistor in series with the clock."],
        now="A sector that failed its read-back twice may hold neither the old data nor the "
            "new. " + GIVEN,
        see="docs/nor-slt.md, When a test fails"),
    "changed": dict(
        means="Sectors did not hold the data that had been written to them before, and the "
              "BMC has written them again: it writes every sector that differs from the "
              "image it is sent. The flash lost data, a read went wrong, or something else "
              "has written the flash in between: the three look the same from here.",
        slt=["For reread: was unique the last test that wrote the flash? After any other "
             "one the flash holds other data, and reread fails so.",
             "`{run}{target} unique reread`, without a power cycle between them: sectors "
             "that differ again, in other places each time, point at the signals, not at "
             "the flash (inferred): `scripts/bringup/test-nor.py --explain unstable`.",
             "After a power cycle of the board: did the host stay off? A host that has "
             "started has the flash, and may write to it (inferred)."],
        now="The BMC has written those sectors again: they hold what the test sent. " +
            GIVEN,
        see="docs/nor-slt.md, Step 4: power cycle and reread"),
    "stalled": dict(
        means="A job stood still: the BMC reports one stalled when it has not moved for "
              "15 s, and the test then waited {stall} s for it to go on. The BMC's flash "
              "driver waits for the flash to say that it is ready, without a time limit: a "
              "flash that stops answering in the middle of an erase or a write keeps its "
              "job for good, and `nor abort` does not end it. The BMC still has the flash: "
              "host power on is refused.",
        slt=["Before the reset, with a scope: the flash's data output, PF9 at the MCU, "
             "which the driver keeps asking. The MCU pulls that line down, so a flash that "
             "is disconnected reads as ready: one whose output stays high stalls a job.",
             "Only a reset of the BMC ends it ({reset}). It gives the flash back to the "
             "SoC. See first that auto power-on is disabled, with `config show` in the "
             "BMC's shell: a BMC that is reset with it enabled powers the host on, whatever "
             "the flash holds.",
             "Then `{run}{target} probe`: a flash that answers again was not the cause by "
             "itself."],
        nucleo=["Only a reset of the BMC ends it ({reset}).",
                "docs/nor-nucleo.md, section 2: the module's supply and its leads."],
        now="Until the reset the BMC has the flash. " + BROKEN.rstrip(),
        see="docs/nor-slt.md, If a job is stuck"),
    "interlock": dict(
        means="The BMC did not refuse a host power on while it had the boot flash: a power "
              "on puts a running SoC beside a mux that is turned to the BMC. Where the host "
              "had come on, the test asked for a power off at once. The refusal is the "
              "firmware's, src/power.c: this is a fault of the firmware, not of the board. "
              "The run stops here, and the tests that follow are not run: they would write "
              "a flash that a running SoC may have.",
        slt=["`power state` in the BMC's shell, and `power off` if the host is on.",
             "Do not write a flash on this firmware until it is understood: "
             "scripts/run_qemu_ci.py checks the refusal on QEMU."],
        see="docs/nor.md, What the BMC does during a write"),
    "load": dict(
        means="While requests on new connections were being served, the write of one "
              "sector failed with an error of the flash driver, took longer than 3 s, or "
              "had its upload given up by the BMC. The writer's thread has the lowest "
              "priority in the BMC, and the flash's controller has to get its transfers "
              "done while the network keeps the CPU.",
        slt=["Reset the BMC before anything else ({reset}), where the error was the flash "
             "driver's: a driver that has given up refuses every later job.",
             "A fault of the firmware, not of the board, on a board that passes zero, "
             "unique and erase (inferred): docs/nor-nucleo.md, section 6, has what an "
             "image without the MPU region over the QUADSPI's memory-mapped window did "
             "under such a load, with an earlier form of the writer."],
        now=PARTIAL + GIVEN,
        see="docs/nor-nucleo.md, 6. What it measured"),
    "upload": dict(
        means="The image did not reach the BMC whole: the connection it was uploaded on "
              "ended before the image did, brought nothing more for a minute, or brought "
              "other bytes than were sent, which the CRC-32 the BMC works out over what it "
              "receives shows. The BMC's web server closes a connection that is silent for "
              "30 s. That is the network between this computer and the BMC, or the BMC's "
              "network stack: the flash has no part in it.",
        slt=["`ping {host}` while a write runs, and the BMC's console ({console}) for "
             "`Failed to obtain RX buffer`, which is its Ethernet driver dropping frames." +
             KEPT,
             "Whatever else talks to the BMC at the same time: its web server has one "
             "thread, and an upload shares it with every browser and script."],
        now=PARTIAL + GIVEN,
        see="docs/nor.md, When a write fails or stalls"),
    "slow": dict(
        means="The BMC gave the upload up (HTTP 500) because the flash did not take the "
              "data the BMC had for it within 5 s: the BMC's web server serves nobody else "
              "while it waits for the flash, so it does not wait for longer. Nothing else "
              "failed, and the job ended only because its image stopped coming. A sector "
              "took seconds to erase or to write, where the module of the stand-in took a "
              "fraction of a second with an earlier form of the writer (docs/nor-nucleo.md, "
              "section 6).",
        slt=["Run the test again: a pause that does not come back was the flash's own "
             "business.",
             "`{run}{target} zero unique` has the time for a sector in its result lines.",
             "The BMC's console ({console}) for what else kept the BMC busy at that "
             "moment." + KEPT],
        now=PARTIAL + GIVEN,
        see="docs/nor.md, When a write fails or stalls"),
    "reset": dict(
        means="The BMC reset during the test, which no part of the test asked for: its "
              "console shows a boot banner, or its status shows no job where one was "
              "running.",
        slt=[BANNER + " `Halting system!` and no banner is a BMC that stopped on a fatal "
             "error and stays so until it is reset." + KEPT,
             "A reset from outside during a job: the button B3, or the board's supply."],
        nucleo=[BANNER + KEPT],
        now=BROKEN + BACK + "A BMC with auto power-on enabled then powers the host on, "
            "whatever the flash holds.",
        see="docs/nor-slt.md, When a test fails"),
    "gone": dict(
        means="The BMC stopped answering over the network in the middle of the run.",
        slt=["`ping {host}`; the link LEDs at J20; the LED DS3 for 12 V.",
             BANNER + KEPT,
             "A BMC that still pings and takes no HTTPS connection: its web server has no "
             "connection left, or no memory for another TLS session, as when browsers hold "
             "them. Close them and run this again."],
        nucleo=["`ping {host}`; the Nucleo's USB power.", BANNER + KEPT],
        now="Not known: the BMC does not say. If a job was running, the BMC may still have "
            "the flash.",
        see="docs/nor-slt.md, When a test fails"),
    "aborted": dict(
        means="The job ended `aborted` and this test had not asked for that: somebody else "
              "did, with `nor abort` in the BMC's shell.",
        slt=["Another test, or somebody at the BMC's console: stop it and run this again."],
        now=PARTIAL + GIVEN,
        see="docs/nor.md, Writing an image"),
    "client": dict(
        means="scripts/nor-write.py, the tool an image is written with, failed, and the BMC "
              "reports no failed job of its own: its message is in the result line.",
        slt=["Run it by hand as README.md, \"Writing the boot flash\", says, with an image "
             "of your own.",
             "Where the test's own uploads work and the tool's does not, the tool and the "
             "firmware disagree: a fault of one of them, not of the board."],
        see="docs/nor.md, Writing an image"),
    "firmware": dict(
        means="The BMC did not answer a request as src/nor.c and src/nor_http.c answer it, "
              "and nothing it said explains that otherwise: the firmware and the test "
              "disagree.",
        slt=["Do the firmware and this test come from the same tree? The test is written "
             "for the firmware beside it.",
             "`{run}{target} firmware` goes through what the service does with requests; "
             "the log has what the BMC answered here."],
        see="docs/nor-slt.md, Other ways to run the test"),
    "log": dict(
        means="No explanation fits what happened.",
        slt=["The log has every line of the run, and what the BMC printed is beside it, in "
             "test-nor-console.log."],
        see="docs/nor-slt.md, The log"),
    "testbuild": dict(
        means="nor hold is a command of the board validation build, CONFIG_APP_BOARD_TEST, "
              "and this image has no such command.",
        slt=["Build the BMC as the board's test variant, atlantis_slt_mcu/stm32f746xx/test, "
             "and flash that for the hold. The other steps run on either build."],
        see="docs/board-test.md, The test build"),
}


def explain(key, logged=(), again=None, start=False):
    """Under a failure: what the BMC's console logged, then the entry of
    ADVICE. again: the test under which this run has printed that entry
    already. start: nothing has been written yet, so there is no state to
    speak of."""
    nucleo = getattr(X, "nucleo", False)
    v = dict(name=X.name, host=X.host, port=X.port, url=X.url, target=X.target,
             tty=X.tty or "DEV",
             stall=f"{getattr(X, 'stall_wait', 30):.0f}",
             reset="`bmc reboot` in its shell, or " +
                   ("the black reset button" if nucleo else "the button B3"),
             console="the ST-LINK's serial port" if nucleo
                     else "channel C of the USB bridge behind the USB-C port J39, 115200 8N1",
             run="scripts/bringup/test-nor.py " + ("--nucleo " if nucleo else "") +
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
        # The stand-in has no mux and no SoC
        now = now.replace(GIVEN, "").replace(BACK, "").replace(" to the SoC", "").strip()
    if now and not start:
        tell("     Now: ", now.format(**v), 9)
    file, _, heading = a["see"].partition(", ")
    say(f"     See: {file}, \"{heading}\"")


# ----------------------------------------------------------------- the run

def first_look(told, names):
    """Before anything is written: is the BMC there with the boot flash
    writer, the host off, the flash free, and does the flash answer. Adds
    to told what was found. Raises Setup where the run is not ready to
    start and Fail where the flash path does not work. A flash that only
    the probe that may have started the flash driver did not find is no
    reason to stop: its Fail is left in X.cold."""
    try:
        code, out = X.bmc.req("GET", "/nor")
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
        raise Setup("no-service", f"{X.host} answers and has no /nor: HTTP 404")
    if code in (301, 302, 303, 307, 308):
        raise Setup("redirect", f"{X.host} answers on port {X.port} with a redirect: "
                    f"HTTP {code}")
    try:
        st = json.loads(out) if code == 200 else None
        name = st["flash"]
        st["state"], st["stalled"], st["host_off"], st["result"], st["flash_size"]
    except (ValueError, KeyError, TypeError):
        raise Setup("stranger", f"GET /nor at {X.url} answered HTTP {code} and no status of "
                    "the boot flash writer") from None
    told.append(f"{X.host} answers on port {X.port} and takes the password")
    # Is the console this BMC's: it logs a request that it turns down, and
    # this one it turns down before anything is written
    mark = X.con.mark()
    u = Upload(SECTOR, writes=False, piece=f"bytes 0-{SECTOR - 1}")
    try:
        code = u.answer(20)
    finally:
        u.close()
    if not X.con.wait(r"NOR write: bad content-range", 5, mark):
        if code == 409:
            # The web server turned it away itself: another client's upload has
            # the resource, and the writer saw and logged nothing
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
            # Left by an earlier run: it may still go on, and end
            try:
                X.bmc.stalled(st)
            except Fail as e:
                raise Setup("stalled", f"a job was left in the BMC: {e}") from None
            time.sleep(3)
            waited = time.monotonic() - began
            st = X.bmc.status()
            continue
        if time.monotonic() - began > 75:
            raise Setup("busy", f"the flash was {st['state']} for 75 s: somebody else's job")
        # Somebody else's job: a short one is over soon
        X.status.step(f"the flash is {st['state']}: waiting up to 75 s for it to be free")
        time.sleep(3)
        waited = time.monotonic() - began
        st = X.bmc.status()
    if not st["host_off"]:
        raise Setup("host-on", "the BMC says the host is not off")
    told.append(f"{version}flash {name}: idle, the host is off" +
                (f" (the flash was busy for the first {waited:.0f} s)" if waited else ""))
    if all(item.partition(":")[0] in NO_FLASH for item in names):
        told.append(f"no flash is asked for: {' '.join(names)} leaves it alone")
        return None
    # Only a boot leaves the BMC with no job to report. And a probe or a
    # write that reaches the flash sets flash_size, which the start of any
    # job clears: at 0 the last job did not reach the flash, or there was
    # none, and this probe may be the one that starts the BMC's flash driver
    fresh = st["result"] == "none"
    first = st["flash_size"] == 0

    def look():
        for tries in range(5):
            why = X.bmc.probe()
            if why != "host power operation in progress":
                break
            time.sleep(2)
        if why == "host power operation in progress":
            raise Setup("power-busy", f"the BMC did not take a probe in five tries: {why}")
        if why is not None:
            raise Setup(TURNED_DOWN.get(why, "firmware"),
                        f"the BMC did not take a probe: {why}")
        return X.bmc.wait_state(("idle",), 40, patient=True)

    X.status.step("probing the flash")
    st = look()
    if st["result"] == "failed" and st["error"] == "no flash":
        st, found = second_probe(st, look, first)
        if found and found.advice != "cold":
            raise found
        # A finding, and no reason to stop: the look counts as failed, and
        # the run goes on with a flash driver that has started
        X.cold = found
    if st["result"] != "ok":
        raise job_failed(st)
    # A probe writes nothing: what a status counted before it was of a job
    # before this run
    X.written = False
    # The sector: the shell says how many the flash has
    m = re.search(r", (\d+) sectors", X.bmc.said or "")
    count = int(m.group(1)) if m else 0
    if count < 4 or st["flash_size"] % count:
        raise Fail(f"`nor probe` says `{X.bmc.said}` and GET /nor a flash of "
                   f"{st['flash_size']} bytes: no size of a sector follows from the two, or "
                   "the flash has fewer than the four sectors that the tests need",
                   "firmware")
    if not X.nucleo and (st["flash_id"], st["flash_size"]) != SLT:
        raise Fail(f"a flash answers: {flash(st)}. The boot flash of an Atlantis SLT "
                   f"answers {SLT[0]} and has {SLT[1]} bytes", "part")
    X.id, X.size, X.sector, X.flash = st["flash_id"], st["flash_size"], \
        st["flash_size"] // count, flash(st)
    # The images of the tests of the service: a few sectors, and one that
    # is long enough for requests to come in between
    X.small = min(4 * X.sector, X.size // 2)
    X.long = min(64 * X.sector, X.size)
    told.append("a flash answers" + (" the second probe" if X.cold else "") +
                f": {X.flash}, in sectors of {X.sector} bytes" +
                ("" if X.cold or not first else
                 "; it is the first job since the BMC booted" if fresh else
                 "; the job before it had not reached the flash"))
    return st


def settle():
    """After a test: the flash must be idle again. Returns the entry of
    ADVICE and the words for what stops the run, or None, and the status
    of the flash once it is idle."""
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
        # A job that stands still is waited for as long as it may still go on
        return None, X.bmc.wait_state(("idle",), 100, poll=1)
    except Fail as e:
        # advice False, a console that was lost, stays False: no entry is printed
        return ("firmware" if e.advice is None else e.advice,
                f"the flash did not come back to idle: {e}"), None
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
    ap.add_argument("--nucleo", action="store_true",
                    help="the board is the NUCLEO-F756ZG stand-in of\n"
                         "docs/nor-nucleo.md: any flash that the BMC writes is\n"
                         "taken, also one whose driver gives no ID, as a simulated\n"
                         "flash, and what to check is worded for its wiring")
    ap.add_argument("--yes", action="store_true",
                    help="do not ask before the flash is overwritten")
    ap.add_argument("--password-file", metavar="F",
                    help="file with the admin password; without it, asked for")
    ap.add_argument("-k", "--insecure", action="store_true",
                    help="reach the BMC insecurely: over http, the password in the\n"
                         "clear, or over https without checking its certificate")
    ap.add_argument("--cafile", metavar="PEM",
                    help="the CA certificate to check the BMC's against, in place\n"
                         "of the system's")
    ap.add_argument("--tty", metavar="DEV",
                    help="the BMC's serial console: the shell's nor commands are\n"
                         "typed there, and what the BMC prints is read")
    ap.add_argument("--stall-wait", type=float, default=30, metavar="S",
                    help="seconds to wait for a job that the BMC reports stalled to\n"
                         "go on (30: the flash driver has no time limit of its\n"
                         "own, and a job that still stands then is taken for stuck)")
    ap.add_argument("--log-dir", metavar="DIR",
                    help="keep test-nor-results.log and test-nor-console.log there,\n"
                         "appended to; without it, in a new temporary directory")
    a = ap.parse_intermixed_args()

    X.nucleo = a.nucleo
    X.tty = a.tty
    X.stall_wait = a.stall_wait
    X.con = None
    table = dict(TESTS)
    if a.list:
        list_tests()
        return 0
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
        ap.error("the BMC's address is missing: test-nor.py --tty DEV ADDRESS validates the "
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
                if name not in ("probe", "hold", "loop", "pieces", "soak") or int(arg) < 1:
                    raise ValueError
            except ValueError:
                ap.error(f"{item}: {name} takes " +
                         ("a number, as --list says" if name in
                          ("probe", "hold", "loop", "pieces", "soak")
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
        X.log_dir = a.log_dir or tempfile.mkdtemp(prefix=time.strftime("test-nor-%Y%m%d-%H%M%S-"))
        X.results = open(os.path.join(X.log_dir, "test-nor-results.log"), "a")
    except OSError as e:
        # Nothing was tried: not the status of a failed test
        print(f"=== NOT READY: the log directory {e.filename}: {e.strerror}")
        return 3
    X.status = Status()
    X.where = "the flash module" if X.nucleo else "the boot flash"
    X.keys = []             # (test, entry of ADVICE) for each explanation given
    X.dirty = False         # the test in progress may have written to the flash
    X.wrote = []            # the tests of which that is so
    X.written = False       # the BMC has written a sector in this run
    X.blind = False         # the run ended before the BMC said what its last job wrote
    X.blank = False         # erase has left the flash blank, and nothing wrote since
    X.cold = None           # the look's finding of a flash that its first probe missed
    X.size = 0              # bytes of the flash, once the look knows it
    X.reboots = False       # the test in progress resets the BMC itself
    X.auto_on = False       # the BMC powers the host on whenever it boots
    tell("=== ", f"{time.strftime('%F %T')} test-nor {a.bmc}, the boot flash path of "
         f"{'the NUCLEO-F756ZG stand-in' if a.nucleo else 'an Atlantis SLT board'}: "
         f"{' '.join(todo)}")
    say(f"    Log: {os.path.join(X.log_dir, 'test-nor-results.log')}")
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
            X.con = Console(X.tty, os.path.join(X.log_dir, "test-nor-console.log"))
        except ImportError:
            raise Setup(None, "the console needs pyserial: pip install pyserial") from None
        except OSError as e:
            raise Setup(None, f"the console {X.tty}: {e.strerror or e}") from None
        mark = X.con.mark()
        X.status.begin("look", f"asking {X.host}")
        try:
            first_look(told, todo)
        finally:
            X.bmc.drop()
            X.status.end()
            for line in told:
                tell("  ok    ", line)
        if X.cold:
            # The flash driver has started and the flash answers: the tests
            # run, and the look counts as failed
            tell(f"FAIL {'look':<16} {time.monotonic() - began:6.1f} s  ",
                 f"{X.cold}. The run goes on, and this look counts as failed", 32)
            explain("cold", logged=console_errors(X.looked), start=True)
            done.append(("FAIL", "look"))
            X.keys.append(("look", "cold"))
        if X.auto_on:
            tell("  note  ", "auto power-on is enabled: whenever the BMC is reset it powers "
                 "the host on, whatever the flash holds. `config host auto_poweron "
                 "disable` in its shell turns that off")
    except Setup as e:
        return not_ready(e)
    except Fail as e:
        if e.advice is False and X.con and X.con.lost:
            # Not the board's and not the BMC's: the run has lost its console
            return not_ready(Setup("tty", str(e)))
        X.status.end()
        detail, key = str(e), e.advice or "log"
        if X.cold:
            # Two findings of one look: the first is said with the second
            detail = f"{X.cold}; and then: {detail}"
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
    # A hold and a soak last as long as they are asked to, and a pass over
    # the flash as long as the flash is large
    seconds = sum(int(arg) if name in ("hold", "soak") and arg else
                  ABOUT[name] * (X.size / SLT[1] if name in WHOLE else 1)
                  for name, _, arg in (item.partition(":") for item in todo))
    tell("To run: ", f"{' '.join(todo)}. About "
         f"{'a minute' if seconds < 90 else f'{round(seconds / 60)} minutes'}"
         ", going by what a flash module on the stand-in took: no Atlantis board has been "
         "timed.")
    if "hoston" in names:
        say("hoston POWERS THE HOST ON, and off again.")
    if "reboot" in names:
        say("reboot RESETS THE BMC.")
    if writes:
        tell("", f"{X.where.upper()} WILL BE OVERWRITTEN with test data. Nothing puts back "
             "what it held." + (" erase comes last and leaves it blank."
                                if writes[-1].partition(":")[0] == "erase" else ""))
        say("Host power on is refused while a job runs.")
        if not a.yes:
            if not sys.stdin.isatty():
                return not_ready(Setup(None, "this run overwrites the flash and there is no "
                                       "terminal to ask on: say --yes"))
            try:
                answer = input(f"Overwrite {X.where} of the board at {X.host}? "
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
            # No connection is kept from one test to the next: the BMC has
            # few of them
            X.bmc.drop()
            if verdict != "SKIP":
                X.status.step("waiting for the flash to be idle")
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
                X.blank = False
                # No status was asked for behind what this test last sent
                X.blind = True
            return finish(done, todo[i + 1:], began, None)
        X.status.end()
        tell(f"{verdict} {item:<16} {time.monotonic() - t0:6.1f} s  ", detail, 32)
        done.append((verdict, item))
        if X.dirty:
            X.wrote.append(name)
            # A flash that erase left blank is no longer so, unless this
            # test was that erase
            X.blank = name == "erase" and verdict == "PASS"
        if verdict == "FAIL":
            if advice is not False:
                key = advice or ("firmware" if name in FIRMWARE else "log")
                explain(key, logged, explained.get(key))
                explained.setdefault(key, name)
                X.keys.append((item, key))
            # The tests that follow say more about the same flash, unless
            # the BMC has stopped answering or holds a job that is stuck
            if after:
                stopped = "the BMC does not answer as it should"
                # What its last job wrote, or still writes, it has not said
                X.blind = True
                break
            # Or it lets the host be powered on during a job: nothing more
            # is written to a flash that a running SoC may have
            if advice == "interlock":
                stopped = "the BMC did not refuse a host power on during a job"
                break
    return finish(done, todo[len([d for d in done if d[1] != "look"]):], began, stopped)


def finish(done, left, began, stopped, ready=True):
    """The end of a run: what was not run, the result, what the flash
    holds now, what this run cannot see. Returns the exit status: 0 if the
    look and every test passed, 1 if the look or a test failed, 3 if
    nothing failed and the run was not ready to start or left something
    out, 130 if it was interrupted."""
    if X.con:
        X.con.close()
    failed = [item for verdict, item in done if verdict == "FAIL"]
    skipped = [item for verdict, item in done if verdict == "SKIP"]
    cut = [item for verdict, item in done if verdict == "STOP"]
    passed = [item for verdict, item in done if verdict == "PASS"]
    wrote = list(dict.fromkeys(X.wrote))
    names = [item.partition(":")[0] for item in passed]
    valid = not (failed or cut) and all(test in names for test in SETS["board"])
    run = (f"scripts/bringup/test-nor.py {'--nucleo ' if X.nucleo else ''}"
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
                     "and a hold that was this run's, and gives the flash back. "
                     f"`{run} probe` says whether it has: it waits for a flash "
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
             f". `scripts/bringup/test-nor.py {'--nucleo ' if X.nucleo else ''}--explain` with "
             "such a name prints it again." +
             ("" if X.nucleo else " What to check comes from the documents, not from a board "
              "that failed: take it as a start."))
    # What the flash holds now
    if not wrote:
        tell("    ", "Nothing was written to the flash.")
    elif X.blank:
        tell("    ", "The flash is blank: erase has left every sector of it at ff.")
    elif not X.written and not X.blind:
        tell("    ", f"The BMC wrote no sector of the flash in this run: {' '.join(wrote)} "
             "sent it data, and it holds what it held" +
             (", unless a sector that did not read back right has changed." if failed or cut
              else "."))
    else:
        # A run that was cut short, or whose BMC went away, has not heard
        # what the last job wrote
        tell("    ", (f"The flash holds test data, from {' '.join(wrote)}." if X.written else
                      f"The flash may hold test data, from {' '.join(wrote)}: the run ended "
                      "without the BMC's word on what its last job wrote.") +
             (" A write that did not end well has left the sectors that it had written, "
              "and nothing in the flash says that the rest of its image is missing."
              if failed or cut else ""))
    if valid and not X.nucleo:
        tell("    ", "That is the BMC's side of the boot flash path. Four things this run "
             "cannot see, and docs/nor-slt.md, \"What a pass does not show\", says how to "
             "check each: that the mux gives the flash back to the SoC, what the flash's "
             "write-protect and reset pins do while the BMC has it, that the flash keeps "
             "its data without power, and that the SoC boots from what the BMC wrote.")
    if ready and passed and not (failed or cut or valid):
        # A PASS of something else must not read as a board that is validated
        tell("    ", "This was not the validation of the board: that is every test of "
             f"`{run}`, passed in one run.")
    if wrote and not X.nucleo:
        tell("    ", "The boot images are to be written before the host is powered on: "
             "scripts/nor-write.py.")
    if hasattr(X, "log_dir"):
        say(f"    Log: {os.path.join(X.log_dir, 'test-nor-results.log')}")
    return 130 if cut else 1 if failed else 3 if not ready or skipped or left else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
