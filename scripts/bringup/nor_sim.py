#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""nor_sim.py [options] [FAULT ...]

A simulated board with the boot flash writer, for trying
scripts/bringup/test-nor.py and scripts/nor-write.py without a board, and
for seeing what they say about a faulty one. It answers the writer's HTTP
endpoints, on 127.0.0.1 only and over plain HTTP, over a flash that it
keeps in RAM or in a file, and the nor commands of the BMC's shell on a
pseudo-terminal that is its console. scripts/bringup/run_nor_selftest.py
runs the test against it. docs/nor-slt.md, "Try it without a board", says
more. It also answers what scripts/bringup/board-test.py asks a board
first, vpd show and gpio devices, and the board validation build's nor
fill, whose data test_data() of test-sd.py makes:
scripts/bringup/run_board_selftest.py runs that script's nor group
against it.

It does not run the firmware, which is tested on QEMU by
scripts/run_qemu_ci.py and scripts/run_qemu_nor.py. src/nor.c is the
authority: this follows it state for state and error for error, and knows
nothing of a real board's timing or wiring.

    nor_sim.py                      a healthy Atlantis SLT with its boot
                                    flash, password sim
    nor_sim.py no-flash             the same board with a flash that does
                                    not answer
    nor_sim.py --nucleo verify=0x184000+3

It prints the name of its console. Then, in another terminal, with that
name for TTY:

    scripts/bringup/test-nor.py --tty TTY --insecure http://127.0.0.1:8481

A FAULT is a name, some with =VALUE:

    host-on        the host is on: every job is refused
    power-busy     a host power operation is in progress, whenever asked
    busy           another client holds the flash, for a measurement
    no-service     this firmware has no boot flash writer: no /nor
    production     the production image: no nor hold and no nor fill,
                   which are the test build's, and the shell prints the
                   help of nor for them
    https-only     this firmware serves HTTPS, and answers here only with
                   a redirect to it
    auto-on        auto power-on is enabled, until the shell's config host
                   auto_poweron disable: the host is on after a reset
    auto-unsaved   config host auto_poweron disable says it is done, and
                   the flash keeps the setting it had: its save failed
    no-storage     the config storage did not mount: config show -f says
                   there is none, and nothing is saved
    mux-held       something else in the firmware holds the flash's mux:
                   every job ends in flash mux held
    mux-fault      the mux's controller was not ready when the BMC booted:
                   every job ends in flash mux not routed
    no-flash       no flash answers: the flash driver does not start
    cold           no flash answers the first probe or write after a boot
                   of the BMC, and one does from then on
    read           the flash driver has given up on its controller: no
                   read works, not even that of the ID
    read=N         the flash driver gives up once N bytes of an image are
                   written: that job and every later probe or write end
                   in read failed
    erase=N        an erase fails once N bytes of an image are written
    write=N        a write fails once N bytes of an image are written
    verify=OFF[+N] the flash does not keep the byte at OFF of what it is
                   written: a cell there, its lowest bit, does not program,
                   which shows where the data has a 0 for it. +N: nor the
                   same cell of each of the N sectors from there on
    stuck0=OFF     that cell of the byte at OFF does not erase once it is
                   programmed
    protected      the flash takes every command and changes nothing
    flaky=N        every Nth read of a page has a bit wrong
    forget=OFF     the byte at OFF changes after every job
    lost=N         the flash answers no more after N bytes of a write:
                   everything reads 00 from then on, its ID too
    slow-flash     the flash takes seven seconds over a sector that it
                   writes: longer than the BMC keeps an upload waiting
    stall=N        the flash stops answering after N bytes of a write: the
                   job stands still and is reported stalled, for good
                   unless --stall-time says for how long
    left           a write that an earlier client left stands still in
                   the flash, for as long
    odd=N          a write fails after N bytes with an error that
                   src/nor.c does not have
    reset=N        the BMC resets after N bytes of a write: for 3 s it
                   answers nothing, then it knows of no job
    reset-probe    the BMC resets in the middle of a probe
    gone=N         after N bytes of a write the BMC is gone for good
    cut=N          the network loses the connection of an upload once N
                   bytes of its request have come: the BMC sees its sender
                   go
    interlock      host power on is not refused while a job runs
    rxerr          the Ethernet driver runs out of receive buffers during
                   a write of a megabyte or more

GET /sim/state says what the simulated board has done and whether its
flash is blank. It is not the firmware's.
"""
import argparse
import base64
import contextlib
import http.server
import importlib.util
import json
import mmap
import os
import re
import select
import socket
import sys
import threading
import time
import tty
import uuid
import zlib

MIB = 1024 * 1024
PAGE = 256              # NOR_PAGE: what the flash programs at a time
UPLOAD_S = 60           # NOR_UPLOAD_S
ROOM_S = 5              # NOR_ROOM_MS
PROMPT = "uart:~$ "     # of the BMC's shell
# test-sd.py beside this, for the data of nor fill
_spec = importlib.util.spec_from_file_location(
    "test_sd", os.path.join(os.path.dirname(os.path.abspath(__file__)), "test-sd.py"))
KIT = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(KIT)
# The errors a job of this board can end in, as src/nor.c spells them
ERRORS = ("flash mux held", "flash mux not routed", "no flash", "unsupported flash",
          "read failed", "erase failed", "write failed", "unstable read", "verify mismatch",
          "image beyond the flash", "aborted", "upload stalled", "upload ended early",
          "no hold in this build")
# Zephyr's numbers for the errors that src/nor.c returns: those that the
# shell prints behind a job that failed, by the job's error, and those of a
# job that was not taken and of an upload that was given up, by name. A job
# error that is not here is EIO
ERRNO = {"flash mux held": 16, "flash mux not routed": 19,
         "no flash": 19, "unsupported flash": 134, "image beyond the flash": 27,
         "verify mismatch": 138, "aborted": 140, "upload stalled": 116,
         "upload ended early": 104, "no hold in this build": 134,
         "EPERM": 1, "EIO": 5, "EBUSY": 16, "EINVAL": 22, "ETIMEDOUT": 116, "EALREADY": 120}
# What nor_start_error() in src/nor.c says of a job that is not taken
NOT_TAKEN = {"EALREADY": "a job is already running", "EPERM": "host is not off",
             "EBUSY": "host power operation in progress"}
# The query of POST /nor/write as nor_query_offset() takes it
QUERY = re.compile(r"\?offset=(0x[0-9a-fA-F]+|0|[1-9][0-9]*)")


class Failed(Exception):
    """A job ends with this error of src/nor.c"""


class Stale(Exception):
    """A job's thread finds that the BMC has reset since: the board is no
    longer that job's, and the thread ends"""


class Flash:
    """What the mux gives the BMC: megabytes of NOR flash, in RAM or in a
    file. An erase sets a sector to ff, and a program only clears bits."""

    def __init__(self, size, sector, path, faults):
        self.size = size
        self.sector = sector
        self.f = faults
        self.lost = False       # it answers no more
        self.reads = 0          # pages read, for flaky=N
        self.written = 0        # sectors that jobs had to write
        self.erased = 0         # of which they erased
        self.mem = bytearray(b"\xff" * size)
        if path:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            if os.fstat(fd).st_size == 0:
                os.write(fd, self.mem)
            if os.fstat(fd).st_size != size:
                raise ValueError(f"{path} is not a flash of {size} bytes")
            # The file itself: what a job writes is in it at once
            self.mem = mmap.mmap(fd, size)

    def cell(self, name, off):
        """The address of the faulty cell of name=OFF[+N] in the sector at
        off, or None: a cell is bit 0 of a byte"""
        if name not in self.f:
            return None
        at, count = self.f[name]
        if 0 <= off // self.sector - at // self.sector < count:
            return off + at % self.sector
        return None

    def read(self, off, n):
        """With flaky=N, the read that has every Nth page has a bit wrong"""
        data = bytes(n) if self.lost else bytes(self.mem[off:off + n])
        every = self.f["flaky"][0] if "flaky" in self.f else 0
        before = self.reads
        self.reads += -(-n // PAGE)
        if every and n and before // every != self.reads // every:
            data = bytes([data[0] ^ 0x10]) + data[1:]
        return data

    def erase(self, off):
        """A sector erased: every cell reads 1 again"""
        if "protected" in self.f or self.lost:
            return
        stuck = self.cell("stuck0", off)
        was = self.mem[stuck] & 1 if stuck is not None else 1
        self.mem[off:off + self.sector] = b"\xff" * self.sector
        self.erased += 1
        if not was:
            self.mem[stuck] &= 0xfe     # the cell did not erase

    def program(self, off, data):
        """A page programmed: a cell that holds 0 stays 0"""
        if "protected" in self.f or self.lost:
            return
        old = bytes(self.mem[off:off + len(data)])
        cells = int.from_bytes(old, "big") & int.from_bytes(data, "big")
        self.mem[off:off + len(data)] = cells.to_bytes(len(data), "big")
        bad = self.cell("verify", off - off % self.sector)
        if bad is not None and off <= bad < off + len(data):
            # The cell did not program: it keeps what it held
            self.mem[bad] |= old[bad - off] & 1


class Feed:
    """The image on its way from the thread of the request to that of the
    job, as the pipe of struct nor_flash in src/nor.c: the job says how
    much it wants and sleeps until it has it, the request sleeps while the
    job is busy."""

    def __init__(self, size, offset=0):
        self.cond = threading.Condition()
        self.want = 0
        self.buf = b""
        self.size = size
        self.offset = offset
        self.left = size        # image bytes still to come; 0: none are taken
        self.stamp = 0.0
        self.end = False        # the sender has gone
        self.reset = False      # the BMC has reset: no sender gets an answer

    def fill(self, n, aborted, over):
        """nor_fill(): the next n bytes of the image, or the error the wait
        for them ended with. over: this job is no longer the BMC's."""
        with self.cond:
            self.buf = b""
            self.want = n
            self.stamp = time.monotonic()
            self.cond.notify_all()
            while len(self.buf) < n:
                error = None
                if over():
                    error = "reset"
                elif aborted():
                    error = "aborted"
                elif self.end:
                    error = "upload ended early"
                elif time.monotonic() - self.stamp > UPLOAD_S:
                    error = "upload stalled"
                if error:
                    self.want = 0
                    self.buf = b""
                    return None, error
                self.cond.wait(0.05)
            data, self.buf, self.want = self.buf, b"", 0
            return data, None

    def push(self, data):
        """nor_write_data(): None once the job has data, or the name of
        what stopped it"""
        end = time.monotonic() + ROOM_S     # one limit, however often it waits
        with self.cond:
            while data:
                if self.reset:
                    return "reset"
                if len(data) > self.left:
                    # No write takes them: it is over, or not that long
                    return "EIO"
                n = min(len(data), self.want - len(self.buf))
                if n:
                    self.buf += data[:n]
                    self.left -= n
                    self.stamp = time.monotonic()
                    data = data[n:]
                    if len(self.buf) == self.want:
                        self.cond.notify_all()
                    continue
                # No room: the flash is busy with the sector before, or the
                # job has not reached the flash yet
                if not self.cond.wait(max(0, end - time.monotonic())) and \
                        time.monotonic() >= end:
                    return "ETIMEDOUT"
            return None

    def stop(self):
        """nor_write_cancel()"""
        with self.cond:
            self.end = True
            self.cond.notify_all()

    def begin(self, size, first, offset):
        """nor_write_begin() for a first that is not 0: are these the next
        bytes of the write that is under way, and for the same place"""
        with self.cond:
            return self.size == size and self.offset == offset and \
                self.size - self.left == first

    def close(self, reset=False):
        """The end of a job in nor_thread_fn(): no more of the image is
        taken, and a sender that waits for room is woken. reset: the BMC
        has reset, and no sender gets an answer."""
        with self.cond:
            self.left = 0
            self.reset = self.reset or reset
            self.cond.notify_all()


class Made:
    """The image of nor fill, which the job makes itself where Feed would
    bring it: nor_fill() in the board validation build. Nothing is sent,
    so nothing waits for room and no upload stalls."""

    def __init__(self, size, pattern, seed):
        self.size = size
        self.pattern = pattern
        self.seed = seed
        self.got = 0

    def fill(self, n, aborted, over):
        if over():
            return None, "reset"
        if aborted():
            return None, "aborted"
        data = KIT.test_data(self.pattern, self.size, self.seed, self.got, n)
        self.got += n
        return data, None

    def push(self, data):
        return "EIO"        # the pipe stays closed: no upload joins the job

    def stop(self):
        pass

    def begin(self, size, first, offset):
        return False

    def close(self, reset=False):
        pass


class Board:
    def __init__(self, a, faults):
        self.a = a
        self.f = faults
        self.flash = Flash(a.flash_size, a.sector_size, a.flash, faults)
        self.lock = threading.Lock()
        self.console = None     # the pty's master end
        self.typing = threading.Lock()  # one writer to it at a time
        self.busy = False       # the shell is running a command
        self.uuid = str(uuid.uuid4())   # of this BMC: vpd show and Redfish give it
        self.t0 = time.monotonic()
        self.down = 0.0         # no HTTP answer until then: a BMC that resets
        # Uploads whose connection has closed and whose resource the web
        # server has not let go yet, and when the first of them closed
        self.closing = 0
        self.closed_at = 0.0
        self.seen = threading.Condition()
        self.jobs = 0
        self.aborts = 0
        self.auto_on = "auto-on" in faults  # the BMC's setting: config show says it
        self.auto_saved = 1 if self.auto_on else None  # in its flash, config show -f: None for not stored
        self.boot()
        if "host-on" in faults:
            self.host_on = True
        if "busy" in faults:
            self.state, self.hold = "holding", True
        if "left" in faults:
            self.state, self.size, self.stuck = "writing", 2 * a.sector_size, True
            self.flash_size = a.flash_size
            self.alive -= a.stalled_after
            self.thread(self.give_up, self.gen)

    def thread(self, fn, *args):
        """A thread for a job, which ends once the board is no longer the
        job's"""
        def run():
            with contextlib.suppress(Stale):
                fn(*args)
        threading.Thread(target=run, daemon=True).start()

    @contextlib.contextmanager
    def mine(self, gen):
        """For every change that a job makes to the board: under the lock
        that a reset takes, and not at all once one has come between"""
        with self.lock:
            if gen != self.gen:
                raise Stale
            yield

    def wait(self, gen, seconds):
        """A job's wait, which the job of a BMC that has reset meanwhile
        does not outlast"""
        time.sleep(seconds)
        with self.mine(gen):
            pass

    def hang(self, gen):
        """A flash that stops answering: the flash driver waits for it
        without a time limit, and so does the job, which no abort ends.
        Returns once the flash answers again, if it ever does. The job
        stands still from its last stamp on: this sets none."""
        with self.mine(gen):
            self.stuck = True
        until = time.monotonic() + self.a.stall_time if self.a.stall_time else None
        while until is None or time.monotonic() < until:
            self.wait(gen, 0.2)
        with self.mine(gen):
            self.stuck = False
            self.alive = time.monotonic()

    def give_up(self, gen):
        """A write that an earlier client left, in a flash that does not
        answer: once it does, the job finds that its sender has gone"""
        self.hang(gen)
        return self.end(gen, "upload ended early")

    def boot(self):
        """What a reset of the BMC leaves"""
        self.gen = getattr(self, "gen", 0) + 1
        self.state = "idle"
        self.result = "none"
        self.error = ""
        self.size = 0
        self.offset = 0
        self.done = 0
        self.flash_size = 0
        self.flash_id = ""
        self.crc = 0
        self.written = 0
        self.unchanged = 0
        self.abort = False
        self.alive = time.monotonic()
        self.stuck = False
        self.host_on = False
        self.hold = False
        self.cold = "cold" in self.f    # no flash job since the boot
        # A flash driver that has given up refuses every command until a reset
        self.dead = self.f.get("read") is True
        self.feed = Feed(0)
        self.uploading = False  # a request holds POST /nor/write

    # ---------------------------------------------------------- the console

    def put(self, data, busy=None, prompt=False):
        """Bytes for the console, if there is one. What nobody reads is
        dropped, as a serial port drops it. busy says whether the shell
        runs a command from this write on; prompt asks for the shell's
        prompt behind the bytes unless it does."""
        if self.console is None:
            return
        with self.typing, contextlib.suppress(BlockingIOError):
            if busy is not None:
                self.busy = busy
            os.write(self.console, data + (PROMPT.encode() if prompt and not self.busy else b""))

    def log(self, level, module, text):
        """A line of the BMC's log, on the console: Zephyr prints one in
        place of the shell's prompt, and the prompt again behind it. One
        that comes while a command runs has no prompt behind it: that
        follows what the command prints."""
        t = time.monotonic() - self.t0
        stamp = "[%02d:%02d:%02d.%03d,000]" % (t // 3600, t // 60 % 60, t % 60, t * 1000 % 1000)
        self.put(f"{stamp} <{level}> {module}: {text}\r\n".encode(), prompt=True)

    def out(self, text):
        self.put((text + "\r\n").encode())

    # --------------------------------------------------------------- status

    def status(self):
        """GET /nor: the fields of nor_status_descr in src/nor_http.c, in
        its order"""
        stalled = self.state != "idle" and (
            self.stuck and time.monotonic() - self.alive > self.a.stalled_after)
        return {"flash": self.a.label, "state": self.state, "stalled": stalled,
                "host_off": not self.host_on, "size": self.size, "offset": self.offset,
                "done": self.done, "flash_size": self.flash_size,
                "result": self.result, "error": self.error if self.result == "failed" else "",
                "crc32": "%08x" % self.crc, "flash_id": self.flash_id,
                "sectors_written": self.written, "sectors_unchanged": self.unchanged}

    def start(self, size, offset, probe, hold=0, fill=None):
        """nor_start(): None, or the errno of a job that is not taken. fill:
        nor fill's (pattern, seed), whose job makes its own image"""
        with self.lock:
            if self.state != "idle":
                return "EALREADY"
            if "power-busy" in self.f:
                self.log("wrn", "wallabmc_power", "Host power operation already in progress")
                return "EBUSY"
            if self.host_on:
                return "EPERM"
            self.state = "starting"
            self.abort = False
            self.size = size
            self.offset = offset
            self.done = 0
            self.written = 0
            self.unchanged = 0
            self.crc = 0
            self.flash_size = 0
            self.flash_id = ""
            self.hold = bool(hold)
            self.result = "none"
            self.alive = time.monotonic()
            self.stuck = False
            self.jobs += 1
            self.feed = Made(size, *fill) if fill else Feed(size, offset)
            self.thread(self.job, size, offset, probe, hold, self.gen, self.feed)
        return None

    # ------------------------------------------------------------------ job

    def end(self, gen, error):
        """The end of a job in nor_thread_fn(): the flash is given back,
        then a sender that still waits is told"""
        with self.mine(gen):
            if "forget" in self.f:
                at = self.f["forget"][0]
                self.flash.mem[at] = (self.flash.mem[at] + 1) % 256
            if error:
                self.log("err", "wallabmc_nor", f"{self.a.label}: {error}")
            elif self.size and not self.hold:
                self.log("inf", "wallabmc_nor",
                         f"{self.a.label}: wrote {self.size} bytes, crc32 {self.crc:08x}, at "
                         f"0x{self.offset:x}, {self.written} sectors written, "
                         f"{self.unchanged} unchanged")
            self.error = error or ""
            self.result = "failed" if error else "ok"
            # In one step, under the lock that a job starts under: a new job
            # must not come between
            self.state = "idle"
            self.feed.close()

    def read_id(self):
        """nor_read_id(): the ID, where the flash driver gives one. An ID
        that starts 00 or ff is no flash's."""
        if self.dead:
            # A driver that has started and fails here has given up
            raise Failed("read failed")
        ident = self.a.id
        if ident is None:
            return
        if self.flash.lost:
            ident = "000000"
        self.flash_id = " ".join(ident[i:i + 2] for i in (0, 2, 4))
        if ident[:2] in ("00", "ff"):
            self.log("err", "wallabmc_nor", f"{self.a.label}: the ID reads {self.flash_id}")
            raise Failed("no flash")

    def open(self):
        """nor_flash_open(): the flash driver started, if it has not been,
        the ID read and the size checked against it"""
        cold, self.cold = self.cold, False
        if cold or "no-flash" in self.f:
            # What the STM32 driver reads of a flash that does not answer
            self.log("err", "flash_stm32_qspi", "SFDP magic 00000000 invalid")
            raise Failed("no flash")
        self.read_id()
        # The last byte of an ID is the capacity as a power of two
        if self.a.id is not None and 1 << int(self.a.id[4:], 16) != self.flash.size:
            # What was held against what, and the ID where there is one
            self.log("err", "wallabmc_nor",
                     f"{self.a.label}: {self.flash.size} bytes in sectors of "
                     f"{self.flash.sector}, where the writer has sectors of {self.flash.sector}")
            self.log("err", "wallabmc_nor", f"{self.a.label}: the ID reads {self.flash_id}")
            raise Failed("unsupported flash")
        self.flash_size = self.flash.size

    def fault(self, name, got, n):
        """Is this the sector at which name=N acts: the first that takes
        an image beyond N bytes, and never an image's first"""
        at = self.f.get(name)
        return bool(isinstance(at, tuple) and got + n > at[0] and got)

    def sector(self, off, skip, data):
        """nor_sector(): make the sector at off hold data from skip on, and
        around it what the flash holds now. True if the sector had to be
        written, False if it held the image's bytes already."""
        flash, label = self.flash, self.a.label
        size, n = flash.sector, len(data)
        # Around the image's bytes the sector keeps what the flash holds
        new = flash.read(off, skip) + data + flash.read(off + skip + n, size - skip - n)
        differ = []
        erase = False
        # Only a page that differs is written, and only a 0 that must be 1 erases
        for p in range(0, size, PAGE):
            page, want = flash.read(off + p, PAGE), new[p:p + PAGE]
            if page == want:
                continue
            differ.append(p)
            # A byte that is not the image's differs only if a read went wrong
            lo, hi = min(max(skip - p, 0), PAGE), min(max(skip + n - p, 0), PAGE)
            for i in list(range(lo)) + list(range(hi, PAGE)):
                if page[i] != want[i]:
                    self.log("err", "wallabmc_nor", f"{label}: two reads of 0x{off + p + i:x} "
                             "differ")
                    raise Failed("unstable read")
            cells, bits = int.from_bytes(page, "big"), int.from_bytes(want, "big")
            erase = erase or cells & bits != bits
        if not differ:
            return False
        if erase:
            if self.fault("erase", self.done, n):
                self.log("err", "wallabmc_nor", f"{label}: erase at 0x{off:x} failed")
                raise Failed("erase failed")
            flash.erase(off)
            # Every page is blank now, and one that is to be blank is done
            differ = [p for p in range(0, size, PAGE) if new[p:p + PAGE].strip(b"\xff")]
        for p in differ:
            if self.fault("write", self.done, n):
                self.log("err", "wallabmc_nor", f"{label}: write at 0x{off + p:x} failed")
                raise Failed("write failed")
            flash.program(off + p, new[p:p + PAGE])
        # The driver reports neither a failed erase nor a protected flash
        for p in range(0, size, PAGE):
            if flash.read(off + p, PAGE) != new[p:p + PAGE]:
                self.log("err", "wallabmc_nor", f"{label}: verify mismatch at 0x{off + p:x}")
                raise Failed("verify mismatch")
        flash.written += 1
        return True

    def job(self, size, offset, probe, hold, gen, feed):
        """nor_thread_fn(): the job, and how it ended"""
        try:
            error = self.run(size, offset, probe, hold, gen, feed)
        except Failed as e:
            error = str(e)
        if error == "reset":
            return None
        return self.end(gen, error)

    def run(self, size, offset, probe, hold, gen, feed):
        """What a job does with the flash: None, the error that it ends
        with, or "reset" where the BMC is no longer there to end it"""
        label = self.a.label
        # nor_mux_hold(): every job holds the mux first, a hold too
        for fault, error in (("mux-held", "flash mux held"),
                             ("mux-fault", "flash mux not routed")):
            if fault in self.f:
                with self.mine(gen):
                    self.log("err", "wallabmc_nor",
                             f"{label}: mux BootFlash could not be held: -{ERRNO[error]}")
                return error
        if hold:
            # The mux at the MCU, the flash left alone
            with self.mine(gen):
                self.state = "holding"
                self.log("inf", "wallabmc_nor", f"{label}: held for {hold} s")
            until = time.monotonic() + hold
            while time.monotonic() < until:
                self.wait(gen, 0.1)
                with self.mine(gen):
                    self.alive = time.monotonic()
                # After the wait, as in nor_hold(): an abort during the last
                # wait counts too
                if self.abort:
                    return "aborted"
            return None
        if probe and "reset-probe" in self.f:
            self.wait(gen, 0.1)
            self.reset(gen)
            return "reset"
        with self.mine(gen):
            self.open()
        if probe:
            # nor_probe(): a probe has no later step that would see an abort
            if self.abort:
                return "aborted"
            self.log("inf", "wallabmc_nor",
                     f"{label}: a flash of {self.flash.size // self.flash.sector} sectors answers")
            return None

        if offset > self.flash.size or size > self.flash.size - offset:
            return "image beyond the flash"
        with self.mine(gen):
            self.state = "writing"
            self.log("inf", "wallabmc_nor", f"{label}: writing {size} bytes at 0x{offset:x}")
        off = offset - offset % self.flash.sector
        skip = offset - off
        crc = 0
        got = 0
        owed = 0.0
        hung = False
        while got < size:
            n = min(size - got, self.flash.sector - skip)
            buf, error = feed.fill(n, lambda: self.abort, lambda: gen != self.gen)
            if error:
                return error
            with self.mine(gen):
                self.alive = time.monotonic()
            crc = zlib.crc32(buf, crc)
            if self.fault("stall", got, n) and not hung:
                # Once in a job: a flash that answers again goes on
                hung = True
                self.hang(gen)
            if self.fault("gone", got, n):
                os._exit(0)
            if self.fault("reset", got, n):
                self.reset(gen)
                return "reset"
            if self.fault("odd", got, n):
                return "odd failure"
            if self.fault("lost", got, n):
                self.flash.lost = True
            if self.fault("read", got, n):
                self.dead = True
            # nor_sector(): no sector is begun once the job has been asked
            # to stop
            if self.abort:
                return "aborted"
            with self.mine(gen):
                if self.dead:
                    self.log("err", "wallabmc_nor", f"{label}: read at 0x{off:x} failed")
                    raise Failed("read failed")
                wrote = self.sector(off, skip, buf)
            if wrote and "slow-flash" in self.f:
                self.wait(gen, 7)
            with self.mine(gen):
                if wrote:
                    self.written += 1
                else:
                    self.unchanged += 1
                got += n
                self.done = got
                self.alive = time.monotonic()
            if wrote and self.a.rate:
                # Not a sleep for every sector: they are too short to keep
                owed += self.flash.sector / (self.a.rate * MIB)
                if owed >= 0.01:
                    self.wait(gen, owed)
                    owed = 0.0
            if "rxerr" in self.f and size >= MIB and got % MIB < n and isinstance(feed, Feed):
                self.log("err", "eth_stm32_hal", "Failed to obtain RX buffer")
            off += self.flash.sector
            skip = 0
        with self.mine(gen):
            self.crc = crc
            # The flash still answers: a write reads the ID again after its
            # last sector
            self.read_id()
        return None

    def reset(self, gen=None):
        """A BMC that resets: silent for 3 s, then as after a boot. gen:
        the job whose fault it is, which resets no board but its own."""
        with self.lock if gen is None else self.mine(gen):
            self.down = time.monotonic() + 3
            self.feed.close(reset=True)
            self.boot()
            self.out("*** Booting MCUboot sim ***")
            self.t0 = time.monotonic()
            self.log("inf", "wallabmc", "BMC boot complete")
            self.auto_on = bool(self.auto_saved)  # loaded again from the flash
            if self.auto_on:
                self.host_on = True
                self.log("inf", "wallabmc_power", "System Power State changed to: ON")

    # ---------------------------------------------------------------- power

    def power(self, on):
        """Redfish On and ForceOff: the HTTP status. A flash job holds no
        rail of the host, so a power off is never refused for one."""
        kind = "On" if on else "ForceOff"
        with self.lock:
            self.log("inf", "redfish_app", f"System Reset Action: {kind}")
            if "power-busy" in self.f:
                self.log("wrn", "wallabmc_power", "Host power operation already in progress")
                self.log("wrn", "redfish_app",
                         f"ComputerSystem.Reset: type {kind} rejected, host power is busy")
                return 503
            if on:
                if self.state != "idle" and "interlock" not in self.f:
                    self.log("wrn", "wallabmc_power", "Host power on locked out")
                    self.log("err", "wallabmc_power", "Failed to set power state: -16")
                    self.log("wrn", "redfish_app",
                             "ComputerSystem.Reset: type On rejected, host power is busy")
                    return 503
                if self.a.nucleo:
                    # No power-good input is wired on the stand-in
                    self.log("err", "wallabmc_power",
                             "Power on failed at POWER_5V_EN, powering off")
                    self.log("err", "redfish_app",
                             "ComputerSystem.Reset: type On operation failed")
                    return 500
                if not self.host_on:
                    self.log("inf", "wallabmc_power", "System Power State changed to: ON")
                self.host_on = True
                return 204
            if self.host_on:
                self.log("inf", "wallabmc_power", "System Power State changed to: OFF")
            self.host_on = False
            return 204


def handler_for(board, auth):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # The web server closes a connection that brings nothing
        timeout = board.a.idle

        def log_message(self, *args):
            pass

        def answer(self, code, body=None, whole=True, headers=""):
            """An answer as the BMC's web server sends one for a resource
            of the firmware: a bare status and chunks. whole=False: as the
            BMC answers before it has the whole body of a request, without
            the chunk that ends an answer. The web server sends that chunk
            when the request has ended."""
            head = f"HTTP/1.1 {code}\r\nTransfer-Encoding: chunked\r\n{headers}"
            if code == 401:
                head += 'www-authenticate: Basic realm="BMC"\r\n'
            if body is None:
                head += "Content-Type: text/html\r\n\r\n"
            else:
                # As Zephyr's JSON library encodes an object: no spaces
                data = json.dumps(body, separators=(",", ":"))
                head += ("content-type: application/json\r\ncache-control: no-cache\r\n\r\n"
                         f"{len(data):x}\r\n{data}\r\n")
            self.wfile.write((head + ("0\r\n\r\n" if whole else "")).encode())
            return None

        def plain(self, code, phrase):
            """The web server's own answer where it has no resource, or
            none for the method"""
            self.wfile.write(f"HTTP/1.1 {code} {phrase}\r\nContent-Length: {len(phrase)}"
                             f"\r\n\r\n{phrase}".encode())
            return None

        def login(self):
            """validate_auth() in src/http.c: is the login the admin's"""
            given = self.headers.get("Authorization")
            if given == auth:
                return True
            board.log("wrn", "wallabmc_http",
                      "No auth header" if given is None else "Authentication did not match")
            return False

        def setup(self):
            super().setup()
            self.born = time.monotonic()

        def gone(self):
            """True while the BMC resets: the connection is dropped unanswered"""
            if time.monotonic() < board.down:
                self.close_connection = True
                return True
            return False

        def turn(self):
            """The web server has one thread, which goes through its
            connections in turn: it gets to a request only after it has
            seen the closes that came before the request"""
            with board.seen:
                board.seen.wait_for(lambda: not board.closing, 5)

        def let_go(self):
            """The client of an upload has closed inside its request. The
            BMC's TCP answers that close at once, by itself. The web
            server sees it a moment later, and only then is POST
            /nor/write free for another client."""
            with board.seen:
                if not board.closing:
                    board.closed_at = time.monotonic()
                board.closing += 1
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_WR)
            time.sleep(0.05)

        def seen(self):
            """The web server has seen the close, and has let go"""
            board.uploading = False
            with board.seen:
                board.closing -= 1
                board.seen.notify_all()

        def do_GET(self):
            if self.gone():
                return None
            self.turn()
            path = self.path.partition("?")[0]
            if path == "/sim/state":
                return self.answer(200, {
                    "jobs": board.jobs, "state": board.state, "host_on": board.host_on,
                    "written": board.flash.written, "erased": board.flash.erased,
                    "aborts": board.aborts,
                    "blank": not bytes(board.flash.mem).strip(b"\xff")})
            if "https-only" in board.f:
                return self.answer(308, headers=f"Location: https://127.0.0.1{self.path}\r\n")
            if path == "/nor/write" and "no-service" not in board.f:
                return self.plain(405, "Method Not Allowed")
            if path not in ("/nor", "/redfish/v1/Managers/bmc",
                            "/redfish/v1/Systems/system") or \
                    (path == "/nor" and "no-service" in board.f):
                return self.plain(404, "Not Found")
            if not self.login():
                board.log("err", "wallabmc_http", "Failed to authenticate")
                return self.answer(401)
            if path == "/nor":
                return self.answer(200, board.status())
            if path == "/redfish/v1/Systems/system":
                return self.answer(200, {
                    "PowerRestorePolicy": "AlwaysOn" if board.auto_on
                    else "AlwaysOff",
                    "PowerState": "On" if board.host_on else "Off"})
            return self.answer(200, {"FirmwareVersion": "sim", "UUID": board.uuid})

        def begin(self, size):
            """nor_request_begin() in src/nor_http.c, for the first call of
            nor_write_handler() for a request: the HTTP status that turns
            the request down, or None once the writer knows which bytes
            the request brings"""
            def no(code, why):
                board.log("err", "wallabmc_nor", "NOR write: " + why)
                return code

            if not self.login():
                return 401
            _, mark, query = self.path.partition("?")
            offset = 0
            if mark:
                m = QUERY.fullmatch(mark + query)
                if not m:
                    return no(400, "bad query")
                # More than any flash has is still a number: the job turns
                # it down
                offset = min(int(m.group(1), 0), 2 ** 64 - 1)
            if size <= 0:
                return no(411, "no content-length")
            first, total = 0, size
            rng = self.headers.get("Content-Range")
            if rng is not None:
                m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", rng)
                if not m or not int(m.group(1)) <= int(m.group(2)) < int(m.group(3)):
                    return no(416, "bad content-range")
                first, last, total = (int(g) for g in m.groups())
                if size != last - first + 1:
                    return no(400, "content-range doesn't match the content-length")
            # nor_write_begin(): first 0 starts a write, and any other must
            # be where the write that is under way stands, for the same place
            if first == 0:
                why = board.start(total, offset, False)
            else:
                why = None if board.state != "idle" and \
                    board.feed.begin(total, first, offset) else "EINVAL"
            if why:
                return no(409, f"{size} bytes at {first} of {total} for 0x{offset:x} refused "
                          f"(err=-{ERRNO[why]})")
            return None

        def upload(self):
            """POST /nor/write: the body, the image or one piece of it,
            goes to the job as it arrives. The answers are those of
            nor_write_handler() in src/nor_http.c: a bare status, as soon
            as there is one. The rest of a request that has its answer is
            read and dropped. The handler's answers to what no client of
            this kit sends are not here: to a request of which the web
            server dropped a header, to HTTP/2 and a body that ends short
            of its length there, and to a second request on a connection
            whose first has no answer yet."""
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = 0
            code = self.begin(size)
            if code:
                self.answer(code, whole=False)
            feed = board.feed
            left = max(size, 0)
            cut = board.f["cut"][0] if "cut" in board.f else None
            while left:
                try:
                    piece = self.rfile.read1(min(4096, left))
                except OSError:
                    piece = b""
                if cut is not None:
                    # No byte behind the Nth, however the bytes have come
                    piece = piece[:max(0, cut - (size - left))]
                if not piece or time.monotonic() < board.down:
                    # The client went away, or the BMC did
                    self.let_go()
                    if not code:
                        feed.stop()
                    self.close_connection = True
                    self.seen()
                    return None
                left -= len(piece)
                if code:
                    continue
                ret = feed.push(piece)
                if ret == "reset":
                    self.close_connection = True
                    return None
                if ret:
                    # This request brings the write no more data
                    board.log("err", "wallabmc_nor", f"NOR write: failed with {left} bytes "
                              f"of the request to come (err=-{ERRNO[ret]})")
                    feed.stop()
                    code = 500
                elif not left:
                    # The BMC has the bytes of this request
                    code = 204
                if code:
                    self.answer(code, whole=False)
            # The request has ended, and the web server ends the answer
            self.wfile.write(b"0\r\n\r\n")
            return None

        def do_POST(self):
            if self.gone():
                return None
            path = self.path.partition("?")[0]
            if path == "/nor/write" and \
                    "no-service" not in board.f and "https-only" not in board.f:
                # One request at a time has the resource, until it has ended
                # or its connection has closed: the web server turns a
                # second one away itself. It gets to the request of a new
                # connection after the closes that came before it. On a
                # connection that it had already, it can get to a request
                # first: that one is then turned away as a second one
                if self.born > board.closed_at:
                    self.turn()
                with board.lock:
                    taken, board.uploading = board.uploading, True
                if taken:
                    # In the web server's words: no body, no length, and
                    # the connection closed behind it
                    self.wfile.write(b"HTTP/1.1 409 Conflict\r\n\r\n")
                    self.close_connection = True
                    return None
                try:
                    return self.upload()
                finally:
                    board.uploading = False
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.gone():
                return None
            self.turn()
            if "https-only" in board.f:
                return self.answer(308, headers=f"Location: https://127.0.0.1{self.path}\r\n")
            # A probe, a hold and an abort are the shell's
            if not path.endswith(("/Manager.Reset", "/ComputerSystem.Reset")):
                return self.plain(404, "Not Found")
            if not self.login():
                board.log("err", "wallabmc_http", "Failed to authenticate")
                return self.answer(401)
            if path.endswith("Manager.Reset"):
                try:
                    kind = json.loads(raw)["ResetType"]
                except (ValueError, KeyError, TypeError):
                    return self.answer(400)
                if kind != "ForceRestart":
                    return self.answer(400)
                # The BMC resets without an answer
                board.log("inf", "redfish_app", "Manager Reset Action: ForceRestart")
                board.log("wrn", "wallabmc", "Rebooting BMC")
                board.reset()
                self.close_connection = True
                return None
            try:
                kind = json.loads(raw)["ResetType"]
            except (ValueError, KeyError, TypeError):
                return self.answer(400)
            if kind not in ("On", "ForceOff"):
                return self.answer(400)
            return self.answer(board.power(kind == "On"))

    return Handler


def flash_line(st, sector):
    """nor_print_flash() in src/nor.c: the flash as the job found it"""
    return (f"flash: {st['flash_id'] or 'no ID'}, {st['flash_size'] // sector} sectors "
            f"({st['flash_size'] >> 20} MiB)")


def failed(st):
    """A job that failed, as the shell prints it"""
    return f"failed: {st['error']} (err=-{ERRNO.get(st['error'], ERRNO['EIO'])})"


def command(board, words):
    """A line typed in the BMC's shell: the lines that it prints, or None
    where the BMC reset before the command was over. The nor commands
    answer as cmd_nor_status() and the three behind it in src/nor.c."""
    cmd = " ".join(words)
    sector = board.a.sector_size
    gen = board.gen
    if cmd == "power state":
        return ["Host power state: " + ("on" if board.host_on else "off")]
    if cmd == "bmc reboot":
        board.log("wrn", "wallabmc", "Rebooting BMC")
        board.reset()
        return None
    if cmd == "kernel thread stacks" and board.a.kernel_shell:
        # As an image with the kernel shell and CONFIG_THREAD_ANALYZER
        return ["0x%08x %-10s (real size %4d):\tunused %4d\tusage %4d / %4d (%2d %%)"
                % (0x20001000 + 0x100 * i, name, size, size - used, used, size,
                   used * 100 // size)
                for i, (name, size, used) in enumerate((
                    ("nor", 2048, 832), ("http_server", 4096, 2760),
                    ("shell_uart", 3072, 1128), ("sysworkq", 2048, 408),
                    ("logging", 1024, 296), ("main", 3072, 1704)))]
    if cmd == "config show":  # of what src/config.c prints, the line about auto power-on
        return [f"Host auto poweron: {int(board.auto_on)}"]
    if cmd == "config show -f":  # of the items in flash, the one about auto power-on
        if "no-storage" in board.f:
            return ["no persistent config storage"]
        return ["--- Configuration flash ---", "host_auto_poweron: "
                + ("(not stored)" if board.auto_saved is None else str(board.auto_saved)),
                "---------------------------"]
    if cmd == "config host auto_poweron disable":  # as the firmware, which says so even when the save fails
        board.auto_on = False
        if "auto-unsaved" not in board.f and "no-storage" not in board.f:
            board.auto_saved = 0
        return ["Host auto poweron disabled"]
    if cmd == "power off":  # nothing on success, as the shell's: the log says the change
        with board.lock:
            if board.host_on:
                board.log("inf", "wallabmc_power", "System Power State changed to: OFF")
            board.host_on = False
        return []
    if cmd == "vpd show":       # what scripts/bringup/board-test.py asks first
        return [f"BMC UUID: {board.uuid}", "BMC version: sim", "BMC Zephyr version: sim",
                "BMC board target: atlantis_slt_mcu/stm32f746xx/test"]
    if cmd == "gpio devices":
        return ["Device           Other names", "gpio@40020000    gpioa"]
    sub = words[1] if len(words) > 1 else ""
    if words[:2] in (["nor", "hold"], ["nor", "fill"]) and "production" in board.f and "no-service" not in board.f:
        # Zephyr's shell, for a subcommand that nor does not have
        return ["nor - Boot flash commands", "Subcommands:",
                "  status  : Show the flash and the last job.",
                "  probe   : Take the flash and read its ID.",
                "  abort   : Stop the running job."]
    if words[:1] != ["nor"] or "no-service" in board.f or \
            sub not in ("status", "probe", "hold", "fill", "abort") or \
            len(words) > {"hold": 3, "fill": 99}.get(sub, 2):
        return [words[0] + ": command not found"] if words else []
    st = board.status()
    if sub == "fill":
        # cmd_nor_fill(): Zephyr's shell takes 2 or 3 arguments
        if not 4 <= len(words) <= 5:
            return ["fill: wrong parameter count"]
        size = int(words[2]) if words[2].isdigit() else 0
        if not size:
            return ["nor fill failed: the size is a number of bytes above 0 (err=-22)"]
        seed = words[4] if len(words) > 4 else None
        bad = KIT.test_data_parse(size, words[3], seed)
        if bad:
            return [f"nor fill failed: {bad} (err=-22)"]
        why = board.start(size, 0, False, fill=(words[3], int(seed or 0)))
        if why:
            return [f"nor fill failed: {NOT_TAKEN[why]} (err=-{ERRNO[why]})"]
        # 30 s for the job to write, or to end
        until = time.monotonic() + 30
        while board.state == "starting" and board.gen == gen and time.monotonic() < until:
            time.sleep(0.01)
        if board.gen != gen:
            return None
        st = board.status()
        if st["result"] == "failed":
            return [f"nor fill {failed(st)}, after {st['done']} of {st['size']} bytes"]
        if st["state"] == "starting":
            return ["nor fill still starting, see nor status"]
        return [f"{st['flash']}: writing {size} bytes of test data, nor status follows it, nor abort ends it"]
    if sub == "status":
        out = [f"{st['flash']}: {st['state']}{' (stalled)' if st['stalled'] else ''}, host "
               f"{'off' if st['host_off'] else 'on'}"]
        if st["flash_size"]:
            out.append(flash_line(st, sector))
        if st["result"] == "none" and st["state"] == "idle":
            job = "none"
        elif st["size"] == 0 and st["result"] == "failed":
            job = failed(st)
        elif st["size"] == 0:
            job = (f"{'hold' if board.hold else 'probe'} "
                   f"{'ok' if st['result'] == 'ok' else 'running'}")
        elif st["result"] == "failed":
            job = (f"{failed(st)}, after {st['done']} of {st['size']} bytes, stopped at "
                   f"0x{st['offset'] + st['done']:x}")
        elif st["result"] == "ok":
            job = (f"ok, {st['size']} bytes, crc32 {st['crc32']}, at 0x{st['offset']:x}, "
                   f"{st['sectors_written']} sectors written, {st['sectors_unchanged']} "
                   "unchanged")
        else:
            job = f"running, {st['done']} of {st['size']} bytes, at 0x{st['offset']:x}"
        return out + ["last job: " + job]
    if sub == "abort":
        board.abort = True
        board.aborts += 1
        return []
    probe = sub == "probe"
    what = "nor probe" if probe else "nor hold"
    seconds = 0
    if not probe:
        # As cmd_nor_hold() reads it: a minute where none is named
        seconds = 60 if len(words) == 2 else int(words[2]) if words[2].isdigit() else 0
        if not 1 <= seconds <= 600:
            return ["nor hold failed: 1 to 600 seconds (err=-22)"]
    why = board.start(0, 0, probe, seconds)
    if why:
        return [f"{what} failed: {NOT_TAKEN[why]} (err=-{ERRNO[why]})"]
    # nor_wait(): 30 s for a probe to end, or for a hold to start
    until = time.monotonic() + 30
    while (board.state == "starting" or (probe and board.state != "idle")) and \
            board.gen == gen and time.monotonic() < until:
        time.sleep(0.01)
    if board.gen != gen:
        return None
    st = board.status()
    if st["result"] == "failed":
        return [f"{what} {failed(st)}"]
    if st["state"] == "starting" or (probe and st["state"] != "idle"):
        return [f"{what} still {'running' if probe else 'starting'}, see nor status"]
    if probe:
        return [flash_line(st, sector)]
    return [f"{st['flash']}: held for {seconds} s, nor abort ends it"]


def shell(board, master):
    """The BMC's shell on its console, as Zephyr's on a serial port: what
    is typed is echoed, Enter runs the line, Ctrl-C drops it, and the
    prompt follows what the command prints. They are the commands that
    scripts/bringup/test-nor.py and board-test.py type."""
    line = b""
    while True:
        select.select([master], [], [])
        try:
            keys = os.read(master, 1024)
        except BlockingIOError:
            continue
        echo = b""      # a line that comes in one read is echoed in one step with its end
        for key in keys:
            if key not in b"\r\n\x03":
                line += bytes([key])
                echo += bytes([key])
                continue
            board.put(echo + b"\r\n", busy=True)
            said = command(board, line.decode(errors="replace").split()) if key != 3 else []
            line = echo = b""
            # After a reset inside the command, the new shell's prompt alone
            board.put(("".join(text + "\r\n" for text in said or ()) + PROMPT).encode(), busy=False)
        board.put(echo)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("faults", nargs="*", metavar="FAULT")
    ap.add_argument("--http", type=int, default=8481, metavar="PORT",
                    help="the port of the HTTP endpoints (8481; 0: any free one)")
    ap.add_argument("--idle", type=float, default=30, metavar="S",
                    help="seconds after which the web server closes a connection\n"
                         "that brings nothing (30, as a BMC with its web interface)")
    ap.add_argument("--password", default="sim", help="the admin password (sim)")
    ap.add_argument("--nucleo", action="store_true",
                    help="the NUCLEO stand-in: a flash module that answers\n"
                         "ef 40 18, and a host that does not power on")
    ap.add_argument("--flash", metavar="FILE",
                    help="keep the flash in FILE: what it holds is there when the\n"
                         "simulated board is started again, as after a power cycle")
    ap.add_argument("--flash-size", type=int, default=16 * MIB, metavar="BYTES",
                    help="the size of the flash (16777216)")
    ap.add_argument("--sector-size", type=int, default=4096, metavar="BYTES",
                    help="what the flash erases at a time, and the firmware's\n"
                         "CONFIG_APP_NOR_SECTOR_SIZE (4096)")
    ap.add_argument("--id", metavar="HEX6",
                    help="the flash's JEDEC ID (c220 and the size as a power of\n"
                         "two: c22018); none: a flash whose driver gives no ID, as\n"
                         "the simulated flash of the firmware on QEMU")
    ap.add_argument("--rate", type=float, default=8, metavar="MIB",
                    help="megabytes a second the flash writes (8; 0: no time at\n"
                         "all)")
    ap.add_argument("--stall-time", type=float, default=0, metavar="S",
                    help="seconds after which a flash that stopped answering\n"
                         "answers again (0: never: the flash driver waits for it\n"
                         "without a time limit)")
    ap.add_argument("--stalled-after", type=float, default=15, metavar="S",
                    help="seconds after which a job that does not move is reported\n"
                         "stalled (15, as the firmware)")
    ap.add_argument("--kernel-shell", action="store_true",
                    help="this image has the kernel shell and the thread analyzer:\n"
                         "`kernel thread stacks` answers")
    a = ap.parse_args()
    a.label = "boot-flash"
    known = __doc__.split("A FAULT is a name")[1].split("GET /sim")[0]
    faults = {}
    for word in a.faults:
        name, eq, value = word.partition("=")
        if not re.search(rf"\n    {re.escape(name)}[ =\n]", known):
            ap.error(f"{word}: no such fault, --help names them")
        faults[name] = True
        if eq:
            # N, or OFF[+N]: decimal, or hexadecimal behind 0x
            first, _, count = value.partition("+")
            try:
                faults[name] = (int(first, 0), int(count or "1", 0))
            except ValueError:
                ap.error(f"{word}: {name} takes a number")
    if a.sector_size < PAGE or a.sector_size > 8192 or a.sector_size % PAGE:
        ap.error("--sector-size is a multiple of 256, 8192 at most")
    if a.flash_size < 4 * a.sector_size or a.flash_size % a.sector_size:
        ap.error("--flash-size is a whole number of sectors, four or more")
    if a.id is None:
        # The last byte of an ID is the capacity as a power of two
        a.id = ("ef40" if a.nucleo else "c220") + "%02x" % (a.flash_size.bit_length() - 1)
        if a.flash_size & (a.flash_size - 1):
            ap.error("--flash-size is a power of two, unless --id none")
    a.id = None if a.id == "none" else a.id.lower()
    if a.id is not None and not re.fullmatch("[0-9a-f]{6}", a.id):
        ap.error("--id is six hexadecimal digits, or none")
    for name in ("verify", "stuck0", "forget"):
        if name in faults and (faults[name] is True or faults[name][0] >= a.flash_size):
            ap.error(f"{name} takes an offset inside the flash")
    for name in ("erase", "write", "flaky", "lost", "stall", "odd", "reset", "gone", "cut"):
        if name in faults and (faults[name] is True or faults[name][0] < 1):
            ap.error(f"{name} takes a number, 1 or more")
    for name in faults:
        if faults[name] is not True and f"\n    {name}=" not in known:
            ap.error(f"{name} takes no value")

    try:
        board = Board(a, faults)
    except (OSError, ValueError) as e:
        ap.error(str(e))
    # A pseudo-terminal that is the BMC's console, for --tty
    master, slave = os.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    board.console = master
    print(f"console {os.ttyname(slave)}", flush=True)
    threading.Thread(target=shell, args=(board, master), daemon=True).start()
    auth = "Basic " + base64.b64encode(b"admin:" + a.password.encode()).decode()
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.http), handler_for(board, auth))
    print(f"Boot flash writer on http://127.0.0.1:{srv.server_address[1]}, password "
          f"{a.password}", flush=True)
    board.out("*** Booting MCUboot sim ***")
    board.log("inf", "wallabmc", "BMC boot complete")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
