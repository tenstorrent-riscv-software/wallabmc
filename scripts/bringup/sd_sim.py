#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""sd_sim.py [options] [FAULT ...]

A simulated board with the SD card writer, for trying
scripts/bringup/test-sd.py and scripts/sd-write.py without a board, and
for seeing what they say about a faulty one. It answers the writer's HTTP
endpoints, on 127.0.0.1 only and over plain HTTP, over a card that it
keeps in RAM or in a file, and the sd commands of the BMC's shell on a
pseudo-terminal that is its console. scripts/bringup/run_sd_selftest.py
runs the test against it. docs/sd-slt.md, "Try it without a board", says
more. It also answers what scripts/bringup/board-test.py types around its
sd checks: vpd show, gpio devices, gpio conf, gpio get, power hold and
power release, and the board validation build's sd fill, whose data
test_data() of test-sd.py makes. scripts/bringup/run_board_selftest.py
runs that script against it.

It does not run the firmware, which is tested on QEMU by
scripts/run_qemu_ci.py and scripts/run_qemu_sd.py. src/sd.c is the
authority: this follows it state for state and error for error, and knows
nothing of a real board's timing or wiring.

    sd_sim.py                       a healthy Atlantis SLT with a card in
                                    slot S2, password sim
    sd_sim.py no-card               the same board with its slot empty
    sd_sim.py --nucleo write=300000

It prints the name of its console. Then, in another terminal, with that
name for TTY:

    scripts/bringup/test-sd.py --tty TTY --insecure http://127.0.0.1:8480

A FAULT is a name, some with =VALUE:

    host-on        the host is on: every job is refused
    power-busy     a host power operation is in progress, whenever asked
    busy           another client holds the slot, for a measurement
    no-service     this firmware has no card writer: no /sd
    production     the production image: no sd hold and no sd fill, which
                   are the test build's, and the shell prints the help of
                   sd for them
    https-only     this firmware serves HTTPS, and answers here only with
                   a redirect to it
    auto-on        auto power-on is enabled, until the shell's config host
                   auto_poweron disable: the host is on after a reset
    auto-unsaved   config host auto_poweron disable says it is done, and
                   the flash keeps the setting it had: its save failed
    no-storage     the config storage did not mount: config show -f says
                   there is none, and nothing is saved
    rails          the slot's rail does not come up
    no-card        the slot is empty
    no-answer      card detect says a card is there and none answers
    no-data        a card answers and sends no data: its initialisation
                   stands still until the SD controller gives up
    no-detect      this image has no card-detect line, as the stand-in's
    cd-stuck       card detect says present whatever the slot holds
    cd-inverted    card detect reads the wrong way round
    read           no read of the card works: not even the first
    read=N         a read fails once N bytes of an image are read back
    write=N        a write fails once N bytes of an image are written
    verify=OFF     the card does not keep the byte at OFF of what it is
                   written
    pattern        data that is all 0f is not taken by the card
    slow-card      the card takes seven seconds to initialise: longer
                   than the BMC keeps an upload waiting
    stall=N        the card stops answering after N bytes of a write: the
                   job never ends and is reported stalled
    timeout=N      the card takes no more data after N bytes of a write:
                   the job stands still until the SD controller gives up,
                   then fails as a write
    left           a write that an earlier client left stands still in
                   the slot, until the SD controller gives up on it
    reset=N        the BMC resets after N bytes of a write: for 3 s it
                   answers nothing, then it knows of no job
    reset-probe    the BMC resets when a probe has brought the rails up
    hot-reset      the BMC resets when the card is put back into the slot
    boot-mute=S    a BMC that resets says nothing on its console for S
                   seconds, and what is typed then is lost
    stranger       the console of a BMC that has reset is another BMC's:
                   vpd show gives another UUID there, the address its own
    gone=N         after N bytes of a write the BMC is gone for good
    interlock      host power on is not refused while a job runs
    off-works      a power off is not refused while a job holds the rail
    lines=ABCD     the BMC's data lines D0 to D3 reach the card's lines
                   A, B, C and D (0213: D1 and D2 are swapped): what
                   the card holds reads differently anywhere else
    rxerr          the Ethernet driver runs out of receive buffers during
                   a write of a megabyte or more

POST /sim/card with {"present": false} takes the card out of the slot and
with true puts it back; GET /sim/state says what the simulated board has
done. Neither is the firmware's.
"""
import argparse
import base64
import contextlib
import http.server
import importlib.util
import json
import os
import re
import sys
import threading
import time
import tty
import uuid
import zlib

MIB = 1024 * 1024
SECTOR = 512
CHUNK = 8192            # CONFIG_APP_SD_CHUNK_SIZE
UPLOAD_S = 60           # SD_UPLOAD_S
ROOM_S = 5              # SD_ROOM_MS
# The errors a job of this board can end in, as src/sd.c spells them
ERRORS = ("slot power failed", "no card", "card init failed", "read failed", "write failed",
          "image larger than card", "aborted", "upload stalled", "upload ended early",
          "verify mismatch")
# Zephyr's numbers for the errors that the handler of POST /sd/write logs
ERRNO = {"EPERM": 1, "EBUSY": 16, "EPIPE": 32, "ETIMEDOUT": 116, "EALREADY": 120}
PROMPT = "uart:~$ "     # of the BMC's shell
# test-sd.py beside this, for the data of sd fill
_spec = importlib.util.spec_from_file_location(
    "test_sd", os.path.join(os.path.dirname(os.path.abspath(__file__)), "test-sd.py"))
KIT = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(KIT)


def line_table(to):
    """The bytes with, in each half, bit i moved to bit to[i]: what a card
    receives whose line to[i] is the BMC's line i"""
    def half(x):
        return sum(((x >> i) & 1) << to[i] for i in range(4))
    return bytes(half(v >> 4) << 4 | half(v & 15) for v in range(256))


class Card:
    """What the slot holds: megabytes that were written, in RAM or in a file"""

    def __init__(self, size, path):
        self.size = size
        self.present = True
        self.chunks = {}
        self.fd = None
        self.written = 0
        if path:
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)

    def write(self, off, data):
        self.written += len(data)
        if self.fd is not None:
            os.pwrite(self.fd, data, off)
            return
        pos = 0
        while pos < len(data):
            c, at = divmod(off + pos, MIB)
            n = min(MIB - at, len(data) - pos)
            if c not in self.chunks:
                self.chunks[c] = bytearray(MIB)
            self.chunks[c][at:at + n] = data[pos:pos + n]
            pos += n

    def read(self, off, n):
        if self.fd is not None:
            return os.pread(self.fd, n, off).ljust(n, b"\0")
        out = bytearray()
        while len(out) < n:
            c, at = divmod(off + len(out), MIB)
            m = min(MIB - at, n - len(out))
            chunk = self.chunks.get(c)
            out += chunk[at:at + m] if chunk else bytes(m)
        return bytes(out)


class Feed:
    """The image on its way from the thread of the request to that of the
    job, as the in of struct sd_slot in src/sd.c: the job says how much it
    wants and sleeps until it has it, the request sleeps while the job is
    busy."""

    def __init__(self, size):
        self.cond = threading.Condition()
        self.want = 0
        self.buf = b""
        self.size = size
        self.left = size        # image bytes still to come; 0: none are taken
        self.stamp = 0.0
        self.end = False        # the sender has gone
        self.reset = False      # the BMC has reset: no sender gets an answer

    def fill(self, n, aborted, over):
        """sd_fill(): the next n bytes of the image, or the error the wait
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
        """sd_write_data(): None once the job has data, or the name of
        what stopped it"""
        end = time.monotonic() + ROOM_S     # one limit, however often it waits
        with self.cond:
            while data:
                if self.reset:
                    return "reset"
                if len(data) > self.left:
                    # No write takes them: it is over, or not that long
                    return "EPIPE"
                n = min(len(data), self.want - len(self.buf))
                if n:
                    self.buf += data[:n]
                    self.left -= n
                    self.stamp = time.monotonic()
                    data = data[n:]
                    if len(self.buf) == self.want:
                        self.cond.notify_all()
                    continue
                # No room: the card is busy with the chunk before, or the
                # job has not reached the card yet
                if not self.cond.wait(max(0, end - time.monotonic())) and \
                        time.monotonic() >= end:
                    return "ETIMEDOUT"
            return None

    def stop(self):
        """sd_write_end()"""
        with self.cond:
            self.end = True
            self.cond.notify_all()

    def begin(self, size, offset):
        """sd_write_begin() for an offset that is not 0: are these the
        next bytes of the write that is under way"""
        with self.cond:
            return not self.end and self.size == size and \
                self.size - self.left == offset

    def close(self, reset=False):
        """The end of a job in sd_thread_fn(): no more of the image is
        taken, and a sender that waits for room is woken. reset: the BMC
        has reset, and no sender gets an answer."""
        with self.cond:
            self.left = 0
            self.reset = self.reset or reset
            self.cond.notify_all()


class Made:
    """The image of sd fill, which the job makes itself where Feed would
    bring it: sd_fill() in the board validation build. Nothing is sent,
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
        return "EPIPE"      # the pipe stays closed: no upload joins the job

    def stop(self):
        pass

    def begin(self, size, offset):
        return False

    def close(self, reset=False):
        pass


class Stale(Exception):
    """A job's thread finds that the BMC has reset since: the board is no
    longer that job's, and the thread ends"""


class Board:
    def __init__(self, a, faults):
        self.a = a
        self.f = faults
        self.card = Card(a.card_size, a.card)
        self.lock = threading.Lock()
        self.console = None     # the pty's master end
        self.typing = threading.Lock()  # one writer to it at a time
        self.busy = False       # the shell is running a command
        self.uuid = str(uuid.uuid4())   # of this BMC: vpd show and Redfish give it
        self.console_uuid = self.uuid   # what vpd show gives: another's under the fault stranger
        self.mute = 0.0         # nothing on the console until then: a BMC that boots
        self.t0 = time.monotonic()
        self.down = 0.0         # no HTTP answer until then: a BMC that resets
        self.power_ups = 0
        self.jobs = 0
        self.auto_on = "auto-on" in faults  # the BMC's setting: config show says it
        self.auto_saved = 1 if self.auto_on else None  # in its flash, config show -f: None for not stored
        self.boot()
        if "host-on" in faults:
            self.host_on = True
        if "no-card" in faults:
            self.card.present = False
        self.to_card = self.from_card = None
        if "lines" in faults:
            to = [int(c) for c in faults["lines"]]
            self.to_card = line_table(to)
            self.from_card = line_table([to.index(i) for i in range(4)])
        if "busy" in faults:
            self.state, self.hold = "holding", True
        if "left" in faults:
            self.state, self.size, self.stuck = "writing", 4096, True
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

    def give_up(self, gen):
        """A write to a card that takes no more data: the job stands still
        until the SD controller gives up on it"""
        with self.mine(gen):
            self.stuck = True
        self.wait(gen, self.a.data_timeout)
        self.log("err", "stm32_sdmmc", "sd write error 4")
        return self.end(gen, "write failed")

    def boot(self):
        """What a reset of the BMC leaves"""
        self.gen = getattr(self, "gen", 0) + 1
        self.state = "idle"
        self.result = "none"
        self.error = ""
        self.size = 0
        self.done = 0
        self.card_size = 0
        self.crc = 0
        self.card_detect = ""
        self.boot_sig = False
        self.abort = False
        self.alive = time.monotonic()
        self.stuck = False
        self.host_on = False
        self.rails = False
        self.hold = False
        self.held = False       # the shell holds host rails: power hold
        self.feed = Feed(0)
        self.uploading = False  # a request holds POST /sd/write

    # ---------------------------------------------------------- the console

    def put(self, data, busy=None, prompt=False):
        """Bytes for the console, if there is one. busy says whether the shell runs a command from
        this write on; prompt asks for the shell's prompt behind the bytes unless it does"""
        if self.console is None:
            return
        with self.typing:
            if busy is not None:
                self.busy = busy
            if time.monotonic() < self.mute:
                return
            os.write(self.console, data + (PROMPT.encode() if prompt and not self.busy else b""))

    def log(self, level, module, text):
        """A line of the BMC's log, on the console: Zephyr prints one in place of the shell's prompt,
        and the prompt again behind it. One that comes while a command runs has no prompt behind
        it: that follows what the command prints"""
        t = time.monotonic() - self.t0
        stamp = "[%02d:%02d:%02d.%03d,000]" % (t // 3600, t // 60 % 60, t % 60, t * 1000 % 1000)
        self.put(f"{stamp} <{level}> {module}: {text}\r\n".encode(), prompt=True)

    def out(self, text):
        self.put((text + "\r\n").encode())

    # --------------------------------------------------------------- status

    def status(self):
        stalled = self.state != "idle" and (
            self.stuck and time.monotonic() - self.alive > self.a.stalled_after)
        return {"slot": self.a.slot, "state": self.state, "stalled": stalled,
                "host_off": not self.host_on, "size": self.size,
                "done": min(self.done, self.size), "card_size": self.card_size,
                "result": self.result, "error": self.error if self.result == "failed" else "",
                "crc32": "%08x" % self.crc, "card_detect": self.card_detect,
                "boot_signature": self.boot_sig}

    def start(self, size, probe, hold=0, fill=None):
        """sd_start(): None, or the errno of a job that is not taken. fill:
        sd fill's (pattern, seed), whose job makes its own image"""
        with self.lock:
            if self.state != "idle":
                return "EALREADY"
            if "power-busy" in self.f or self.held:
                return "EBUSY"
            if self.host_on:
                return "EPERM"
            self.state = "starting"
            self.abort = False
            self.size = size
            self.done = 0
            self.card_size = 0
            self.crc = 0
            self.card_detect = ""
            self.boot_sig = False
            self.hold = bool(hold)
            self.result = "none"
            self.alive = time.monotonic()
            self.stuck = False
            self.jobs += 1
            self.feed = Made(size, *fill) if fill else Feed(size)
            self.thread(self.job, size, probe, hold, self.gen, self.feed)
        return None

    # ------------------------------------------------------------------ job

    def wired(self):
        """Has this image a card-detect line"""
        return not self.a.nucleo and "no-detect" not in self.f

    def detect(self):
        if "cd-stuck" in self.f:
            return True
        return self.card.present != ("cd-inverted" in self.f)

    def end(self, gen, error):
        """The end of a job in sd_thread_fn(): the slot is given back, then
        a sender that still waits is told"""
        with self.mine(gen):
            if self.rails:
                self.rails = False
                self.log("inf", "wallabmc_power", "Host rails released")
            if error:
                self.log("err", "wallabmc_sd", f"{self.a.slot}: {error}")
            elif self.size and not self.hold:
                self.log("inf", "wallabmc_sd",
                         f"{self.a.slot}: wrote {self.size} bytes, crc32 {self.crc:08x}")
            self.error = error or self.error
            self.result = "failed" if error else "ok"
            # In one step, under the lock that a job starts under: a new job
            # must not come between
            self.state = "idle"
            self.feed.close()

    def hang(self, gen):
        """A card that stops answering: the job never ends"""
        with self.mine(gen):
            self.stuck = True
            self.alive = time.monotonic()
        while True:
            self.wait(gen, 1)

    def store(self, off, data):
        """One write of sectors; False if the card refuses it"""
        limit = int(self.f["write"]) if "write" in self.f else None
        if limit is not None and off + len(data) > limit and off:
            self.log("err", "stm32_sdmmc", "sd write error 2")
            self.log("err", "wallabmc_sd", f"{self.a.slot}: write of {len(data) // SECTOR} "
                     f"sectors at {off // SECTOR} failed")
            return False
        if "pattern" in self.f and data.count(b"\x0f") == len(data):
            self.log("err", "stm32_sdmmc", "sd write error 2")
            return False
        if "verify" in self.f:
            at = int(self.f["verify"], 0) - off
            if 0 <= at < len(data):
                data = data[:at] + bytes([data[at] ^ 1]) + data[at + 1:]
        if self.to_card:
            data = data.translate(self.to_card)
        self.card.write(off, data)
        return True

    def fetch(self, off, n):
        data = self.card.read(off, n)
        return data.translate(self.from_card) if self.from_card else data

    def job(self, size, probe, hold, gen, feed):
        slot = self.a.slot
        if not self.a.nucleo:
            # The slot's rail, with the host held in reset
            if "rails" in self.f:
                self.wait(gen, 1.0)
                self.log("err", "wallabmc_power",
                         "POWER_5V_EN: PWR_GOOD_5V not good after 1000 ms")
                self.log("err", "wallabmc_power", "Power on failed at POWER_5V_EN, powering off")
                return self.end(gen, "slot power failed")
            with self.mine(gen):
                self.rails = True
                self.power_ups += 1
                self.log("inf", "wallabmc_power",
                         "Host rails held up to MPM54304_EN, host in reset")
            self.wait(gen, 0.05)
        if self.wired():
            with self.mine(gen):
                self.card_detect = "present" if self.detect() else "absent"
            if not self.detect() and not hold:
                return self.end(gen, "no card")
        if hold:
            # The slot powered and at the MCU, the card left alone
            with self.mine(gen):
                self.state = "holding"
                self.log("inf", "wallabmc_sd", f"{slot}: held for {hold} s")
            until = time.monotonic() + hold
            while time.monotonic() < until:
                self.wait(gen, 0.1)
                with self.mine(gen):
                    self.alive = time.monotonic()
                    if self.wired():
                        self.card_detect = "present" if self.detect() else "absent"
                # After the wait, as in sd_hold(): an abort during the last
                # wait counts too
                if self.abort:
                    return self.end(gen, "aborted")
            return self.end(gen, None)
        if probe and "reset-probe" in self.f:
            return self.reset(gen)
        # The card's initialisation
        self.wait(gen, 7 if "slow-card" in self.f else 0.1)
        if not self.card.present or "no-answer" in self.f:
            self.log("err", "stm32_sdmmc", "failed to init stm32_sdmmc (ErrorCode 0x4)")
            return self.end(gen, "card init failed")
        if "no-data" in self.f:
            # Nothing comes on D0: the SD controller waits out its time limit
            with self.mine(gen):
                self.stuck = True
                self.alive = time.monotonic()
            self.wait(gen, self.a.data_timeout)
            self.log("err", "stm32_sdmmc",
                     "failed to configure wide bus operation (ErrorCode 0x8)")
            return self.end(gen, "card init failed")
        with self.mine(gen):
            self.card_size = self.card.size

        if probe:
            # sd_job_read(): no read once the job has been asked to stop
            if self.abort:
                return self.end(gen, "aborted")
            if "read" in self.f and self.f["read"] is True:
                self.log("err", "stm32_sdmmc", "sd read error 2")
                self.log("err", "wallabmc_sd", f"{slot}: read of 1 sectors at 0 failed")
                return self.end(gen, "read failed")
            with self.mine(gen):
                self.boot_sig = self.fetch(0, SECTOR)[510:] == b"\x55\xaa"
                self.log("inf", "wallabmc_sd",
                         f"{slot}: {self.card.size // MIB} MiB card, sector 0 "
                         f"{'ends' if self.boot_sig else 'does not end'} in 55 AA")
            return self.end(gen, None)

        if size > self.card.size:
            return self.end(gen, "image larger than card")

        with self.mine(gen):
            self.state = "writing"
            self.log("inf", "wallabmc_sd", f"{slot}: writing {size} bytes")
        crc = 0
        sector0 = b""
        got = 0
        rate = self.a.rate * MIB
        while got < size:
            buf, error = feed.fill(min(CHUNK, size - got), lambda: self.abort,
                                   lambda: gen != self.gen)
            if error == "reset":
                return None
            if error:
                return self.end(gen, error)
            with self.mine(gen):
                self.alive = time.monotonic()
            crc = zlib.crc32(buf, crc)
            padded = buf.ljust(-(-len(buf) // SECTOR) * SECTOR, b"\0")
            if got == 0:
                # The first chunk goes to the card with sector 0 zeroed, and
                # the image's sector 0 only when the rest has read back
                # right. Nothing is written before the first chunk is whole
                sector0 = padded[:SECTOR]
                padded = bytes(SECTOR) + padded[SECTOR:]
            for name in ("stall", "reset", "gone"):
                if name in self.f and got + len(buf) > int(self.f[name]) and got:
                    if name == "stall":
                        self.hang(gen)
                    if name == "gone":
                        os._exit(0)
                    return self.reset(gen)
            if "timeout" in self.f and got + len(buf) > int(self.f["timeout"]) and got:
                return self.give_up(gen)
            # sd_job_write(): no write once the job has been asked to stop
            if self.abort:
                return self.end(gen, "aborted")
            with self.mine(gen):
                stored = self.store(got, padded)
                if stored:
                    got += len(buf)
                    self.done = got
                    self.alive = time.monotonic()
            if not stored:
                return self.end(gen, "write failed")
            if rate:
                self.wait(gen, len(buf) / rate)
            if "rxerr" in self.f and size >= MIB and got % MIB < CHUNK and isinstance(feed, Feed):
                self.log("err", "eth_stm32_hal", "Failed to obtain RX buffer")
        # sd_verify(), the read-back that every write has. Sector 0 is
        # still zero on the card: the image's is summed in its place
        with self.mine(gen):
            self.crc = crc
            self.done = 0
            self.state = "verifying"
        back = 0
        off = 0
        while off < size:
            n = min(CHUNK, size - off)
            if self.abort:
                return self.end(gen, "aborted")
            if "read" in self.f and (self.f["read"] is True or
                                     off + n > int(self.f["read"])):
                self.log("err", "stm32_sdmmc", "sd read error 2")
                self.log("err", "wallabmc_sd", f"{slot}: read of "
                         f"{-(-n // SECTOR)} sectors at {off // SECTOR} failed")
                return self.end(gen, "read failed")
            with self.mine(gen):
                data = self.fetch(off, n)
                if off == 0:
                    data = sector0[:n] + data[SECTOR:]
                back = zlib.crc32(data, back)
                off += n
                self.done = off
                self.alive = time.monotonic()
            if rate:
                self.wait(gen, n / rate)
        if back != crc:
            return self.end(gen, "verify mismatch")

        # The end of sd_write(): the card has read back right. Sector 0
        # goes on it last, and is read back as well
        with self.mine(gen):
            error = "aborted" if self.abort else None
            if not error and not self.store(0, sector0):
                error = "write failed"
            if not error and self.fetch(0, SECTOR) != sector0:
                error = "verify mismatch"
            if not error and self.abort:
                error = "aborted"
            if error:
                # An image whose last step failed must not look whole
                self.store(0, bytes(SECTOR))
        return self.end(gen, error)

    def reset(self, gen=None):
        """A BMC that resets: silent for 3 s, then as after a boot. gen:
        the job whose fault it is, which resets no board but its own."""
        with self.lock if gen is None else self.mine(gen):
            self.down = time.monotonic() + 3
            self.mute = time.monotonic() + float(self.f.get("boot-mute", 0))
            if "stranger" in self.f:
                self.console_uuid = str(uuid.uuid4())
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
        """Redfish On and ForceOff: the HTTP status"""
        with self.lock:
            if on:
                if self.state != "idle" and "interlock" not in self.f:
                    self.log("wrn", "wallabmc_power", "Host power on locked out")
                    return 503
                if self.a.nucleo:
                    # No power-good input is wired on the stand-in
                    self.log("err", "wallabmc_power",
                             "Power on failed at POWER_5V_EN, powering off")
                    return 500
                if not self.host_on:
                    self.log("inf", "wallabmc_power", "System Power State changed to: ON")
                self.host_on = True
                return 204
            if self.rails and "off-works" not in self.f:
                self.log("wrn", "wallabmc_power",
                         "Host rails held for a borrower; power off refused")
                return 503
            self.rails = False
            if self.host_on:
                self.log("inf", "wallabmc_power", "System Power State changed to: OFF")
            self.host_on = False
            return 204


def handler_for(board, auth):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def answer(self, code, body=None, whole=True):
            """whole=False: as the BMC answers before it has the whole body
            of a request: chunked, without the chunk that ends an answer.
            The web server sends that chunk when the request has ended."""
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if whole:
                # Chunked and ended by the chunk of length 0, as the BMC's web
                # server sends every answer of a dynamic resource
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                if data:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.write(b"0\r\n\r\n")
                return None
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if data:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            return None

        def gone(self):
            """True while the BMC resets: the connection is dropped unanswered"""
            if time.monotonic() < board.down:
                self.close_connection = True
                return True
            return False

        def do_GET(self):
            if self.gone():
                return None
            if self.path == "/sim/state":
                return self.answer(200, {
                    "jobs": board.jobs, "power_ups": board.power_ups, "rails": board.rails,
                    "state": board.state,
                    "written": board.card.written, "host_on": board.host_on, "auto_on": board.auto_on, "auto_saved": board.auto_saved,
                    "card_present": board.card.present,
                    "sector0": board.card.read(0, SECTOR).hex()})
            if "https-only" in board.f:
                return self.answer(308)
            if self.path == "/sd/write" and "no-service" not in board.f:
                return self.answer(405)
            if self.path not in ("/sd", "/redfish/v1/Managers/bmc",
                                 "/redfish/v1/Systems/system") or \
                    (self.path == "/sd" and "no-service" in board.f):
                return self.answer(404)
            if self.headers.get("Authorization") != auth:
                return self.answer(401)
            if self.path == "/sd":
                return self.answer(200, board.status())
            if self.path == "/redfish/v1/Systems/system":
                return self.answer(200, {
                    "PowerState": "On" if board.host_on else "Off",
                    "PowerRestorePolicy": "AlwaysOn" if board.auto_on
                    else "AlwaysOff"})
            return self.answer(200, {"FirmwareVersion": "sim", "UUID": board.uuid})

        def begin(self, size):
            """The first call of sd_write_handler() in src/sd_http.c for a
            request: the HTTP status that turns the request down, or None
            once the writer knows which bytes the request brings"""
            def no(code, why):
                board.log("err", "wallabmc_sd", "SD write: " + why)
                return code

            if self.headers.get("Authorization") != auth:
                return no(401, "failed to authenticate")
            if size <= 0:
                return no(411, "no content-length")
            at, total = 0, size
            rng = self.headers.get("Content-Range")
            if rng is not None:
                m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", rng)
                if not m or not int(m.group(1)) <= int(m.group(2)) < int(m.group(3)):
                    return no(416, "bad content-range")
                at, last, total = (int(g) for g in m.groups())
                if size != last - at + 1:
                    return no(400, "content-range doesn't match the content-length")
            # sd_write_begin(): offset 0 starts a write, and any other must
            # be where the write that is under way stands
            if at == 0:
                why = board.start(total, False)
            else:
                why = None if board.feed.begin(total, at) else "EPIPE"
            if why:
                return no(409, f"{size} bytes at {at} of {total} refused "
                          f"(err=-{ERRNO[why]})")
            return None

        def upload(self):
            """POST /sd/write: the body, the image or one piece of it, goes
            to the job as it arrives. The answers are those of
            sd_write_handler() in src/sd_http.c: a bare status, as soon as
            there is one. The rest of a request that has its answer is read
            and dropped."""
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = 0
            code = self.begin(size)
            if code:
                self.answer(code, whole=False)
            feed = board.feed
            left = max(size, 0)
            # The web server closes a connection that brings nothing
            self.connection.settimeout(board.a.idle)
            while left:
                try:
                    piece = self.rfile.read1(min(4096, left))
                except OSError:
                    piece = b""
                if not piece or time.monotonic() < board.down:
                    # The client went away, or the BMC did
                    if not code:
                        feed.stop()
                    self.close_connection = True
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
                    board.log("err", "wallabmc_sd", f"SD write: failed with {left} bytes "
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
            if self.path.partition("?")[0] == "/sd/write" and \
                    "no-service" not in board.f and "https-only" not in board.f:
                # One request at a time has the resource, until it has ended
                # or its connection has closed: the web server turns a
                # second one away itself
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
            if self.path == "/sim/card":
                board.card.present = bool(json.loads(raw)["present"])
                if board.card.present and "hot-reset" in board.f:
                    board.reset()
                return self.answer(204)
            if "https-only" in board.f:
                return self.answer(308)
            # A probe, a hold and an abort are the shell's
            if not self.path.endswith(("/Manager.Reset", "/ComputerSystem.Reset")):
                return self.answer(404)
            if self.headers.get("Authorization") != auth:
                return self.answer(401)
            if self.path.endswith("Manager.Reset"):
                try:
                    kind = json.loads(raw)["ResetType"]
                except (ValueError, KeyError, TypeError):
                    return self.answer(400)
                if kind != "ForceRestart":
                    return self.answer(400)
                # The BMC resets without an answer
                board.log("wrn", "wallabmc", "Rebooting BMC")
                board.reset()
                self.close_connection = True
                return None
            if self.path.endswith("ComputerSystem.Reset"):
                try:
                    kind = json.loads(raw)["ResetType"]
                except (ValueError, KeyError, TypeError):
                    return self.answer(400)
                if kind not in ("On", "ForceOff"):
                    return self.answer(400)
            return self.answer(board.power(kind == "On"))

    return Handler


def bench(board, words):
    """The commands that scripts/bringup/board-test.py types before and between its checks, answered
    as the board validation build answers them: the lines, or None for a command that is not one of
    them. The shell's hold of the host rails and a job have one lockout between them: each is refused
    while the other has it. The firmware refuses host power on and off during the hold as well, and
    the hold itself under the fault power-busy; this board does neither."""
    cmd = " ".join(words)
    if cmd == "vpd show":
        return [f"BMC UUID: {board.console_uuid}", "BMC version: sim", "BMC Zephyr version: sim",
                "BMC board target: atlantis_slt_mcu/stm32f746xx/test"]
    if cmd == "gpio devices":
        return ["Device           Other names", "gpio@40020000    gpioa"]
    if words[:2] == ["gpio", "conf"]:
        return []
    if words[:2] == ["gpio", "get"]:
        return ["0"]
    if words[:2] == ["power", "hold"] and len(words) == 3:
        with board.lock:
            if board.held:
                return ["rails are held: power release first"]
            if board.state != "idle" or board.host_on:
                return ["host power could not be locked out (err=-%d)" % (16 if board.state != "idle" else 1)]
            board.held = True
        board.log("inf", "wallabmc_power", f"Host rails held up to {words[2]}, host in reset")
        return []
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
        return [] if board.power(False) == 204 else ["power off failed (err=-16)"]
    if cmd == "power release":
        with board.lock:
            if not board.held:
                return ["no rails are held by the shell"]
            board.held = False
        board.log("inf", "wallabmc_power", "Host rails released")
        return []
    return None


def typed(board, master):
    """The lines typed on the console, as Zephyr's shell on a serial port takes them: what is typed is
    echoed, Enter, a carriage return or a line feed, ends a line, Ctrl-C drops it, and the prompt
    follows what the line's command prints. A line that comes in one read is echoed in one step with
    its end, so that no log line stands inside the echo, and none before the answer has the prompt
    behind it."""
    line = b""
    while True:
        echo = b""
        keys = os.read(master, 1024)
        if time.monotonic() < board.mute:
            line = b""
            continue
        for key in keys:
            if key not in b"\r\n\x03":
                line += bytes([key])
                echo += bytes([key])
                continue
            board.put(echo + b"\r\n", busy=True)
            if key != 3:
                yield line
            line = echo = b""
            board.put(PROMPT.encode(), busy=False)
        board.put(echo)


def shell(board, master):
    """The commands scripts/bringup/test-sd.py and board-test.py type, answered as the BMC's shell
    does"""
    while True:
        for raw in typed(board, master):
            words = raw.decode(errors="replace").split()
            cmd = " ".join(words)
            host = "on" if board.host_on else "off"
            st = board.status()
            said = bench(board, words)
            if cmd == "power state":
                board.out("Host power state: " + host)
            elif cmd == "sd status":
                # As cmd_sd_status() in src/sd.c prints it, but for the number of a job's error
                board.out(f"{st['slot']}: {st['state']}{' (stalled)' if st['stalled'] else ''}, host {host}")
                if st["card_detect"]:
                    board.out(f"card detect {int(st['card_detect'] == 'present')}, as the job read it")
                if st["card_size"]:
                    board.out(f"card: {st['card_size'] // SECTOR} sectors ({st['card_size'] // MIB} MiB)")
                if st["result"] == "failed":
                    board.out(f"last job: failed: {st['error']} (err=-5)")
                elif st["result"] == "none" and st["state"] == "idle":
                    board.out("last job: none")
                elif not st["size"]:
                    board.out(f"last job: {'hold' if board.hold else 'probe'} "
                              f"{'ok' if st['result'] == 'ok' else 'running'}")
                elif st["result"] == "ok":
                    board.out(f"last job: ok, {st['size']} bytes, crc32 {st['crc32']}")
                else:
                    board.out(f"last job: running, {st['done']} of {st['size']} bytes")
            elif words[:2] in (["sd", "hold"], ["sd", "fill"]) and "production" in board.f:
                # Zephyr's shell, for a subcommand that sd does not have
                board.out("sd - SD card commands")
                board.out("Subcommands:")
                board.out("  status  : Show the slot and the last job.")
                board.out("  probe   : Initialise the card and read sector 0.")
                board.out("  abort   : Stop the running job.")
            elif cmd == "sd probe" or words[:2] == ["sd", "hold"]:
                probe = cmd == "sd probe"
                what = "sd probe" if probe else "sd hold"
                try:
                    seconds = 0 if probe else int(words[2]) if len(words) > 2 else 60
                    if not probe and not 1 <= seconds <= 600:
                        raise ValueError
                except ValueError:
                    board.out("sd hold failed: 1 to 600 seconds (err=-22)")
                    continue
                why = board.start(0, probe, seconds)
                if why:
                    board.out(f"{what} failed: " + {
                        "EALREADY": "a job is already running (err=-120)",
                        "EPERM": "host is not off (err=-1)",
                        "EBUSY": "host power operation in progress (err=-16)"}[why])
                    continue
                # sd_wait(): 30 s for a probe to end, or for a hold to start
                until = time.monotonic() + 30
                while (board.state == "starting" or (probe and board.state != "idle")) and \
                        time.monotonic() < until:
                    time.sleep(0.01)
                if board.state == "starting" or (probe and board.state != "idle"):
                    board.out(f"{what} still {'running' if probe else 'starting'}, "
                              "see sd status")
                elif board.result == "failed":
                    board.out(f"{what} failed: {board.error} (err=-5)")
                elif probe:
                    board.out(f"card: {board.card_size // SECTOR} sectors "
                              f"({board.card_size // MIB} MiB)")
                else:
                    board.out(f"{st['slot']}: held for {seconds} s, sd abort ends it")
            elif words[:2] == ["sd", "fill"]:
                # cmd_sd_fill(): Zephyr's shell takes 2 or 3 arguments
                if not 4 <= len(words) <= 5:
                    board.out("fill: wrong parameter count")
                    continue
                size = int(words[2]) if words[2].isdigit() else 0
                if not size:
                    board.out("sd fill failed: the size is a number of bytes above 0 (err=-22)")
                    continue
                seed = words[4] if len(words) > 4 else None
                bad = KIT.test_data_parse(size, words[3], seed)
                if bad:
                    board.out(f"sd fill failed: {bad} (err=-22)")
                    continue
                why = board.start(size, False, fill=(words[3], int(seed or 0)))
                if why:
                    board.out("sd fill failed: " + {
                        "EALREADY": "a job is already running (err=-120)",
                        "EPERM": "host is not off (err=-1)",
                        "EBUSY": "host power operation in progress (err=-16)"}[why])
                    continue
                # 30 s for the job to write, or to end
                until = time.monotonic() + 30
                while board.state == "starting" and time.monotonic() < until:
                    time.sleep(0.01)
                if board.result == "failed":
                    board.out(f"sd fill failed: {board.error} (err=-5)")
                elif board.state == "starting":
                    board.out("sd fill still starting, see sd status")
                else:
                    board.out(f"{st['slot']}: writing {size} bytes of test data, sd status follows it, "
                              "sd abort ends it")
            elif cmd == "sd abort":
                board.abort = True
            elif cmd == "bmc reboot":
                board.log("wrn", "wallabmc", "Rebooting BMC")
                board.reset()
            elif said is not None:
                for line in said:
                    board.out(line)
            elif cmd:
                board.out(words[0] + ": command not found")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("faults", nargs="*", metavar="FAULT")
    ap.add_argument("--http", type=int, default=8480, metavar="PORT",
                    help="the port of the HTTP endpoints (8480; 0: any free one)")
    ap.add_argument("--idle", type=float, default=30, metavar="S",
                    help="seconds after which the web server closes a connection\n"
                         "that brings nothing (30, as a BMC with its web interface)")
    ap.add_argument("--password", default="sim", help="the admin password (sim)")
    ap.add_argument("--nucleo", action="store_true",
                    help="the NUCLEO stand-in: no card detect, no rail for the slot,\n"
                         "and a host that does not power on")
    ap.add_argument("--card", metavar="FILE",
                    help="keep the card in FILE, for the --check-card of\n"
                         "scripts/bringup/test-sd.py")
    ap.add_argument("--card-size", type=int, default=15634268160, metavar="BYTES",
                    help="the size the card reports (15634268160)")
    ap.add_argument("--rate", type=float, default=8, metavar="MIB",
                    help="megabytes a second the card writes and reads (8; 0: no\n"
                         "time at all)")
    ap.add_argument("--data-timeout", type=float, default=179, metavar="S",
                    help="seconds after which the SD controller gives up on data\n"
                         "that does not come (179, as at 24 MHz)")
    ap.add_argument("--stalled-after", type=float, default=15, metavar="S",
                    help="seconds after which a job that does not move is reported\n"
                         "stalled (15, as the firmware)")
    a = ap.parse_args()
    a.slot = "S2"
    known = __doc__.split("A FAULT is a name")[1].split("POST /sim")[0]
    faults = {}
    for word in a.faults:
        name, eq, value = word.partition("=")
        if f"\n    {name}" not in known:
            ap.error(f"{word}: no such fault, --help names them")
        faults[name] = value if eq else True

    board = Board(a, faults)
    # A pseudo-terminal that is the BMC's console, for --tty
    master, slave = os.openpty()
    tty.setraw(slave)
    board.console = master
    print(f"console {os.ttyname(slave)}", flush=True)
    threading.Thread(target=shell, args=(board, master), daemon=True).start()
    auth = "Basic " + base64.b64encode(b"admin:" + a.password.encode()).decode()
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.http), handler_for(board, auth))
    print(f"SD card writer on http://127.0.0.1:{srv.server_address[1]}, password "
          f"{a.password}", flush=True)
    board.out("*** Booting MCUboot sim ***")
    board.log("inf", "wallabmc", "BMC boot complete")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
