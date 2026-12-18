#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Connect a WallaBMC console websocket to stdin/stdout, a command, or a socket.

    ws-pipe.py wss://bmc/console/host -k              interactive, Enter ~ . to quit
    echo 'ls' | ws-pipe.py wss://bmc/console/host -k  one command, and its output until that stops
    ws-pipe.py wss://bmc/console/host -k --exec 'expect boot.exp'
    ws-pipe.py wss://bmc/jtag -k --listen 7777        then OpenOCD remote_bitbang to port 7777

Input to the host console is paced by pings, so that it is never far ahead
of the BMC's UART and the end of the input means the BMC has it all. The
BMC shell doesn't answer pings, and its input isn't paced. --no-pace turns
pacing off for an endpoint that answers pings but answers each request
anyway, such as JTAG, where the pong per write only adds a round trip.

Requires the websockets package, version 14 or later.
"""
import argparse
import asyncio
import getpass
import os
import shlex
import signal
import socket
import ssl
import stat
import sys
import termios
import tty

import websockets

if int(websockets.__version__.split(".")[0]) < 14:
    sys.exit(f"websockets {websockets.__version__} is too old, 14 or later is needed")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def nodelay(sock):
    """Small writes answered one at a time must not wait for delayed ACKs."""
    if sock is not None and sock.family != socket.AF_UNIX:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


# The host console answers a ping only once it has written the input sent
# before it to the UART, 11.5 KB/s at 115200 baud, so a pong says that input
# has been delivered. Waiting for one after each frame keeps a pipeline's
# input from piling up in buffers far ahead of the BMC, where the end of it
# would be seen, and the session ended, with most of it still to go. The
# BMC shell doesn't answer pings, so a session starts by seeing whether its
# endpoint does.
PROBE_TIMEOUT = 2  # seconds for the first pong before concluding they don't come
PONG_TIMEOUT = 10  # seconds for a later pong before giving up on pacing
TLS_RECORD_MAX = 4096  # bytes of a TLS record the BMC can receive, its MBEDTLS_SSL_IN_CONTENT_LEN
# A frame is sent as one TLS record: the chunk, a header of up to 8 bytes (with the
# mask a client sends), and with escape a ~ held from the read before
CHUNK_MAX = TLS_RECORD_MAX - 8 - 1
CLOSE_WAIT = 2  # seconds for a local client's socket to close with what it has not read, before it is aborted


async def pong(ws, timeout):
    """Send a ping and wait for its pong. False if it doesn't come in time."""
    try:
        waiter = await ws.ping()
        await asyncio.wait_for(asyncio.shield(waiter), timeout)
        return True
    except asyncio.TimeoutError:
        return False


async def pump_in(ws, reader, escape, chunk, probe):
    """Send what is read from reader to the websocket, at most chunk bytes a frame.

    With escape, Enter ~ . ends the session like ssh. The ~ is held back
    until the next byte shows whether it was an escape.

    probe is the task finding out whether the endpoint answers pings. If
    it does, each frame is followed by a ping and the next waits for the pong.
    """
    esc = 1  # 1: after Enter, as at the start, 2: after Enter ~ (the ~ is held), 0: elsewhere
    pace = None  # not known until the probe is done
    try:
        while True:
            data = await reader.read(chunk)
            if not data:
                return "eof"

            out = bytearray()
            if escape:
                for b in data:
                    if esc == 2:
                        if b == ord("."):
                            if out:  # what was typed before the escape still goes
                                await ws.send(bytes(out))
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
                if pace is None:
                    pace = await probe
                await ws.send(bytes(out))
                if pace and not await pong(ws, PONG_TIMEOUT):
                    log("The BMC has stopped answering pings, input is no longer paced")
                    pace = False
    except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed):
        return "closed"


async def pump_out(ws, write):
    """Write what the websocket receives with write(bytes)."""
    try:
        async for message in ws:
            if isinstance(message, str):
                message = message.encode("utf-8")
            await write(message)
    except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed, ConnectionError):
        pass
    return "closed"


async def bridge(args, ws, probe, reader, write, escape=False):
    """Run the session until either side finishes. Returns how the input side ended."""
    loop = asyncio.get_running_loop()
    last_output = loop.time()

    async def write_noting(data):
        nonlocal last_output
        last_output = loop.time()
        await write(data)

    reading = asyncio.create_task(pump_in(ws, reader, escape, args.chunk, probe))
    writing = asyncio.create_task(pump_out(ws, write_noting))
    done, _ = await asyncio.wait({reading, writing}, return_when=asyncio.FIRST_COMPLETED)

    ended = (reading.done() and not reading.cancelled() and reading.exception() is None
             and reading.result() == "eof")
    if ended and not writing.done():
        # Input is finished; keep collecting output until the BMC closes, or
        # until none has come for the linger time, counted from now: a pong
        # says the BMC has the input, not that the host has finished answering
        # it, and the answer to the last of it is still to come.
        last_output = loop.time()
        while not writing.done():
            quiet = None if args.wait else args.linger - (loop.time() - last_output)
            if quiet is not None and quiet <= 0:
                break
            try:
                await asyncio.wait_for(asyncio.shield(writing), quiet)
            except asyncio.TimeoutError:
                pass

    for task in (reading, writing, probe):
        task.cancel()
    await asyncio.gather(reading, writing, probe, return_exceptions=True)
    for task in (reading, writing):
        # Anything but the ends the pumps know is an error of ours: not to be lost
        if task.done() and not task.cancelled() and task.exception() is not None:
            raise task.exception()
    return reading.result() if reading.done() and not reading.cancelled() else "closed"


def connect(args):
    """The websocket connection, as an async context manager."""
    headers = {}
    for h in args.header:
        if ":" in h:
            k, v = h.split(":", 1)
            headers[k.strip()] = v.strip()

    ssl_ctx = None
    if args.url.lower().startswith("wss://"):
        ssl_ctx = ssl.create_default_context()
        if args.insecure:
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

    return websockets.connect(
        args.url,
        additional_headers=headers,
        ssl=ssl_ctx,
        subprotocols=args.subprotocol or None,
        ping_interval=args.ping,
        ping_timeout=None,  # the shell never answers, a console only once it has written what came before
        close_timeout=2,  # the BMC may not answer the close handshake
    )


async def open_session(args, ws):
    """Authenticate, and return the task finding out whether to pace input by pings.

    Unless --no-pace, that is whether the endpoint answers them.
    """
    await ws.send(f"Auth:admin_{args.password}")
    nodelay(ws.transport.get_extra_info("socket"))
    if args.no_pace:
        return asyncio.create_task(asyncio.sleep(0, result=False))
    return asyncio.create_task(pong(ws, PROBE_TIMEOUT))


async def stdin_reader():
    loop = asyncio.get_running_loop()

    def on_thread():
        # A file, as "< commands", can't be a pipe transport: read it on a thread,
        # and only while the reader has room, which it tells its transport
        reader = asyncio.StreamReader()

        class Gate:
            """What the reader asks of its transport: to stop reading when its buffer is full,
            and go on once there is room."""

            def __init__(self):
                self.room = asyncio.Event()
                self.room.set()

            def pause_reading(self):
                self.room.clear()

            def resume_reading(self):
                self.room.set()

        gate = Gate()
        reader.set_transport(gate)

        async def feed():
            while True:
                await gate.room.wait()
                data = await asyncio.to_thread(sys.stdin.buffer.read, 4096)
                if not data:
                    break
                reader.feed_data(data)
            reader.feed_eof()
        reader.feeder = asyncio.create_task(feed())  # held, or the task could be collected
        return reader

    if stat.S_ISREG(os.fstat(sys.stdin.fileno()).st_mode):
        return on_thread()
    # Not a pipe transport, which would set the descriptor non-blocking: in a
    # terminal that is the one open file stdout and stderr share, so their
    # writes would fail with EAGAIN, and the shell would be left with it
    reader = asyncio.StreamReader()
    fd = sys.stdin.fileno()
    eof = False

    def readable():
        nonlocal eof
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            reader.feed_data(data)
        else:
            eof = True
            loop.remove_reader(fd)
            reader.feed_eof()

    class Taps:
        """What the reader asks of its transport: no reads while its buffer is full, so a fast
        pipe into a slow console doesn't pile up in memory, and reads again once there is room."""

        def pause_reading(self):
            loop.remove_reader(fd)

        def resume_reading(self):
            if not eof:
                loop.add_reader(fd, readable)

    reader.set_transport(Taps())
    try:
        loop.add_reader(fd, readable)
    except PermissionError:
        # /dev/null, which epoll refuses as it does any file: read it as one
        return on_thread()
    return reader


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


async def run_stdio(args):
    """stdin/stdout, or with --exec a command's stdout/stdin, on one websocket."""
    escape = not args.exec and sys.stdin.isatty()
    old_tty = raw_tty(sys.stdin.fileno()) if escape else None
    proc = None
    status = 1
    try:
        async with connect(args) as ws:
            probe = await open_session(args, ws)
            try:
                if args.exec:
                    proc = await asyncio.create_subprocess_exec(
                        *shlex.split(args.exec), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                    reader = proc.stdout

                    async def write(data):
                        proc.stdin.write(data)
                        await proc.stdin.drain()
                else:
                    reader = await stdin_reader()
                    write = stdout_write

                how = await bridge(args, ws, probe, reader, write, escape)
            finally:
                # bridge() ends the probe; a failure before it would leave the
                # probe to be closed under, and its error never collected
                probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
            status = 0
            if how == "closed":
                # The BMC closed the connection before the input had ended: a
                # bad password, or a console taken over by another client, with
                # code 1000 too for a console it refuses as already in use
                log(f"\r\nConnection closed by the BMC (code {ws.close_code})")
                status = 1
    except Exception as e:
        log(f"\r\nConnection error: {e}")
    finally:
        if old_tty:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_tty)

    if proc:
        proc.stdin.close()
        try:
            rc = await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.terminate()
            try:
                rc = await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                rc = await proc.wait()
        return status or rc  # the BMC dropping the session counts, however the command ended
    return status


def stale_socket(path):
    """True for a socket nothing listens on, left by a run that was killed: remove it."""
    if not stat.S_ISSOCK(os.stat(path).st_mode):
        return False
    with socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.connect(path)
            return False
        except ConnectionRefusedError:
            os.unlink(path)
            return True
        except OSError:
            return False


async def run_listen(args):
    """Accept socket clients, one at a time, each on its own websocket."""
    lock = asyncio.Lock()

    async def client(reader, writer):
        name = writer.get_extra_info("peername") or "unix socket client"
        nodelay(writer.get_extra_info("socket"))
        async with lock:  # a second client waits for the first to finish
            log(f"{name}: connected, opening {args.url}")
            try:
                async with connect(args) as ws:
                    probe = await open_session(args, ws)

                    async def write(data):
                        writer.write(data)
                        await writer.drain()

                    how = await bridge(args, ws, probe, reader, write)
                    log(f"{name}: {'client closed' if how == 'eof' else 'BMC closed'}")
            except Exception as e:
                log(f"{name}: {e}")
            finally:
                # With what the client has not read, or aborted: a client that has
                # stopped reading would hold the endpoint for ever
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), CLOSE_WAIT)
                except asyncio.TimeoutError:
                    log(f"{name}: not reading, aborted")
                    writer.transport.abort()
                except (ConnectionError, OSError):
                    pass

    if "/" in args.listen:
        if os.path.exists(args.listen) and not stale_socket(args.listen):
            log(f"{args.listen} exists")
            return 1
        server = await asyncio.start_unix_server(client, path=args.listen)
        where = args.listen
    else:
        host, port = args.listen_addr
        server = await asyncio.start_server(client, host, port)
        where = f"{host}:{port}"
    log(f"Listening on {where} for {args.url}")
    try:
        async with server:
            await server.serve_forever()
    finally:
        if "/" in args.listen:
            os.unlink(args.listen)
    return 0


async def main():
    parser = argparse.ArgumentParser(
        description="Connect a WallaBMC console websocket to stdin/stdout, a command, or a socket")
    parser.add_argument("url", help="websocket URL, e.g. wss://10.0.0.1/console/host; "
                                    "ws:// needs --insecure")
    parser.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                        help="BMC admin password (default $WALLABMC_PASSWORD, else prompted for)")
    parser.add_argument("-H", "--header", action="append", default=[],
                        help="extra request header, e.g. 'X-Auth-Token: xyz'")
    parser.add_argument("-k", "--insecure", action="store_true",
                        help="connect insecurely: over ws://, the password in the clear, or over wss:// "
                             "without verifying the TLS certificate")
    parser.add_argument("-s", "--subprotocol", action="append", default=[],
                        help="websocket subprotocol to request")
    parser.add_argument("--ping", type=float, metavar="SECONDS",
                        help="send a websocket ping this often (a host console and a JTAG chain answer them, "
                             "the BMC shell does not; an unanswered one does not end the session)")
    parser.add_argument("-c", "--chunk", type=int, default=2048, metavar="BYTES",
                        help=f"send input in frames of at most this many bytes (default 2048, at most {CHUNK_MAX}); "
                             "each is one TLS record, which the BMC can't receive beyond 4 KiB")
    parser.add_argument("--no-pace", action="store_true",
                        help="don't wait for a pong after each frame before sending the next; "
                             "for an endpoint that answers each request anyway, such as JTAG")
    parser.add_argument("-l", "--linger", type=float, default=0.2, metavar="SECONDS",
                        help="after input ends, stop once no output has come for this long (default 0.2)")
    parser.add_argument("-w", "--wait", action="store_true",
                        help="after input ends, keep showing output until the BMC closes the connection")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-e", "--exec", metavar="COMMAND",
                      help="run COMMAND with its stdin and stdout connected to the websocket")
    mode.add_argument("-L", "--listen", metavar="[HOST:]PORT|PATH",
                      help="listen on a TCP port (HOST default 127.0.0.1) or a unix socket path, which must have a / in it, "
                           "and connect each client to the websocket, one at a time, e.g. for OpenOCD's remote_bitbang; "
                           "whoever can reach the port or the socket gets the session, with no password asked")
    args = parser.parse_args()

    if not 1 <= args.chunk <= CHUNK_MAX:
        parser.error(f"--chunk must be between 1 and {CHUNK_MAX}")
    if not args.url.lower().startswith(("ws://", "wss://")):
        parser.error("the URL must start with ws:// or wss://")
    if args.url.lower().startswith("ws://") and not args.insecure:
        parser.error("ws:// sends the admin password in the clear: give --insecure if that is meant")
    if args.listen and "/" not in args.listen:
        host, _, port = args.listen.rpartition(":")
        if not port.isdigit():
            parser.error("--listen takes [HOST:]PORT, or a PATH with a / in it")
        args.listen_addr = (host.strip("[]") or "127.0.0.1", int(port))  # [::1]:7777 for IPv6
    if args.password is None:
        args.password = getpass.getpass("BMC password: ")

    if args.exec or (not args.listen and not sys.stdin.isatty()):
        # Not a terminal session, where Ctrl-C is a byte for the host and
        # Enter ~ . ends the session. Let Ctrl-C kill the process at once,
        # rather than end the session and wait for the BMC's answer, which
        # comes only once it has taken the input already sent. A listener
        # keeps asyncio's handling, so that it removes its unix socket.
        signal.signal(signal.SIGINT, signal.SIG_DFL)

    if args.listen:
        return await run_listen(args)
    return await run_stdio(args)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
