#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
A terminal UI for a WallaBMC: the host consoles, BMC shell and JTAG
websockets, or raw TCP ports where the BMC serves no websocket, brought
out to local TCP ports, for a terminal program or
OpenOCD's remote_bitbang, the host's power state and controls, the board's
muxes, and the BMC's firmware version, reboot and update.

    wallabmctl.py -k wallabmc.local.net
        then  openocd -c 'set BMC 127.0.0.1' -f ascalon-bmc.cfg
              nc 127.0.0.1 5001

A BMC that serves no HTTPS, such as the P550's, is given as http://address, or
as an address alone when nothing answers on port 443, and --insecure: everything, the password included, then crosses the network in the clear.

Up and Down select an endpoint or an action, through all the menus, and
Enter opens the endpoint's menu, or runs the action after a confirmation.
An endpoint's menu attaches the terminal to the console, Enter ~ . brings
it back, logs the console to a file, arms the YMODEM sender with a file,
sets the console's baud rate, which the BMC keeps across reboots, or
disconnects the endpoint's local client. Input to the host console is
paced by pings, so that it is never far ahead of the BMC's UART: see
ws-pipe.py, which connects a console to a pipeline.

An endpoint's websocket is held while anything wants it: the terminal or
a local client, a log file, or an armed YMODEM sender, so that a console
is logged, and a receiver on the host served, with nobody attached. A
link lost to a BMC reboot is got back, and the terminal, the client and
the log are told, in lines like [<----- BMC connection lost, reconnecting
----->] that the BMC's own output can't be mistaken for. A link the BMC
closes, as it does on its own error or when it refuses a console already
in use, is let go, and the menu offers to connect again; so is one that
cannot be made in a few tries, as when the BMC serves no more
connections, with the reason as its state. A BMC reboot asked for here
lets every link go first, and gets them back as the BMC comes up.

Armed, the YMODEM sender watches a host console for a receiver asking for
a file, U-Boot's loady or lrzsz's rb on the host, announces it, sends the
file, and gives the console back; Ctrl-C aborts a transfer. The sender
stays armed for the next receiver, until disarmed.

The board's muxes, the signal routers the BMC drives, the host UART's say,
are listed with the route chosen for each, and Enter on one offers its
routes; the BMC keeps the choice across reboots. A mux a subsystem holds
for a while, as the JTAG daemon holds a chain's for a session, shows who
has it on what, and is not moved until it is let go. A console whose UART
is routed away from the BMC says so in its state, and sees nothing until
it is routed back.

The firmware update asks for the image, offering the last one, typed with
Tab completion or picked from a tree of the directory typed so far, and
runs fw-upload.py from the same directory on it, with the terminal; the
BMC reboot then installs it.

The admin password is -p, $WALLABMC_PASSWORD or prompted for. Requires the
websockets package, version 14 or later, and textual.
"""
import argparse
import asyncio
import base64
import getpass
import glob
import http.client
import json
import os
import socket
import ssl
import sys
import termios
import time
import tty
from urllib.parse import urlsplit

# The probe for an address alone is bmc_upload's, beside this file
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bmc_upload import probe_scheme  # noqa: E402

import websockets
import websockets.exceptions
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, DirectoryTree, Footer, Header, Input, Static

if int(websockets.__version__.split(".")[0]) < 14:
    sys.exit(f"websockets {websockets.__version__} is too old, 14 or later is needed")

# The firmware's Redfish URLs are fixed
SYSTEM = "/redfish/v1/Systems/system"
MANAGER = "/redfish/v1/Managers/bmc"
CONSOLES = MANAGER + "/SerialInterfaces"  # the host consoles, each with its websocket path
NETWORK_PROTOCOL = MANAGER + "/NetworkProtocol"  # lists the JTAG chains, each with its websocket path
HOST_CONSOLE = "/console/host"  # the one console of a BMC that doesn't list them

# The websockets brought out to local TCP ports. Input to a host console is
# paced by pings, which it answers once the input before has gone out of the
# UART; the BMC shell doesn't answer pings; JTAG answers each request anyway,
# and a pong per write would only add a round trip.
LOCAL = "127.0.0.1"
BMC_SHELL_PORT = 5000
CONSOLE_PORT = 5001  # the first host console; the next ones follow, in Redfish's order
BAUDS = (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1500000, 3000000)  # offered for a console
JTAG_PORT = 7777  # the first JTAG chain, likewise: the numbers of the BMC's own TCP ports

# The host menu is the ComputerSystem.Reset types; the BMC menu is the
# firmware update, which is fw-upload.py beside this script, and the reboot
POWER = {"On": "Host power on", "ForceOff": "Host power off", "PowerCycle": "Host power cycle",
         "ForceRestart": "Host reset"}
BMC_ACTIONS = {"fw_update": "BMC firmware update", "bmc_reboot": "BMC reboot"}
FW_UPLOAD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fw-upload.py")

# Each frame is one TLS record, which the BMC can't receive beyond 4 KiB
CHUNK = 2048
PROBE_TIMEOUT = 2  # seconds for the first pong before concluding they don't come
PONG_TIMEOUT = 10  # seconds for a later pong before giving up on pacing
REDFISH_TIMEOUT = 20  # seconds, a TLS handshake with the BMC takes several
POLL = 5  # seconds between status polls

DEBUG = None  # a file for the diagnostic log when --debug gives one


def dlog(msg):
    """Append a timestamped line to the diagnostic log, if one was asked for."""
    if DEBUG is not None:
        DEBUG.write(f"{time.monotonic():11.3f}  {msg}\n")
        DEBUG.flush()

# YMODEM, to a receiver on the host such as U-Boot's loady or lrzsz's rb
SOH, STX, EOT, ACK, NAK, CAN = 1, 2, 4, 6, 0x15, 0x18
CANCEL = bytes([CAN] * 8 + [8] * 8)  # as lrzsz cancels: the backspaces tidy a terminal
ASKS = (ord("C"), NAK, ord("G"))  # how a receiver asks for a file: with CRC blocks, checksum ones or streaming
YMODEM_ASKS = 2  # how many times a receiver asks, over at least YMODEM_ASKING seconds, before it is served
YMODEM_ASKING = 5
# The receiver keeps the time: it NAKs a block that didn't come, or didn't check, or asks again,
# when its own wait runs out, rb after ten seconds and loady after two, and only then is a block
# sent again. Seconds of nothing at all from the receiver, once a block has gone out of the UART,
# before it is given up as dead
YMODEM_TIMEOUT = 30
# Seconds a NAK, or an asking, is held before the block goes again, for the ACK that follows an
# asking that crossed the block on its way: a receiver asks on its own clock while it waits, and
# an asking sent before the block had arrived isn't a request for it again. On a raw TCP port no
# pong says when the block has gone out of the UART, and the ACK can be a block's time behind
# the asking: 1 KiB takes 1.1 s at 9600 baud
YMODEM_SETTLE = 1
YMODEM_RAW_SETTLE = 3
YMODEM_RETRIES = 10  # copies of a block the receiver NAKs before giving up; an ACK resets the count, so it is per block
# seconds for the receiver to ask for the data once it has ACKed the header: U-Boot's loady asks
# only when its own 2 s wait for a block has run out, and after 2 s more of silence
YMODEM_ASK_TIMEOUT = 10
YMODEM_NEXT_TIMEOUT = 3  # seconds for the receiver to ask for the next file once it has ACKed the EOT; rb asks within one
# A streaming (G) send puts out this much between the pongs that keep it near the UART. The pong
# comes once the UART has taken what went before it, so this is less than a PONG_TIMEOUT's worth of
# the slowest UART: at 9600 baud, the RCPU console's rate until the OTP full-speed option is fused,
# 4 KiB takes 4.3 s
YMODEM_STREAM_PACE = 4 * 1024


def crc16_table():
    table = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
        table.append(crc & 0xFFFF)
    return table


CRC16 = crc16_table()


def crc16(data):
    """CRC-16/XMODEM"""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ CRC16[(crc >> 8) ^ b]
    return crc


def kib(n):
    return f"{n / 1024:.1f} KiB"


class Ymodem:
    """The sender of a file to a YMODEM receiver on the host, U-Boot's loady or lrzsz's rb.

    armed() is the file to send, or None. A receiver asks for a file with
    C, for blocks with a CRC, NAK, for a checksum, or G, for streaming
    without an answer per block, every second or so until a sender starts:
    ask() sees the asking in the host's output, and send() then does the
    transfer on the websocket, which carries nothing else meanwhile; the
    receiver's own progress report on the console is noise to it. Ctrl-C
    from the terminal or the local client aborts.
    """

    def __init__(self, armed):
        self.armed = armed
        self.active = False
        self.done = asyncio.Event()  # clear while a transfer has the websocket: other input waits on it
        self.done.set()
        self.aborted = False
        self.pending = bytearray()  # the host's bytes received and not yet looked at
        self.paced = False  # the console answers a ping once the input before it has gone out of the UART
        self.asks = 0  # how many times the receiver has asked, with nothing else said
        self.asking = None  # with which byte
        self.since = 0  # when it first asked

    def ask(self, chunk):
        """The receiver's asking byte, once it has asked YMODEM_ASKS times over YMODEM_ASKING seconds, else None.

        A chunk of the host's output that is nothing but the asking byte
        counts, the first one also when the asking ends a line of
        something else, the receiver's banner; anything else said starts
        the count over. A line of ordinary output that ends in a C, say,
        doesn't start a transfer alone.
        """
        line = chunk.rsplit(b"\n", 1)[-1].rsplit(b"\r", 1)[-1]
        asking = line[-1] if line and line[-1] in ASKS and line.count(line[-1]) == len(line) else None
        if self.active or asking is None or not self.armed() or asking != self.asking or len(line) != len(chunk):
            self.asks = 0
        if asking is None:
            return None
        if not self.asks:
            self.asking = asking
            self.since = time.monotonic()
        self.asks += len(line)
        if self.asks >= YMODEM_ASKS and time.monotonic() - self.since >= YMODEM_ASKING:
            self.asks = 0
            return asking
        return None

    def abort(self):
        self.aborted = True

    @staticmethod
    def block(seq, data, crc):
        head = bytes([STX if len(data) == 1024 else SOH, seq & 0xFF, 0xFF - (seq & 0xFF)])
        tail = crc16(data).to_bytes(2, "big") if crc else bytes([sum(data) & 0xFF])
        return head + data + tail

    async def answer(self, ws, deadline):
        """The receiver's next byte, None when none comes by the deadline."""
        while not self.pending:
            try:
                message = await asyncio.wait_for(ws.recv(), max(0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                return None
            self.pending += message.encode("utf-8") if isinstance(message, str) else message
        return self.pending.pop(0)

    async def asked(self, ws, timeout):
        """The receiver's next asking byte, None when it doesn't come in time."""
        deadline = time.monotonic() + timeout
        while (b := await self.answer(ws, deadline)) is not None:
            if b in ASKS:
                return b
        return None

    async def exchange(self, ws, block, wait=True, first=False):
        """Send a block until the receiver ACKs it. None, or why it failed.

        The receiver keeps the time: it NAKs a block that didn't come, or
        didn't check, or asks again, when its own wait for one runs out,
        rb after ten seconds and loady after two, each once it has drained
        what was still coming, so a copy sent for a NAK goes to a receiver
        listening on a quiet line, and nothing is sent before it is asked
        for. A NAK, or an asking, is held YMODEM_SETTLE, YMODEM_RAW_SETTLE
        on a raw TCP port, for the ACK that follows an asking that crossed
        the block on its way, and more of them in that time get the one
        copy. YMODEM_RETRIES copies NAKed over gives up, as does nothing at
        all from the receiver in YMODEM_TIMEOUT, a dead one; a CAN ends
        it; an abort is seen within half a second. The wait starts once the
        block has gone out of the UART, which a console's pong tells.
        """
        hold = YMODEM_SETTLE if self.paced else YMODEM_RAW_SETTLE
        copies = 0
        while True:
            if self.aborted:
                await ws.send(CANCEL)
                return "aborted"
            if copies == YMODEM_RETRIES:
                return f"{YMODEM_RETRIES} copies sent, none taken"
            await ws.send(block)
            copies += 1
            if not wait:
                if first and self.paced and not await pong(ws, PONG_TIMEOUT):
                    # A streaming receiver ACKs no header, but asks for the data once
                    # it has the header, and asked() times that from when it has gone
                    return "no pong from the BMC"
                return None
            if self.paced:
                # A 1 KiB block takes over a second to leave a 9600 baud UART, and
                # the receiver can't answer before it has: the pong says it has
                if not await pong(ws, PONG_TIMEOUT):
                    return "no pong from the BMC"
            deadline = time.monotonic() + YMODEM_TIMEOUT
            again = None  # when the receiver's NAK, or asking, gets the next copy
            while True:
                b = await self.answer(ws, min(again or deadline, time.monotonic() + 0.5))
                if b is not None:
                    deadline = time.monotonic() + YMODEM_TIMEOUT
                if self.aborted:
                    break  # the next copy is the cancel
                if b == ACK:
                    return None
                if b == CAN:
                    return "the receiver cancelled"
                if b in ASKS:
                    if again is None:
                        again = time.monotonic() + hold
                elif b is None:
                    if again is not None and time.monotonic() >= again:
                        break  # the copy asked for
                    if time.monotonic() >= deadline:
                        return f"nothing from the receiver in {YMODEM_TIMEOUT} s"
                # anything else is the receiver's own report, or noise

    async def give_up(self, ws, failed, outcome):
        """The transfer has failed: cancel it for the receiver, which may still be waiting for blocks and
        would otherwise take the console's next input as them, unless it ended the transfer itself.
        Returns the outcome."""
        if failed not in ("aborted", "the receiver cancelled"):
            try:
                await ws.send(CANCEL)
            except (websockets.exceptions.ConnectionClosed, ConnectionError):
                pass  # the link is gone, and the receiver's state with it
        return outcome

    async def send(self, ws, mode, report, paced=False):
        """Send the armed file to the receiver asking with mode. Returns the outcome, a line; report() gets
        the progress. paced: the console answers a ping once the input before it has gone out, which a
        streaming send waits for now and then; a raw TCP port answers none and paces by TCP alone."""
        path = self.armed()
        name = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                data = f.read()
            stat = os.stat(path)
        except OSError as e:
            return str(e)
        self.active = True
        self.done.clear()
        self.aborted = False
        self.paced = paced
        self.pending.clear()
        start = time.monotonic()
        try:
            # The receiver ACKs the file's header block, then asks again for its data; a streaming
            # receiver asks again with G and ACKs nothing until the EOT
            info = f"{name}\0{len(data)} {int(stat.st_mtime):o} {stat.st_mode & 0o777:o}".encode()
            info = info.ljust(128 if len(info) <= 128 else 1024, b"\0")
            failed = await self.exchange(ws, self.block(0, info, mode != NAK), wait=mode != ord("G"), first=True)
            if failed:
                return await self.give_up(ws, failed, f"{name}: {failed}")
            mode = await self.asked(ws, YMODEM_ASK_TIMEOUT)
            if mode is None:
                return await self.give_up(ws, "no answer", f"{name}: the receiver didn't ask for the data")
            crc = mode != NAK
            streaming = mode == ord("G")
            seq = 1
            sent = 0
            reported = 0
            while sent < len(data):
                size = 128 if len(data) - sent <= 128 else 1024
                block = data[sent:sent + size].ljust(size, b"\x1a")
                failed = await self.exchange(ws, self.block(seq, block, crc), wait=not streaming)
                if failed:
                    return await self.give_up(ws, failed, f"{name}: {failed} after {kib(sent)}")
                sent += len(block)
                seq += 1
                if streaming and paced and sent % YMODEM_STREAM_PACE == 0 and not await pong(ws, PONG_TIMEOUT):
                    # A streaming receiver ACKs nothing, so nothing else keeps the blocks from
                    # piling up in the socket buffers far ahead of the UART, where the link's
                    # keepalive ping would wait behind them and declare the link dead, and
                    # a dead link would go unnoticed until the EOT
                    return await self.give_up(ws, "no pong", f"{name}: no pong from the BMC after {kib(sent)}")
                if time.monotonic() - reported > 0.5:
                    reported = time.monotonic()
                    report(f"{name}: {kib(min(sent, len(data)))} of {kib(len(data))}")
            # EOT, which the receiver may NAK once, then its asking for the next
            # file, which the empty header ends: lrzsz doesn't answer that. On a
            # raw TCP port a streaming send has run ahead of the UART by what the
            # socket buffers hold, which at 9600 baud can outlast the wait here
            # while the transfer still goes through: raw ports and G mode matter
            # too little for now to pace them by the socket's own queue
            failed = await self.exchange(ws, bytes([EOT]))
            if failed:
                return await self.give_up(ws, failed, f"{name}: {failed} after the last block")
            if await self.asked(ws, YMODEM_NEXT_TIMEOUT) is not None:
                await ws.send(self.block(0, bytes(128), crc))
            return f"sent {name}, {len(data)} bytes in {time.monotonic() - start:.0f} s"
        finally:
            self.active = False
            self.done.set()


def nodelay(sock):
    """Small writes answered one at a time must not wait for delayed ACKs."""
    if sock is not None and sock.family != socket.AF_UNIX:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def socket_owner(local, peer):
    """The name and pid of the process behind the TCP peer of a local socket, "name (pid n)".

    Linux only, and only for the user's own processes: the socket's inode
    comes from /proc/net/tcp, the process from a link to it in /proc/*/fd.
    None when it can't be found.
    """
    def hex_addr(addr):
        host, port = addr
        return "%s:%04X" % (socket.inet_aton(host)[::-1].hex().upper(), port)

    try:
        with open("/proc/net/tcp") as f:
            rows = [line.split() for line in f.readlines()[1:]]
        inode = next(row[9] for row in rows if row[1] == hex_addr(peer) and row[2] == hex_addr(local))
        target = f"socket:[{inode}]"
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
                if any(os.readlink(f"/proc/{pid}/fd/{fd}") == target for fd in fds):
                    with open(f"/proc/{pid}/comm") as f:
                        return f"{f.read().strip()} (pid {pid})"
            except OSError:
                continue  # another user's process, or one that has gone
    except (OSError, StopIteration, ValueError):
        pass
    return None


class BMC:
    """A BMC's address and credentials, and the Redfish and websocket connections to it."""

    def __init__(self, url, password, insecure):
        self.plain = url.scheme == "http"  # a BMC that serves no HTTPS, such as the P550's
        self.host = url.netloc  # with the port and the brackets of an IPv6 address: for URLs
        self.hostname = url.hostname  # the host alone: for raw TCP connections, which have their own port
        self.url = f"{url.scheme}://{url.netloc}"
        self.password = password
        self.insecure = insecure
        self.ssl = ssl.create_default_context()
        if insecure:
            self.ssl.check_hostname = False
            self.ssl.verify_mode = ssl.CERT_NONE
        auth = base64.b64encode(f"admin:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}"}
        self.conn = None  # the kept-alive connection, reused across Redfish requests
        self.lock = asyncio.Lock()  # one request at a time over the one connection

    def _close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None

    def _request(self, method, path, body):
        """Runs in a worker thread. One kept-alive connection serves every poll,

        so an idle BMC isn't handshaked every few seconds and a slot isn't
        taken and given back each time. A connection the BMC has since closed
        fails the request, so reconnect and try once more before giving up:
        a read, that is. A POST that failed may have been acted on, with its
        answer lost, and a power action done twice is worse than one reported
        failed, so it isn't sent again.
        """
        data = None
        headers = dict(self.headers)
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        while True:
            reused = self.conn is not None and method == "GET"  # a reused connection may be stale: retry a read once
            try:
                if self.conn is None and self.plain:
                    # A board with HTTPS alone answers port 80 with a redirect: ask each new
                    # connection first without the password, which must not go there in the clear
                    conn = http.client.HTTPConnection(self.host, timeout=REDFISH_TIMEOUT)
                    try:
                        conn.request("GET", "/redfish/v1")
                        r = conn.getresponse()
                        r.read()
                        if r.status != 200:
                            raise RuntimeError("it serves HTTPS: give its HTTPS address, not http://"
                                               if r.getheader("Location", "").startswith("https://")
                                               else f"no Redfish at /redfish/v1 (status {r.status})")
                    except BaseException:
                        conn.close()
                        raise
                    self.conn = conn
                elif self.conn is None:
                    self.conn = http.client.HTTPSConnection(
                        self.host, timeout=REDFISH_TIMEOUT, context=self.ssl)
                self.conn.request(method, path, body=data, headers=headers)
                r = self.conn.getresponse()
                return r.status, r.read()  # read in full so the connection can be reused
            except (http.client.HTTPException, OSError):
                self._close()
                if not reused:  # a fresh connection that failed: the BMC is down, don't double the wait
                    raise

    async def request(self, method, path, body=None):
        """A Redfish request. Returns (status, decoded JSON or None)."""
        async with self.lock:
            status, raw = await asyncio.to_thread(self._request, method, path, body)
        try:
            return status, json.loads(raw) if raw.strip() else None
        except ValueError:
            return status, raw.decode(errors="replace")

    async def get(self, path):
        status, data = await self.request("GET", path)
        if status != 200:
            raise RuntimeError(f"GET {path}: HTTP {status}")
        return data

    async def post(self, path, body):
        status, data = await self.request("POST", path, body)
        if status // 100 != 2:
            detail = ""
            if isinstance(data, dict) and "error" in data:
                detail = f": {data['error'].get('message', data['error'])}"
            raise RuntimeError(f"POST {path}: HTTP {status}{detail}")
        return data

    async def patch(self, path, body):
        """A PATCH, returning (status, decoded answer): the caller reads the status, a 409 say."""
        return await self.request("PATCH", path, body)

    def websocket(self, path):
        """The websocket connection to path, as an async context manager."""
        return websockets.connect(
            f"{'ws' if self.plain else 'wss'}://{self.host}{path}",
            ssl=None if self.plain else self.ssl,
            ping_interval=None,
            close_timeout=2,  # the BMC may not answer the close handshake
        )

    async def auth(self, ws):
        await ws.send(f"Auth:admin_{self.password}")
        nodelay(ws.transport.get_extra_info("socket"))

    def connect(self, path, raw):
        """The connection to an endpoint, as an async context manager: its websocket at path, or raw TCP
        to port raw when the BMC serves it on no websocket."""
        return self.websocket(path) if path else Raw(self.hostname, raw)


class Raw:
    """A raw TCP connection to the BMC, in the shape of a websocket: what a link and the YMODEM sender
    use of one, for an endpoint the BMC serves on its raw TCP port alone.

    It takes no password and no TLS, and answers no pings, so a raw link measures no latency and
    paces input by TCP alone, the BMC reading only as fast as the UART takes it. The BMC closes a
    second client's connection as it refuses a second websocket client; that end is reported as a
    close with code 1000, so the link gives the same account of it as of a websocket's.
    """

    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.reader = self.writer = self.transport = None
        self.close_code = None  # 1000 once the BMC has closed it, as a websocket reports a CLOSE frame
        self.close_reason = ""

    async def __aenter__(self):
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        self.transport = self.writer.transport
        nodelay(self.transport.get_extra_info("socket"))
        return self

    async def __aexit__(self, *exc):
        # With what the BMC has not read, for a while: one that has stopped reading
        # must not hold the link's run loop, and the next client, on a closing connection
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), CLOSE_WAIT)
        except asyncio.TimeoutError:
            self.transport.abort()
        except OSError:
            pass

    async def send(self, data):
        try:
            self.writer.write(data.encode("utf-8") if isinstance(data, str) else data)
            await self.writer.drain()
        except OSError as e:
            raise ConnectionError(str(e)) from e

    async def recv(self):
        data = await self.reader.read(CHUNK)
        if not data:
            self.close_code = 1000
            raise ConnectionError("the BMC closed the connection")
        return data

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except ConnectionError:
            raise StopAsyncIteration


# The links to the BMC, an endpoint's websocket each, as ws-pipe.py uses one

RECONNECT = 2  # seconds between tries to get a lost link back
CONNECT_TRIES = 4  # tries at a link that has not been up, CONNECT_RETRY seconds apart, before giving up on it
CONNECT_RETRY = 5  # a lost link is tried for as long as it is wanted
KEEPALIVE = 20  # seconds between a link's pings, which measure its latency and catch a reboot or a dead link
LINGER = 0.2  # seconds a session whose input has ended stays for the host's answer, after the last of it
CONNECT_WAIT = 20  # seconds a local client that has sent its last waits for a link that is down, before its input is dropped
ESCAPE_WAIT = 1  # seconds for what was typed before Enter ~ . to go to the BMC before the terminal is given back
CLOSE_WAIT = 2  # seconds for a local client's socket to close with what it has not read, before it is aborted


async def pong(ws, timeout):
    """Send a ping and wait for its pong. False if it doesn't come in time."""
    try:
        waiter = await ws.ping()
        await asyncio.wait_for(asyncio.shield(waiter), timeout)
        return True
    except asyncio.TimeoutError:
        return False


async def ping_rtt(ws, timeout):
    """Send a ping and time its pong. The round trip in seconds, or None if it doesn't come."""
    start = time.monotonic()
    try:
        waiter = await ws.ping()
        await asyncio.wait_for(asyncio.shield(waiter), timeout)
        return time.monotonic() - start
    except asyncio.TimeoutError:
        return None


class Lost(Exception):
    """The link's BMC has stopped answering."""


class Link:
    """An endpoint's websocket, held while anything wants it.

    A consumer wants it: the local client or the terminal, whose input it
    sends and whose output it passes on. A log file wants it, as does the
    YMODEM sender while armed, since a receiver on the host is served with
    nobody attached. A link that is lost, as a BMC reboot loses it, is got
    back while wanted, and what the BMC says meanwhile is missed; a link
    that the BMC closes, as it does on its own error or when it refuses a
    console already in use, is let go, until wanted anew; so is one that
    cannot be made in CONNECT_TRIES tries, as when the BMC serves no more
    connections. A link is paused for a BMC reboot, let go before the
    reboot is asked for and got back, as a lost one, after.

    report(event, text) tells the UI: "state" with the link's state, None
    for no link, "ymodem" with the sender's progress, None once over.
    """

    def __init__(self, bmc, path, raw, pace, pings, report, armed=None, text=True):
        self.bmc = bmc
        self.text = text  # the consumer is a terminal, which can take a line from wallabmctl; OpenOCD can't
        self.ws_path = path  # the websocket's path, or None for an endpoint on its raw TCP port alone
        self.raw = raw  # that port
        self.path = path or f"raw TCP port {raw}"  # what the log calls the link
        self.pace = pace  # pace input with a pong, which a console sends once the input before has gone out of the UART
        self.pings = pings  # whether the BMC answers pings here at all, for the latency and to catch a reboot
        self.report = report
        self.sender = Ymodem(armed) if armed else None
        self.write = None  # the consumer's write(bytes), while it has the link
        self.log = None  # the log file, open for appending
        self.ws = None  # the websocket, while connected
        self.probe = None  # the task finding out whether this connection answers pings
        self.paced = None  # what it found
        self.task = None  # run(), while the link is wanted
        self.state = None
        self.connected = asyncio.Event()
        self.go = asyncio.Event()  # clear while paused for a BMC reboot
        self.go.set()
        self.paused = False  # pause() has let the link go, and run() has yet to see it
        self.unwritable = asyncio.Event()  # the consumer's write has failed: it has gone
        self.let_go = asyncio.Event()  # nothing wants the link: close it
        self.dropped = asyncio.Event()  # the consumer is let go, the link having been lost under it
        self.dead = False  # the BMC has stopped answering pings
        self.tasks = set()  # the progress lines' tasks, held until done: asyncio keeps no reference
        self.last_output = 0  # when the BMC last sent something, on the loop's clock

    def wanted(self):
        return (self.write is not None or self.log is not None
                or (self.sender is not None and self.sender.armed() is not None))

    def want(self):
        """Have the link, if it isn't there and something wants it."""
        if self.task is None and self.wanted():
            dlog(f"{self.path}: want -> starting run")
            self.task = asyncio.create_task(self.run())

    def unwant(self):
        """Let the link go, if nothing wants it any more."""
        if not self.wanted():
            dlog(f"{self.path}: unwant -> let go")
            self.let_go.set()
            # send() waits for the next connection from here on: a consumer can
            # arrive while this one closes
            self.connected.clear()

    def set_state(self, state):
        self.state = state
        self.report("state", state)

    def pause(self):
        """Let the link go for a BMC reboot: it is got back, as a lost one, on unpause()."""
        self.paused = True
        self.go.clear()
        self.let_go.set()

    def unpause(self):
        self.go.set()

    async def run(self):
        """Hold the websocket while wanted, getting it back when lost."""
        lost = False
        tries = 0  # at a link that has not been up
        reason = None  # why the last try failed
        try:
            while self.wanted():
                dlog(f"{self.path}: run loop top, wanted={self.wanted()}, lost={lost}")
                if self.paused:
                    # Paused for a BMC reboot while between tries, with no connection to
                    # let go: wait for the reboot to be asked for, then try as for a lost link
                    self.paused = False
                    dlog(f"{self.path}: paused for a BMC reboot while down")
                    await self.go.wait()
                    lost = True
                    self.set_state("reconnecting")
                self.let_go.clear()
                self.dead = False
                ws = None
                ours = False  # the close was ours, the link let go
                if not lost:
                    self.set_state("connecting")
                try:
                    async with self.bmc.connect(self.ws_path, self.raw) as ws:
                        if self.ws_path:
                            await self.bmc.auth(ws)
                        dlog(f"{self.path}: connected")
                        self.ws = ws
                        self.paced = None
                        self.probe = asyncio.create_task(pong(ws, PROBE_TIMEOUT) if self.pings
                                                         else asyncio.sleep(0, result=False))
                        if not self.let_go.is_set():
                            # Let go while it was being made: it is closed again below, and
                            # what waits for the link is for the one after it
                            self.connected.set()
                        self.set_state("connected" if self.ws_path else "raw TCP")
                        tries = 0
                        if lost:
                            lost = False
                            await self.announce("BMC connection restored")
                        tasks = [asyncio.create_task(self.pump(ws)), asyncio.create_task(self.keepalive(ws)),
                                 asyncio.create_task(self.let_go.wait())]
                        try:
                            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                            ours = self.let_go.is_set()
                            for t, nm in zip(tasks, ("pump", "keepalive", "let_go")):
                                if t.done() and not t.cancelled() and t.exception() is not None:
                                    dlog(f"{self.path}: {nm} task raised {t.exception()!r}")
                            dlog(f"{self.path}: woke, done="
                                 + ",".join(nm for t, nm in zip(tasks, ("pump", "keepalive", "let_go")) if t.done()))
                        finally:
                            for task in tasks + [self.probe]:
                                task.cancel()
                            await asyncio.gather(*tasks, self.probe, return_exceptions=True)
                except websockets.exceptions.InvalidStatus as e:
                    dlog(f"{self.path}: InvalidStatus {e.response.status_code}")
                    self.set_state(f"not on BMC (HTTP {e.response.status_code})")
                    return
                except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as e:
                    dlog(f"{self.path}: connection error {type(e).__name__}: {e}")
                    reason = str(e) or type(e).__name__
                finally:
                    self.ws = None
                    self.connected.clear()
                    self.report("latency", None)
                    dlog(f"{self.path}: disconnected, dead={self.dead}, "
                         + (f"close={ws.close_code} {ws.close_reason!r}" if ws is not None else "no ws"))
                if not self.wanted():
                    dlog(f"{self.path}: not wanted, returning (state was {self.state!r})")
                    return
                if ours:
                    if self.paused:
                        # Let go for a BMC reboot, which may have been asked for by now, the
                        # websocket closing meanwhile: the link is got back as a lost one,
                        # for as long as the reboot takes
                        self.paused = False
                        dlog(f"{self.path}: paused for a BMC reboot")
                        self.set_state("let go for the BMC reboot")
                        await self.go.wait()
                        lost = True
                        self.set_state("reconnecting")
                        await self.announce("BMC rebooting, reconnecting", lost=True)
                        continue
                    # The link was let go, and wanted again while it closed: a consumer arrived as
                    # the last one left. The close, code 1000, is ours and not the BMC's: straight back
                    dlog(f"{self.path}: let go and wanted again, reconnecting")
                    continue
                if ws is not None and not self.dead and ws.close_code not in (None, 1006):
                    # A clean CLOSE frame from the BMC: it refuses a console that
                    # another client already holds, or closed this one on its own
                    # error. A reboot or a dropped link gives no frame, so 1006.
                    dlog(f"{self.path}: closed by the BMC, code {ws.close_code}")
                    self.set_state(f"closed by the BMC (code {ws.close_code})")
                    await self.announce("BMC closed the console: it is likely in use by another client")
                    return
                if ws is None and not lost:
                    # Not up yet: the BMC may be down, or serve no more connections.
                    # CONNECT_TRIES tries, then give up and say why, rather than try for ever
                    tries += 1
                    if tries >= CONNECT_TRIES:
                        dlog(f"{self.path}: giving up after {tries} tries: {reason}")
                        self.set_state(f"cannot connect: {reason}")
                        await self.announce(f"cannot connect to the BMC: {reason}")
                        return
                    self.set_state("BMC unreachable, trying again")
                elif not lost:
                    lost = True
                    dlog(f"{self.path}: lost, reconnecting")
                    self.set_state("reconnecting")
                    await self.announce("BMC connection lost, reconnecting", lost=True)
                await asyncio.sleep(RECONNECT if lost else CONNECT_RETRY)
        finally:
            self.task = None
            if self.state in ("connecting", "connected", "raw TCP", "reconnecting", "BMC unreachable, trying again"):
                self.set_state(None)

    async def pump(self, ws):
        """Pass what the websocket receives to the consumer and the log, and serve a YMODEM receiver seen in it."""
        async for message in ws:
            data = message.encode("utf-8") if isinstance(message, str) else message
            await self.out(data)
            if self.sender and (mode := self.sender.ask(data)):
                dlog(f"{self.path}: YMODEM receiver detected, sending {os.path.basename(self.sender.armed())}")
                await self.announce(f"YMODEM receive detected, sending {os.path.basename(self.sender.armed())}")
                # Paced as the probe found, not as the endpoint would like: a console
                # that answers no pings gets no waits for them. The probe is shared, see send()
                paced = self.pace and (self.paced if self.paced is not None else await asyncio.shield(self.probe))
                outcome = await self.sender.send(ws, mode, self.progress, bool(paced))
                dlog(f"{self.path}: YMODEM {outcome}")
                self.report("ymodem", None)
                self.report("notify", f"YMODEM {outcome}")
                await self.announce(f"YMODEM {outcome}")
                if self.sender.pending:  # what the host said right after the transfer
                    await self.out(bytes(self.sender.pending))
                    self.sender.pending.clear()

    async def keepalive(self, ws):
        """Ping a ping-answering link every POLL seconds, timing the pong for the latency and watching for a reboot or dead link.

        A console carrying a transfer is pinged like any other link; the BMC
        answers once its send queue drains, so the latency reflects the flood
        but the frames stay in step. A rebooted BMC resets the connection in
        answer to the ping; one that answered pongs and then stops within the
        wait is dead. An endpoint that answers no pings, the BMC shell, is not
        pinged at all and shows no latency.
        """
        while True:
            await asyncio.sleep(POLL)
            if not self.pings:
                continue  # the BMC shell answers no pings; don't send any
            paced = await asyncio.shield(self.probe)  # shared, see send()
            rtt = await ping_rtt(ws, KEEPALIVE)
            dlog(f"{self.path}: ping rtt={'miss' if rtt is None else f'{rtt*1000:.0f}ms'}, paced={paced}")
            self.report("latency", rtt)
            if rtt is None and paced:
                dlog(f"{self.path}: declared DEAD (no pong, paced)")
                self.dead = True
                raise Lost()

    async def out(self, data):
        """Output from the BMC, to the log and the consumer."""
        self.last_output = asyncio.get_running_loop().time()
        if self.log is not None:
            try:
                self.log.write(data)
                self.log.flush()
            except OSError as e:
                # The disk is full, say: the log is dropped and said so, rather
                # than ending the pump, which would read as the BMC's closing
                log, self.log = self.log, None
                try:
                    log.close()
                except OSError:
                    pass
                self.report("log", str(e))
                await self.announce(f"log stopped: {e}")
        if self.write is not None:
            try:
                await self.write(data)
            except (ConnectionError, OSError):
                # The consumer has gone: its session ends, rather than linger for
                # the host's output while that keeps coming, with nowhere to go
                self.unwritable.set()

    async def announce(self, text, lost=False):
        """A line from wallabmctl itself, to the log and the consumer, in a form they can tell from the BMC's.

        A binary consumer, OpenOCD on a JTAG link, can take no such line in
        its stream of samples, so it gets nothing; and when the link is lost
        the chain's state has gone with it, so rather than resume, the
        consumer is let go, to connect again and start afresh.
        """
        if self.text:
            await self.out(f"\r\n[<----- {text} ----->]\r\n".encode("utf-8"))
        elif lost:
            self.dropped.set()

    def progress(self, text):
        """The YMODEM sender's progress, to the consumer over its previous line, and the UI."""
        self.report("ymodem", text)
        if self.write is not None:
            task = asyncio.create_task(self.out(f"\r[<----- YMODEM {text} ----->]".encode("utf-8")))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def send(self, data):
        """Input to the BMC, once the link is there, a console's paced by a ping once the input before has gone out.

        A YMODEM transfer has the websocket to itself: input that was waiting,
        for the link to come back say, goes after it.
        """
        while True:
            await self.connected.wait()
            if self.sender is not None and self.sender.active:
                await self.sender.done.wait()
                continue
            ws = self.ws
            sent = False
            try:
                if self.pace and self.paced is None:
                    try:
                        # Shielded: the probe is shared with the keepalive and every
                        # other sender, and this sender being cancelled, as the end of
                        # a session cancels its input, must not take the probe with it
                        self.paced = await asyncio.shield(self.probe)
                    except asyncio.CancelledError:
                        me = asyncio.current_task()
                        if not self.probe.cancelled() or (hasattr(me, "cancelling") and me.cancelling()):
                            raise  # it is the sender that is cancelled
                        # The connection ended under the probe: run() cancels it on the
                        # way out. Wait for the link to come back, as for a close
                        if self.ws is ws:
                            self.connected.clear()
                        continue
                    if not self.paced:
                        dlog(f"{self.path}: no pong within {PROBE_TIMEOUT} s, input not paced")
                        await self.announce(f"no pong from the console within {PROBE_TIMEOUT} s: input is not paced")
                await ws.send(data)
                sent = True
                if self.pace and self.paced and not await pong(ws, PONG_TIMEOUT):
                    self.paced = False  # the console has stopped answering pings
                    dlog(f"{self.path}: no pong within {PONG_TIMEOUT} s, input no longer paced")
                    await self.announce("the console has stopped answering pings: input is no longer paced")
                return
            except (websockets.exceptions.ConnectionClosed, ConnectionError):
                if self.ws is ws:
                    self.connected.clear()  # the link is being got back: the input goes when it is
                if sent:
                    # It went before the link dropped, whether or not the host got it:
                    # sent again it could run twice there, which is the worse of the two
                    return

    async def session(self, reader, write, escape=False, client=None):
        """A consumer on the link, until its EOF, Enter ~ . with escape, or the link is let go. Returns which.

        "eof", "escape" or "closed"; "failed" for a local client whose socket failed.
        """
        self.write = write
        dlog(f"{self.path}: session start")
        self.dropped.clear()
        self.unwritable.clear()
        self.want()
        task = self.task  # run()'s finally nulls self.task when it ends, so hold our own
        reading = asyncio.create_task(self.pump_in(reader, escape))
        dropped = asyncio.create_task(self.dropped.wait())
        unwritable = asyncio.create_task(self.unwritable.wait())
        # client, the reader when it is a ClientReader, is watched for the consumer
        # having sent its last, or its socket failing: its input can be waiting in
        # send() for a link that is down, where the reader's EOF goes unseen, and
        # the endpoint would be held for it until the BMC returned
        left = asyncio.create_task(client.gone.wait()) if client is not None else None
        tasks = {reading, task, dropped, unwritable} | ({left} if left else set())
        try:
            while True:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if left and left.done() and not (reading.done() or task.done() or dropped.done()
                                                 or unwritable.done()):
                    if client.failed:
                        # Its socket has failed under it, while its input waits in send():
                        # the endpoint is not held for input that has nowhere to be answered
                        dlog(f"{self.path}: consumer socket failed, its input dropped")
                        how = "failed"
                        break
                    if not self.connected.is_set():
                        # Its input waits for a link that is down, which may be the link
                        # being made for it: a pipeline into the local port sends its
                        # command and half-closes at once, before the websocket is up.
                        # Give the link a while, as long as the consumer's socket holds
                        dlog(f"{self.path}: consumer EOF with the link down, waiting {CONNECT_WAIT} s for it")
                        up = asyncio.create_task(self.connected.wait())
                        await asyncio.wait({up, task, dropped}, timeout=CONNECT_WAIT,
                                           return_when=asyncio.FIRST_COMPLETED)
                        up.cancel()
                        await asyncio.gather(up, return_exceptions=True)
                    if self.connected.is_set():
                        # The consumer's last input is on its way, and the reading
                        # ends with it: a pipeline into the local port has sent its
                        # command and waits for the answer
                        tasks.discard(left)
                        continue
                    # The consumer has gone, or the link stayed down: the endpoint is
                    # not held for it until the BMC is back. What it sent is dropped
                    dlog(f"{self.path}: consumer EOF with the link down, its input dropped")
                    how = "closed"
                    break
                how = reading.result() if reading.done() else "failed" if unwritable.done() else "closed"
                break
            if how == "eof" and not task.done() and not dropped.done():
                # The consumer has sent its last, as a pipeline into the local port
                # does: the host's answer to it is still to come, so stay until
                # nothing has come for LINGER, counted from now
                loop = asyncio.get_running_loop()
                self.last_output = loop.time()
                while True:
                    quiet = LINGER - (loop.time() - self.last_output)
                    if quiet <= 0:
                        break
                    done, _ = await asyncio.wait({task, dropped, unwritable}, timeout=quiet,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if done:
                        how = "failed" if unwritable.done() else "closed"
                        break
            dlog(f"{self.path}: session end -> {how} (reading done={reading.done()}, run done={task.done()}, "
                 f"dropped={dropped.done()})")
            return how
        finally:
            reading.cancel()
            dropped.cancel()
            unwritable.cancel()
            if left:
                left.cancel()
            await asyncio.gather(reading, dropped, unwritable, *([left] if left else []), return_exceptions=True)
            self.write = None
            self.unwant()

    async def pump_in(self, reader, escape):
        """Send what is read from reader, at most CHUNK bytes a frame.

        With escape, Enter ~ . ends the session like ssh. The ~ is held back
        until the next byte shows whether it was an escape. While the YMODEM
        sender has the websocket, input only aborts, with Ctrl-C.

        Typed input that waits for a lost link does so in a task of its own,
        so that the keyboard is still read for the escape meanwhile, and the
        terminal is not held until the BMC is back. A local client's input
        waits in line, the reader's buffer bounding what it can pile up, and
        it leaves by closing its socket.
        """
        esc = 1  # 1: after Enter, as at the start, 2: after Enter ~ (the ~ is held), 0: elsewhere
        queued = bytearray()  # with escape: input the link has yet to take
        more = asyncio.Event()
        idle = asyncio.Event()
        idle.set()

        async def deliver():
            while True:
                await more.wait()
                more.clear()
                while queued:
                    data = bytes(queued[:CHUNK])
                    del queued[:CHUNK]
                    await self.send(data)
                idle.set()

        delivering = asyncio.create_task(deliver()) if escape else None

        async def send(data):
            if delivering is None:
                await self.send(data)
                return
            if delivering.done():
                delivering.result()  # it failed: with what
            queued.extend(data)
            idle.clear()
            more.set()

        try:
            while True:
                data = await reader.read(CHUNK)
                if not data:
                    return "eof"
                if self.sender and self.sender.active:
                    if 3 in data:
                        self.sender.abort()
                    continue

                out = bytearray()
                if escape:
                    for b in data:
                        if esc == 2:
                            if b == ord("."):
                                if out:  # what was typed before the escape still goes
                                    await send(bytes(out))
                                if self.connected.is_set():  # unless the link is down: then it is dropped
                                    try:
                                        await asyncio.wait_for(idle.wait(), ESCAPE_WAIT)
                                    except asyncio.TimeoutError:
                                        pass
                                return "escape"
                            out.append(ord("~"))  # not an escape after all
                            esc = 0
                            if b == ord("~"):
                                continue  # Enter ~ ~ sends one ~
                        if b in (10, 13):
                            esc = 1
                        elif esc == 1 and b == ord("~"):
                            esc = 2
                            continue
                        else:
                            esc = 0
                        out.append(b)
                else:
                    out = data

                if out:  # an empty frame reads as a closed connection on the BMC
                    await send(bytes(out))
        finally:
            if delivering is not None:
                delivering.cancel()
                await asyncio.gather(delivering, return_exceptions=True)


async def stdout_write(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def raw_tty(fd):
    """Raw input, but keep output processing so a bare LF still starts a new line."""
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[1] |= termios.OPOST
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return old


async def attach(link):
    """The terminal on a link, until Enter ~ . or the link is let go. Returns how it ended."""
    fd = sys.stdin.fileno()
    old_tty = raw_tty(fd)
    # Not a pipe transport, which would make the descriptor non-blocking, and
    # with it the terminal's stdout, which shares the open file: a write there
    # that had to wait would fail with EAGAIN instead, and its output be lost
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()

    def readable():
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            reader.feed_data(data)
        else:
            loop.remove_reader(fd)
            reader.feed_eof()

    loop.add_reader(fd, readable)
    try:
        return await link.session(reader, stdout_write, escape=True)
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, old_tty)
        print("\r")


async def close_writer(writer):
    """Close a local client's socket, with what it has not read, or abort it: a client that
    has stopped reading would hold the endpoint for ever, as the explicit disconnect says."""
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), CLOSE_WAIT)
    except asyncio.TimeoutError:
        dlog("local client not reading, its socket aborted")
        writer.transport.abort()
    except (ConnectionError, OSError):
        pass


class ClientReader(asyncio.StreamReader):
    """A StreamReader that tells of its end to anyone: the session watches for a local client that
    has sent its last, or whose socket has failed, while the client's input waits for the link."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gone = asyncio.Event()
        self.failed = False  # gone by its socket failing, not by sending its last

    def feed_eof(self):
        super().feed_eof()
        self.gone.set()

    def set_exception(self, exc):
        super().set_exception(exc)
        self.failed = True
        self.gone.set()


# The UI

class Confirm(ModalScreen[bool]):
    """Yes or no to a question. y, n and Escape work too."""

    DEFAULT_CSS = """
    Confirm { align: center middle; }
    Confirm > Vertical { width: auto; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    Confirm Static { margin-bottom: 1; }
    Confirm Horizontal { width: auto; height: auto; }
    Confirm Button { margin-right: 2; }
    """
    BINDINGS = [Binding("y", "answer(True)", "Yes"), Binding("n", "answer(False)", "No"),
                Binding("escape", "answer(False)", "No", show=False)]

    def __init__(self, question):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            with Horizontal():
                yield Button("Yes", id="yes", variant="error")
                yield Button("No", id="no")

    def on_mount(self):
        self.query_one("#no").focus()

    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "yes")

    def action_answer(self, answer):
        self.dismiss(answer)


class PathInput(Input):
    """A path, which Tab completes like a shell. Down moves to the directory tree below."""

    BINDINGS = [Binding("tab", "complete", "Complete", show=False), Binding("down", "tree", "Tree", show=False)]

    def action_complete(self):
        matches = glob.glob(glob.escape(os.path.expanduser(self.value)) + "*")
        if matches:
            matches = [m + os.sep if os.path.isdir(m) else m for m in matches]
            self.value = os.path.commonprefix(matches)
            self.cursor_position = len(self.value)

    def action_tree(self):
        self.screen.query_one(DirectoryTree).focus()


class ImageTree(DirectoryTree):
    """Directories and the files with one of the suffixes, all files with none, without the hidden ones."""

    def __init__(self, path, suffixes):
        super().__init__(path)
        self.suffixes = suffixes

    def filter_paths(self, paths):
        return [p for p in paths if not p.name.startswith(".")
                and (p.is_dir() or not self.suffixes or p.suffix in self.suffixes)]


class PickFile(ModalScreen[str]):
    """A file: typed, with Tab completion, or picked from a tree of the typed directory. Escape gives None.

    The tree shows the files with one of the suffixes, or all of them.
    """

    DEFAULT_CSS = """
    PickFile { align: center middle; }
    PickFile > Vertical { width: 80%; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    PickFile Static { margin-bottom: 1; }
    PickFile ImageTree { height: 12; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question, value, suffixes=None):
        super().__init__()
        self.question = question
        self.value = value
        self.suffixes = suffixes

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            yield PathInput(value=self.value)
            yield ImageTree(self.directory(self.value), self.suffixes)

    def directory(self, value):
        """The tree's root, the directory of the path typed so far, if there is one, else the current directory."""
        directory = os.path.dirname(os.path.expanduser(value))
        return directory if os.path.isdir(directory) else os.getcwd()

    def on_mount(self):
        self.query_one(PathInput).focus()

    def on_input_changed(self, event):
        tree = self.query_one(ImageTree)
        directory = self.directory(event.value)
        if os.path.realpath(directory) != os.path.realpath(tree.path):
            tree.path = directory

    def on_input_submitted(self, event):
        self.dismiss(event.value)

    def on_directory_tree_file_selected(self, event):
        self.dismiss(str(event.path))

    def action_cancel(self):
        self.dismiss(None)


class Choose(ModalScreen[str]):
    """One of the options, (key, label) each: Enter gives the key, Escape None."""

    DEFAULT_CSS = """
    Choose { align: center middle; }
    Choose > Vertical { width: auto; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    Choose Static { margin-bottom: 1; }
    Choose DataTable { width: auto; height: auto; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question, options):
        super().__init__()
        self.question = question
        self.options = options

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            yield DataTable(cursor_type="row", show_header=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        table.add_column("Option")
        for key, label in self.options:
            table.add_row(label, key=key)
        table.focus()

    def on_data_table_row_selected(self, event):
        event.stop()
        self.dismiss(event.row_key.value)

    def action_cancel(self):
        self.dismiss(None)


class Menu(DataTable):
    """A list to select from, which Up and Down leave at either end for the next or previous one."""

    def __init__(self, **kw):
        super().__init__(cursor_type="row", **kw)

    def action_cursor_down(self):
        if self.cursor_row < self.row_count - 1:
            super().action_cursor_down()
        else:
            self.app.action_focus_next()
            if isinstance(self.app.focused, Menu):
                self.app.focused.move_cursor(row=0)

    def action_cursor_up(self):
        if self.cursor_row > 0:
            super().action_cursor_up()
        else:
            self.app.action_focus_previous()
            if isinstance(self.app.focused, Menu):
                self.app.focused.move_cursor(row=self.app.focused.row_count - 1)


class Wallabmctl(App):
    CSS = """
    #status { padding: 0 1; height: auto; }
    Menu { height: auto; border: round $primary; border-title-align: left; }
    Menu:blur > .datatable--cursor { background: $surface; color: $foreground; text-style: none; }
    .control { height: auto; border: round $primary; border-title-align: left; }
    .control Static { padding: 0 1; height: auto; }
    .control Menu { border: none; }
    #hint { padding: 0 1; color: $text-muted; }
    """
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("ctrl+q", "quit", "Quit", show=False)]
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, bmc):
        super().__init__()
        self.bmc = bmc
        self.endpoints = {}  # name: (path, port, kind, raw), kind "shell", "console" or "jtag", in menu order
        self.states = {}  # endpoint name: its State cell
        self.absent = {}  # endpoint name: why the BMC doesn't have it
        self.unbound = {}  # endpoint name: why its local port is not listening
        self.polling = False
        self.reachable = None  # not known until the first poll
        self.image = ""  # the firmware image path, kept for the next update
        self.links = {}  # endpoint name: its Link
        self.locks = {}  # endpoint name: its lock, one consumer at a time
        self.clients = {}  # endpoint name: the local client that has it
        self.writers = {}  # endpoint name: that client's writer, closed to disconnect it
        self.attached = None  # the endpoint the terminal is on
        self.suspended = False  # the terminal is handed to a console or a subprocess; don't render under it
        self.latency = {}  # endpoint name: its last round trip, or None
        self.logs = {}  # endpoint name: the path its link is logged to
        self.ymodem = {}  # console name: the file its YMODEM sender is armed with
        self.sent = ""  # the file last armed, offered for the next
        self.logged = ""  # the log file last named, offered for the next
        self.muxes = {}  # mux Id: its resource, as last read, for the board's muxes
        self.unrouted = set()  # the consoles whose UART the BMC has routed away from itself
        self.console_res = {}  # console name: its SerialInterface, where the baud rate is PATCHed
        self.bauds = {}  # console name: its UART's baud rate, as last read

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Connecting...", id="status")
        yield Menu(id="endpoints")
        yield Menu(id="muxes")
        with Vertical(id="host", classes="control"):
            yield Static("", id="host_state")
            yield Menu(id="host_actions", show_header=False)
        with Vertical(id="bmc", classes="control"):
            yield Static("", id="bmc_state")
            yield Menu(id="bmc_actions", show_header=False)
        yield Static("Up and Down select, Enter opens the endpoint's menu, routes the mux or does the action", id="hint")
        yield Footer()

    def on_mount(self):
        self.title = f"WallaBMC {self.bmc.host}"
        endpoints = self.query_one("#endpoints")
        endpoints.border_title = "Endpoints"
        endpoints.add_columns("Endpoint", "Local socket")
        endpoints.add_column("State", key="state")
        endpoints.add_column("Log", key="log")
        endpoints.add_column("YMODEM", key="ymodem")
        endpoints.add_column("Latency", key="latency")
        muxes = self.query_one("#muxes")
        muxes.border_title = "Board muxes"
        for label in ("Mux", "Route"):
            muxes.add_column(label, key=label.lower())
        muxes.display = False  # until the BMC lists some
        self.query_one("#host").border_title = "Host control"
        self.query_one("#bmc").border_title = "BMC control"
        for menu, actions in (("#host_actions", POWER), ("#bmc_actions", BMC_ACTIONS)):
            menu = self.query_one(menu)
            menu.add_column("Action", key="action")
            for key, name in actions.items():
                menu.add_row(name, key=key)
        # The endpoints, the BMC shell among them, are added once the BMC lists them
        endpoints.focus()
        self.run_worker(self.poll())
        self.set_interval(POLL, lambda: self.run_worker(self.poll()))

    def on_unmount(self):
        self.suspended = True  # the table is gone; links being got back must not touch it

    def add_endpoint(self, name, path, port, kind, raw=None):
        """Serve the websocket at path, or the BMC's raw TCP port raw when it has no websocket, on the local port, listed last."""
        self.endpoints[name] = (path, port, kind, raw)
        self.locks[name] = asyncio.Lock()
        self.states[name] = ""
        self.query_one("#endpoints").add_row(name, f"{LOCAL}:{port}", "", "", "", "", key=name)
        # A host console's input is paced by pings and may be asked for a file by a YMODEM receiver; the
        # console and JTAG websockets answer pings for the latency, the BMC shell doesn't, and a raw TCP
        # port answers none and paces by TCP
        self.links[name] = Link(self.bmc, path, raw, kind == "console" and path is not None,
                                kind != "shell" and path is not None,
                                lambda event, text: self.report(name, event, text),
                                (lambda: self.ymodem.get(name)) if kind == "console" else None,
                                text=kind != "jtag")
        self.run_worker(self.serve(name, port), name=name)

    def report(self, name, event, text):
        """What an endpoint's link reports: its state, its YMODEM sender's progress, or a line to show."""
        if event == "state":
            self.set_state(name)
        elif event == "ymodem":
            self.set_ymodem(name, text)
        elif event == "latency":
            self.set_latency(name, text)
        elif event == "notify" and not self.suspended:
            self.notify(f"{name}: {text}")  # an attached terminal has the line from the link itself
        elif event == "log":  # the link has dropped a failing log
            self.logs.pop(name, None)
            self.set_log(name)
            if not self.suspended:
                self.notify(f"{name}: log stopped: {text}", severity="error")
            self.links[name].unwant()

    def set_state(self, name, state=None):
        """The State cell: who has the endpoint and how its link is, or state given."""
        if state is None:
            link = self.links[name].state
            if name == self.attached:
                state = "attached"
            elif name in self.clients:
                state = f"client {self.clients[name]}"
            else:
                state = link or self.unbound.get(name) or self.absent.get(name, "listening")
                link = None
            if link and link != "connected":
                state += f", {link}"
            if name in self.unrouted:
                state += ", UART routed away from the BMC"
            if name in self.bauds:
                state += f", {self.bauds[name]} baud"
        self.states[name] = state
        self.cell(name, "state", state)

    def cell(self, name, column, text):
        """Set a cell of the endpoints table.

        Not while the terminal is suspended under a console, and not once the
        table is gone: at quit Textual takes the widgets down before the App's
        on_unmount runs, and a link's run() can end in that gap and report a
        last state, so the suspended flag alone cannot cover it.
        """
        if self.suspended:
            return
        try:
            table = self.query_one("#endpoints")
        except NoMatches:
            return
        table.update_cell(name, column, text, update_width=True)

    def set_ymodem(self, name, text=None):
        """The YMODEM cell: text, or the armed file."""
        if text is None:
            text = f"armed: {os.path.basename(self.ymodem[name])}" if name in self.ymodem else ""
        self.cell(name, "ymodem", text)

    def set_log(self, name):
        text = os.path.basename(self.logs[name]) if name in self.logs else ""
        self.cell(name, "log", text)

    def refresh_cells(self):
        """Re-apply every cell, for after the terminal comes back from being suspended."""
        for name in self.endpoints:
            self.set_state(name)
            self.set_latency(name, self.latency.get(name))
            self.set_ymodem(name)
            self.set_log(name)

    def set_latency(self, name, rtt):
        """The Latency cell: the round trip, or blank when there's no link or no pong."""
        self.latency[name] = rtt
        self.cell(name, "latency", "" if rtt is None else f"{rtt * 1000:.0f} ms")

    # Status

    async def poll(self):
        if self.polling or self.suspended:
            return  # the terminal is lent to a console or fw-upload.py: nothing may be drawn on it
        self.polling = True
        try:
            system = await self.bmc.get(SYSTEM)
            manager = await self.bmc.get(MANAGER)
            catalog = await self.catalog(manager)
            muxes = await self.read_muxes(manager)
        except Exception as e:
            status = self.query_one("#status")
            status.update(Text.assemble(("BMC unreachable: ", "bold red"), str(e)))
            status.display = True
            self.sub_title = "unreachable"
            if self.reachable:
                self.notify("BMC unreachable", severity="warning")
            self.reachable = False
        else:
            try:
                self.show(system, manager, catalog)
                self.show_muxes(muxes)
            except Exception as e:
                # A worker's exception ends the app: an answer not in the shape
                # expected, or a slip in here, is a line to show instead
                dlog(f"poll: {e!r}")
                self.notify(f"BMC status: {e}", severity="error")
        finally:
            self.polling = False

    def show(self, system, manager, catalog):
        """The BMC's answers on the screen."""
        if self.reachable is False:
            self.notify("BMC reachable again")
        self.reachable = True
        if catalog is not None:
            self.reconcile(catalog)
        self.query_one("#status").display = False
        power = system.get("PowerState") or "unknown"
        colour = {"On": "green", "Off": "red"}.get(power, "yellow")
        text = Text.assemble(("Host power: ", "bold"), (power, colour))
        host = " ".join(str(system[k]) for k in ("Manufacturer", "Model") if system.get(k))
        if host:
            text.append(f"    {host}")
        if system.get("SerialNumber"):
            text.append(f"    serial {system['SerialNumber']}")
        self.query_one("#host_state").update(text)
        self.query_one("#bmc_state").update(
            Text.assemble(("BMC firmware: ", "bold"), str(manager.get("FirmwareVersion") or "unknown")))
        self.sub_title = f"host {power}"

    async def catalog(self, manager):
        """The BMC's endpoints from Redfish, over the keep-alive connection: for the shell, each host
        console and each JTAG chain, (name, path, kind, local port, enabled, raw): path is the websocket's,
        or None when the BMC serves the endpoint on its raw TCP port raw alone. None if a read fails, so
        the caller keeps what it has and tries again next poll. The local port of each is fixed by its
        place, so a console turned off and on keeps the same one.
        """
        endpoints = []
        shell = manager.get("Oem", {}).get("WallaBMC", {}).get("CommandShellWebSocketUri")
        if isinstance(shell, str):
            enabled = manager.get("CommandShell", {}).get("ServiceEnabled", True)
            endpoints.append(("BMC shell", shell, "shell", BMC_SHELL_PORT, bool(enabled), None))
        status, collection = await self.bmc.request("GET", CONSOLES)
        if status == 404:
            endpoints.append(("Host console", HOST_CONSOLE, "console", CONSOLE_PORT, True, None))  # the one it has
        elif status != 200 or not isinstance(collection, dict):
            return None
        else:
            i = 0
            for member in collection.get("Members", []):
                status, console = await self.bmc.request("GET", member["@odata.id"])
                if status != 200 or not isinstance(console, dict):
                    return None
                oem = console.get("Oem", {}).get("WallaBMC", {})
                path, raw = oem.get("WebSocketUri"), oem.get("RawTcpPort")
                if isinstance(path, str) or (isinstance(raw, int) and raw > 0):
                    name = f"{console.get('Name') or console.get('Id')} console"
                    endpoints.append((name, path if isinstance(path, str) else None, "console", CONSOLE_PORT + i,
                                      bool(console.get("InterfaceEnabled")), raw if isinstance(raw, int) and raw > 0 else None))
                    self.console_res[name] = member["@odata.id"]
                    if isinstance(console.get("BitRate"), str) and console["BitRate"].isdigit():
                        self.bauds[name] = int(console["BitRate"])
                    # A console behind a board mux says whether the mux is on its route to the BMC
                    if oem.get("Connected") is False:
                        self.unrouted.add(name)
                    else:
                        self.unrouted.discard(name)
                i += 1  # the slot goes with the BMC's list, as the BMC's own port numbers do
        status, protocol = await self.bmc.request("GET", NETWORK_PROTOCOL)
        if status != 200 or not isinstance(protocol, dict):
            return None
        i = 0
        for chain in protocol.get("Oem", {}).get("WallaBMC", {}).get("JTAG", []):
            path, raw = chain.get("WebSocketUri"), chain.get("Port")
            if isinstance(path, str) or (isinstance(raw, int) and raw > 0):
                endpoints.append((f"JTAG {chain.get('Name')}", path if isinstance(path, str) else None, "jtag", JTAG_PORT + i,
                                  bool(chain.get("ProtocolEnabled")), raw if isinstance(raw, int) and raw > 0 else None))
            i += 1  # likewise: a chain that is not served keeps its number for the one after it
        return endpoints

    async def read_muxes(self, manager):
        """The board's muxes from Redfish, each member of the manager's Oem.WallaBMC.Muxes collection,
        by Id: {} for a BMC with none, None when a read fails, for the caller to keep what it has."""
        link = manager.get("Oem", {}).get("WallaBMC", {}).get("Muxes", {}).get("@odata.id")
        if not isinstance(link, str):
            return {}
        status, collection = await self.bmc.request("GET", link)
        if status != 200 or not isinstance(collection, dict):
            return None
        muxes = {}
        for member in collection.get("Members", []):
            status, mux = await self.bmc.request("GET", member["@odata.id"])
            if status != 200 or not isinstance(mux, dict) or not isinstance(mux.get("Id"), str):
                return None
            mux["@odata.id"] = member["@odata.id"]
            muxes[mux["Id"]] = mux
        return muxes

    def show_muxes(self, muxes):
        """The muxes table: a row per mux, its chosen route, and where its lines are when that differs,
        a failed change leaving them on no route, or a subsystem holds it. Hidden on a BMC with no muxes."""
        if muxes is None or self.suspended:
            return
        table = self.query_one("#muxes")
        table.display = bool(muxes)
        for name in self.muxes.keys() - muxes.keys():  # gone, after a firmware update say
            table.remove_row(f"mux {name}")
        for name, mux in muxes.items():
            route, active, owner = mux.get("Route"), mux.get("ActiveRoute"), mux.get("Owner")
            where = active or "no route"  # left out after a failed change
            text = route or "-"
            if mux.get("HeldOnly") and not owner:
                text += " (not routed by hand)"
            if owner:
                text += f", on {where} for {owner}"
            elif active != route:
                text += f", lines on {where}"
            if name not in self.muxes:
                table.add_row(name, text, key=f"mux {name}")
            else:
                table.update_cell(f"mux {name}", "route", text, update_width=True)
        self.muxes = muxes

    async def do_mux(self, name):
        """The mux's menu: its routes, the chosen one and the board's default marked; Enter PATCHes the
        choice, which the BMC keeps across reboots. A mux a subsystem holds, for a JTAG session say, is not
        moved: the BMC says so. Nor is one routed by its holders only, which has no menu."""
        mux = self.muxes[name]
        if mux.get("HeldOnly"):
            self.notify(f"{name} is routed only by the BMC subsystem that holds it", severity="warning")
            return
        options = []
        for route in mux.get("Routes", []):
            marks = [m for m, on in (("chosen", route == mux.get("Route")), ("board default", route == mux.get("DefaultRoute"))) if on]
            options.append((route, route + (f" ({', '.join(marks)})" if marks else "")))
        what = f"Route {name} to"
        if mux.get("Owner"):
            what += f" (held on {mux.get('ActiveRoute')} by {mux['Owner']} for now)"
        choice = await self.push_screen(Choose(what, options), wait_for_dismiss=True)
        if choice is None:
            return
        try:
            status, answer = await self.bmc.patch(mux["@odata.id"], {"Route": choice})
        except Exception as e:
            self.notify(f"{name}: {e}", severity="error")
            return
        # The BMC's message says why, naming the holder for a 409: the last poll may predate the hold
        detail = answer["error"].get("message", "") if isinstance(answer, dict) and "error" in answer else ""
        if status == 409:
            self.notify(f"{detail or f'{name} is held by a subsystem'}: try again once it is let go",
                        severity="warning")
        elif status // 100 != 2:
            self.notify(f"{name}: {detail or f'HTTP {status}'}", severity="error")
        else:
            self.notify(f"{name}: {choice}")
        self.set_timer(1, lambda: self.run_worker(self.poll()))  # past the poll that may be in flight

    def reconcile(self, catalog):
        """Add any endpoint the BMC has newly listed, and set each present or absent from whether the BMC
        has it enabled, instead of probing the websocket. The set is fixed for now, but a console's access
        could be turned on or off, and this follows it. A held link shows its own state, not the absence.
        """
        enabled = set()
        for name, path, kind, port, on, raw in catalog:
            if name not in self.endpoints:
                self.add_endpoint(name, path, port, kind, raw)
            if on:
                enabled.add(name)
        for name in self.endpoints:
            if name in enabled:
                self.absent.pop(name, None)
            else:
                self.absent[name] = "disabled on the BMC"
            self.set_state(name)

    # The menus

    def on_data_table_row_selected(self, event):
        key = event.row_key.value
        if key in POWER:
            self.run_worker(self.do_power(key))
        elif key == "bmc_reboot":
            self.run_worker(self.do_bmc_reboot())
        elif key == "fw_update":
            self.run_worker(self.do_fw_update())
        elif key in self.endpoints:
            self.run_worker(self.do_endpoint(key))
        elif key.startswith("mux ") and key[4:] in self.muxes:
            self.run_worker(self.do_mux(key[4:]))

    async def confirm(self, question):
        return await self.push_screen(Confirm(question), wait_for_dismiss=True)

    async def do_power(self, reset_type):
        if not await self.confirm(f"{POWER[reset_type]}?"):
            return
        try:
            await self.bmc.post(SYSTEM + "/Actions/ComputerSystem.Reset", {"ResetType": reset_type})
        except Exception as e:
            if "HTTP 503" in str(e):
                self.notify("Another power operation is in progress, try again shortly", severity="warning")
            else:
                self.notify(str(e), severity="error")
            return
        self.notify(f"{POWER[reset_type]}: sent")
        self.set_timer(1, lambda: self.run_worker(self.poll()))

    async def do_bmc_reboot(self):
        if not await self.confirm("Reboot the BMC?"):
            return
        # The links are let go first, so that the BMC has no websockets to tear down,
        # and got back, as lost ones, once the reboot has been asked for
        links = [link for link in self.links.values() if link.task is not None]
        for link in links:
            link.pause()
        try:
            # The BMC reboots without answering, or answers 500 first
            try:
                await self.bmc.post(MANAGER + "/Actions/Manager.Reset", {"ResetType": "ForceRestart"})
            except RuntimeError as e:
                if "HTTP 500" not in str(e):
                    self.notify(str(e), severity="error")
                    return
            except (http.client.HTTPException, ConnectionError, OSError):
                pass
        finally:
            for link in links:
                link.unpause()
        self.notify("BMC rebooting")

    async def do_fw_update(self):
        if not sys.stdin.isatty():
            self.notify("The firmware update needs a terminal", severity="warning")
            return
        if self.bmc.plain and not self.reachable:  # fw-upload.py sends the password without asking first
            self.notify("No firmware update over http:// while the BMC does not answer", severity="warning")
            return
        # The last image is offered, so Enter uploads the next build of it
        path = await self.push_screen(
            PickFile("Firmware image to upload, the build's zephyr.signed.bin: type it, Tab completes, "
                     "or Down to the tree. Enter uploads, Escape cancels.", self.image, (".bin",)),
            wait_for_dismiss=True)
        if path is None:
            return
        path = os.path.expanduser(path.strip())
        if not os.path.isfile(path):
            self.notify(f"{path or 'no image'}: no such file", severity="error")
            return
        self.image = path
        # The password goes in the environment, not on a command line a process listing shows
        command = [sys.executable, FW_UPLOAD, self.bmc.url, path]
        if self.bmc.insecure or self.bmc.plain:  # http needs it as an unverified certificate does
            command.append("-k")
        env = dict(os.environ, WALLABMC_PASSWORD=self.bmc.password)
        self.suspended = True
        try:
            # The BMC serves so many connections at once, and the links held here and the
            # Redfish connection can be all of them: the latter is closed for the upload,
            # which needs a connection of its own, and the lock keeps it closed until then.
            # No repaint while the terminal is lent out: nothing reads textual's queue of
            # driver writes then, and the write that finds it full blocks the event loop for good
            async with self.bmc.lock:
                self.bmc._close()
                with self.suspend(), self.batch_update():
                    print(f"Firmware update of {self.bmc.host}", flush=True)
                    process = await asyncio.create_subprocess_exec(*command, env=env)
                    status = await process.wait()
        finally:
            self.suspended = False
            self.refresh_cells()
        if status:
            self.notify(f"Firmware update failed, fw-upload.py exited with status {status}", severity="error")
        else:
            self.notify("Firmware uploaded, the BMC reboot installs it")

    async def do_endpoint(self, name):
        """The endpoint's menu: attach the terminal, log, arm or disarm the YMODEM sender, disconnect the client."""
        path, port, kind, raw = self.endpoints[name]
        link = self.links[name]
        options = []
        if kind != "jtag":
            options.append(("attach", "Attach the terminal, Enter ~ . brings it back"))
            if name in self.logs:
                options.append(("unlog", f"Stop logging to {os.path.basename(self.logs[name])}"))
            else:
                options.append(("log", "Log to a file"))
        if kind == "console":
            if name in self.ymodem:
                options.append(("arm", "Arm the YMODEM sender with another file"))
                options.append(("disarm", f"Disarm the YMODEM sender, {os.path.basename(self.ymodem[name])}"))
            else:
                options.append(("arm", "Arm the YMODEM sender with a file"))
            if name in self.console_res:
                options.append(("baud", f"Set the baud rate, {self.bauds.get(name, 'unknown')} now"))
        if name in self.clients:
            options.append(("disconnect", f"Disconnect the client, {self.clients[name]}"))
        if link.task is None and link.wanted():
            options.append(("reconnect", "Reconnect the link, if the console is free"))
        if kind == "jtag":
            what = f"{name} is for OpenOCD's remote_bitbang, on {LOCAL}:{port}"
        else:
            what = f"{name}, {path or f'raw TCP port {raw}'} on {LOCAL}:{port}"
        if not options:
            self.notify(what)
            return
        choice = await self.push_screen(Choose(what, options), wait_for_dismiss=True)
        if choice == "attach":
            await self.do_attach(name)
        elif choice == "log":
            await self.do_log(name)
        elif choice == "unlog":
            self.do_unlog(name)
        elif choice == "arm":
            await self.do_arm(name)
        elif choice == "disarm":
            del self.ymodem[name]
            self.set_ymodem(name)
            link.unwant()
        elif choice == "baud":
            await self.do_baud(name)
        elif choice == "disconnect" and name in self.writers:
            # Aborted, not closed: a close waits to write out what the client has
            # not read, and a client that has stopped reading would hold the
            # endpoint for ever. The session ends as on the client's EOF
            self.writers[name].transport.abort()
        elif choice == "reconnect":
            link.want()

    async def do_baud(self, name):
        """The console's baud rate: one of the usual ones, or the current, PATCHed as the SerialInterface's
        BitRate; the BMC keeps it across reboots."""
        current = self.bauds.get(name)
        options = [(str(r), f"{r}" + (" (now)" if r == current else "")) for r in sorted({*BAUDS, *([current] if current else [])})]
        choice = await self.push_screen(Choose(f"{name}: baud rate", options), wait_for_dismiss=True)
        if choice is None:
            return
        try:
            status, answer = await self.bmc.request("PATCH", self.console_res[name], {"BitRate": choice})
        except Exception as e:
            self.notify(f"{name}: {e}", severity="error")
            return
        detail = answer["error"].get("message", "") if isinstance(answer, dict) and "error" in answer else ""
        if status // 100 != 2:
            self.notify(f"{name}: {detail or f'HTTP {status}'}", severity="error")
        else:
            self.bauds[name] = int(choice)
            self.notify(f"{name}: {choice} baud")
            self.set_state(name)
        self.run_worker(self.poll())

    async def do_log(self, name):
        """Log the endpoint's link to a file, which wants the link, so that it is held with nobody attached."""
        path = await self.push_screen(
            PickFile(f"File to log the {name} to, appended to if it exists: type it, Tab completes, "
                     "or Down to the tree. Enter starts, Escape cancels.", self.logged), wait_for_dismiss=True)
        if path is None:
            return
        path = os.path.expanduser(path.strip())
        try:
            log = open(path, "ab")
        except OSError as e:
            self.notify(f"{e}", severity="error")
            return
        self.logs[name] = self.logged = path
        link = self.links[name]
        link.log = log
        await link.announce(f"log of the {name} of {self.bmc.host} started {time.strftime('%Y-%m-%d %H:%M:%S')}")
        self.set_log(name)
        link.want()

    def do_unlog(self, name):
        """Stop the log, which may have stopped by itself, on a failed write, since the menu was opened."""
        link = self.links[name]
        log, link.log = link.log, None
        if log is not None:
            log.close()
        self.logs.pop(name, None)
        self.set_log(name)
        link.unwant()

    async def do_arm(self, name):
        path = await self.push_screen(
            PickFile(f"File for the YMODEM receiver on the {name}, U-Boot's loady or rb: type it, Tab completes, "
                     "or Down to the tree. Enter arms, Escape cancels.", self.ymodem.get(name) or self.sent),
            wait_for_dismiss=True)
        if path is None:
            return
        path = os.path.expanduser(path.strip())
        if not os.path.isfile(path):
            self.notify(f"{path or 'no file'}: no such file", severity="error")
            return
        self.ymodem[name] = self.sent = path
        self.set_ymodem(name)
        self.links[name].want()  # a receiver is served with nobody attached

    async def do_attach(self, name):
        if not sys.stdin.isatty():
            self.notify(f"The {name} needs a terminal", severity="warning")
            return
        if name in self.clients:
            if not await self.confirm(f"{name} has a client, {self.clients[name]}, which would lose it. Attach anyway?"):
                return
            if (writer := self.writers.get(name)) is not None:  # unless it left during the asking
                writer.transport.abort()  # see the disconnect choice
        async with self.locks[name]:  # a local client arriving meanwhile waits
            self.attached = name
            self.set_state(name)
            self.suspended = True
            try:
                with self.suspend(), self.batch_update():  # see do_fw_update()
                    print(f"{name} of {self.bmc.host}, Enter ~ . to come back", flush=True)
                    try:
                        how = await attach(self.links[name])
                    except Exception as e:
                        how = str(e)
            finally:
                self.suspended = False
                self.refresh_cells()
            self.attached = None
            self.set_state(name)
        if how not in ("escape", "eof"):
            why = {"closed": self.links[name].state, "failed": "the terminal could not be written"}.get(how, how)
            self.notify(f"{name}: {why}", severity="warning")

    # Local sockets

    async def serve(self, name, port):
        """Put each local client of the port on the endpoint's link, one at a time."""

        async def client(reader, writer):
            peer = writer.get_extra_info("peername")[:2]
            who = await asyncio.to_thread(socket_owner, writer.get_extra_info("sockname")[:2], peer)
            peer = who or "%s:%d" % peer
            nodelay(writer.get_extra_info("socket"))

            async def write(data):
                writer.write(data)
                await writer.drain()

            async with self.locks[name]:  # a second client waits for the first to finish
                self.clients[name] = peer
                self.writers[name] = writer
                self.set_state(name)
                dlog(f"{name}: local client {peer} connected")
                try:
                    how = await self.links[name].session(reader, write, client=reader)
                    if how == "closed":
                        dlog(f"{name}: notifying closed, link state {self.links[name].state!r}")
                        self.notify(f"{name}: {self.links[name].state}", severity="warning")
                    elif how == "failed":
                        dlog(f"{name}: local client {peer} failed")
                except Exception as e:
                    self.notify(f"{name}: {e}", severity="error")
                finally:
                    await close_writer(writer)
                    del self.clients[name]
                    del self.writers[name]
                    self.set_state(name)
                    dlog(f"{name}: local client gone")

        loop = asyncio.get_running_loop()

        def protocol():
            # start_server() would do the same with a plain StreamReader, which tells
            # of its end only to the one reading it
            reader = ClientReader(loop=loop)
            return asyncio.StreamReaderProtocol(reader, client, loop=loop)

        try:
            server = await loop.create_server(protocol, LOCAL, port)
        except OSError as e:
            self.unbound[name] = f"not listening: {e.strerror}"  # kept: every poll sets the state afresh
            self.set_state(name)
            return
        self.set_state(name)
        async with server:
            await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="A terminal UI for a WallaBMC and its host")
    parser.add_argument("bmc", nargs="?", default=os.environ.get("WALLABMC", "wallabmc"),
                        help="BMC address: https, or http when only port 80 answers, which "
                             "needs --insecure (default $WALLABMC or wallabmc)")
    parser.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                        help="BMC admin password (default $WALLABMC_PASSWORD, else prompted for)")
    parser.add_argument("-k", "--insecure", action="store_true",
                        help="reach the BMC insecurely: over http, the password in the clear, or over https "
                             "without verifying the TLS certificate")
    parser.add_argument("--debug", metavar="FILE",
                        help="append link lifecycle events to FILE, to diagnose connection problems")
    args = parser.parse_args()

    try:
        url = urlsplit(args.bmc if "://" in args.bmc else f"https://{args.bmc}")
        bad = (url.scheme not in ("http", "https") or not url.hostname
               or "@" in url.netloc or url.port == 0)
    except ValueError:  # brackets that do not match, a port that is no number
        bad = True
    if bad:
        parser.error("give the BMC as an address, https://address or http://address")
    if "://" not in args.bmc and url.port is None:
        try:
            url = urlsplit(f"{probe_scheme(url.hostname, args.insecure)}://{args.bmc}")
        except ValueError as e:
            parser.error(str(e))
    if url.scheme == "http" and not args.insecure:
        parser.error(f"{args.bmc!r}: http:// sends the admin password in the clear: "
                     "give --insecure if that is meant")
    if url.path.strip("/") or url.query or url.fragment:
        parser.error(f"{args.bmc!r}: the BMC takes no path")

    if args.debug:
        global DEBUG
        DEBUG = open(args.debug, "a")
        dlog(f"=== wallabmctl start, BMC {args.bmc} ===")

    if args.password is None:
        args.password = getpass.getpass("BMC password: ")

    Wallabmctl(BMC(url, args.password, args.insecure)).run()


if __name__ == "__main__":
    main()
