#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_qemu_nor.py [-v] ZEPHYR.ELF

Tests the boot flash writer of the firmware itself, on QEMU: its HTTP
endpoints, the upload of an image in one request and in pieces, at an
offset, what becomes of one that is cut, aborted or turned down, the
shell's nor commands beside an upload, and scripts/nor-write.py.

The image that CI tests has no HTTP server, so this wants a qemu_cortex_m3
image built for it, with the Redfish server over plain HTTP and the admin
password "testpw": the build of run_qemu_sd.py with -DCONFIG_APP_SD=n in
place of -DCONFIG_APP_NOR=n, and without -DCONFIG_APP_HEXDUMP=n, because
this test types a hexdump write. boards/qemu_cortex_m3.md has the build
line.
The flash is that image's simulated flash of four sectors of 512 bytes.
docs/nor.md, "Testing the flash writer", lists this beside the writer's
other tests.

The script does not take the BMC's word for what the flash holds. The
simulated flash is an array in the machine's memory: the script finds the
array in the ELF file, has QEMU save those bytes, and compares them with a
model of the flash that it keeps. The counts of sectors written and
unchanged are the BMC's word, held against the model's: the bytes cannot
show a sector that was written again with what it held, nor an erase that
was not needed.

It needs qemu-system-arm, and takes a free port of this computer by
itself for the BMC's HTTP server. It tests HTTP/2 with frames of its own,
and with curl installed also as curl speaks it. -v prints the BMC's
console at the end.
"""
import base64
import http.client
import itertools
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ARGS = [a for a in sys.argv[1:] if a != '-v']
if len(ARGS) != 1 or ARGS[0].startswith('-'):
    sys.exit(__doc__)
ELF = ARGS[0]
# A free port of this computer, which QEMU forwards to the BMC's HTTP server
with socket.socket() as s:
    s.bind(('127.0.0.1', 0))
    HTTP = s.getsockname()[1]
URL = 'http://127.0.0.1:%d' % HTTP
AUTH = 'Basic ' + base64.b64encode(b'admin:testpw').decode()
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
# CONFIG_APP_NOR_SECTOR_SIZE of this image, and the simulated flash of
# boards/qemu_cortex_m3.overlay. Every size and offset of the checks is
# made of these.
SECTOR = 512
FLASH = 4 * SECTOR
# NOR_PAGE of src/nor.c: the writer programs a sector a page at a time
PAGE = 256
THIRD = SECTOR // 3
# The image of most checks: it ends inside its third sector
SIZE = 3 * SECTOR - THIRD
# What a sender has sent that stops in mid-image: the first sector, which
# the flash then has, and a third of the second
PART = SECTOR + THIRD
# The three lines of the simulated flash's mux: the data register of the
# GPIO port that boards/qemu_cortex_m3.overlay puts them on. It reads 0x6
# while a job has the flash, and 0x0 while the host has it.
MUX_LINES = 'devmem 0x400053fc'
fails = []
log = []


def check(what, cond, detail=''):
    print('%s %s %s' % ('ok  ' if cond else 'FAIL', what, detail), flush=True)
    if not cond:
        fails.append(what)


def symbol(name):
    """The address and the size of a symbol of the image, from the .symtab
    of its ELF file: one of 32 bits with little-endian fields, as an image
    for a Cortex-M is"""
    try:
        with open(ELF, 'rb') as f:
            elf = f.read()
    except OSError as e:
        sys.exit(str(e))
    if elf[:6] != b'\x7fELF\x01\x01':
        sys.exit('%s: not a little-endian ELF32 file' % ELF)
    shoff, = struct.unpack_from('<I', elf, 32)
    shentsize, shnum = struct.unpack_from('<HH', elf, 46)
    sections = [struct.unpack_from('<10I', elf, shoff + i * shentsize) for i in range(shnum)]
    for _, kind, _, _, offset, size, link, _, _, entsize in sections:
        if kind != 2:   # SHT_SYMTAB
            continue
        strings = sections[link][4]     # sh_offset of its string table
        for at in range(offset, offset + size, entsize):
            st_name, st_value, st_size = struct.unpack_from('<3I', elf, at)
            start = strings + st_name
            if elf[start:elf.index(b'\0', start)] == name.encode():
                return st_value, st_size
    sys.exit('%s: no symbol %s: has this image the simulated flash?' % (ELF, name))


class Qemu:
    def __init__(self):
        # The simulated flash is this array of Zephyr's flash simulator, in
        # the machine's memory
        self.flash_at, size = symbol('mock_flash_0')
        if size != FLASH:
            sys.exit('%s: its simulated flash has %d bytes, and this test wants one of %d'
                     % (ELF, size, FLASH))
        # QEMU connects its monitor to this socket when it starts
        self.dir = tempfile.TemporaryDirectory()
        mon = socket.socket(socket.AF_UNIX)
        mon.bind(os.path.join(self.dir.name, 'monitor'))
        mon.listen(1)
        cmd = ('qemu-system-arm -M lm3s6965evb -nographic -kernel %s -net nic,model=stellaris '
               '-net user,hostfwd=tcp:127.0.0.1:%d-:80' % (ELF, HTTP)).split()
        cmd += ['-qmp', 'unix:' + mon.getsockname()]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, bufsize=0)
        self.buf = ''
        self.lock = threading.Lock()
        threading.Thread(target=self._rd, daemon=True).start()
        mon.settimeout(20)
        try:
            conn = mon.accept()[0]
        except socket.timeout:
            self.p.kill()
            raise RuntimeError('QEMU did not start: %r' % self.text()[-300:]) from None
        finally:
            mon.close()
        # The monitor answers at once: a run must not hang on one that
        # does not
        conn.settimeout(20)
        self.mon = conn.makefile('rw')
        self.monitor('qmp_capabilities')

    def _rd(self):
        while True:
            c = self.p.stdout.read(1)
            if not c:
                return
            with self.lock:
                self.buf += c

    def text(self):
        with self.lock:
            return ANSI.sub('', self.buf)

    def wait(self, pat, timeout=40, start=0):
        end = time.time() + timeout
        while time.time() < end:
            m = re.search(pat, self.text()[start:])
            if m:
                return m
            time.sleep(0.05)
        raise RuntimeError('no %r on the console' % pat)

    def cmd(self, line, timeout=40):
        start = len(self.text())
        # Slowly: without the hexdump command the shell's receive ring
        # holds 64 characters
        for i in range(0, len(line), 16):
            self.p.stdin.write(line[i:i + 16])
            self.p.stdin.flush()
            time.sleep(0.05)
        self.p.stdin.write('\n')
        self.p.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            t = self.text()[start:].replace('\r', '')
            # Look for the command with its line end, and return what
            # follows. A log line that comes while the command is typed
            # brings a prompt of its own, before the command has run
            echo = t.find(line + '\n')
            if echo >= 0 and t.rstrip(' ').endswith('uart:~$'):
                log.append('> %s' % t)
                return t[echo + len(line):]
            time.sleep(0.05)
        raise RuntimeError('%r did not finish: %r' % (line, self.text()[start:]))

    def monitor(self, execute, **arguments):
        """Have QEMU run a command of its monitor"""
        self.mon.write(json.dumps({'execute': execute, 'arguments': arguments}) + '\n')
        self.mon.flush()
        while True:
            line = self.mon.readline()
            if not line:
                raise RuntimeError('QEMU has gone')
            answer = json.loads(line)
            if 'error' in answer:
                raise RuntimeError('QEMU: %s: %s' % (execute, answer['error']))
            if 'return' in answer:      # else its greeting, or an event
                return

    def flash(self):
        """The bytes of the simulated flash, as QEMU saves them from the
        machine's memory: not the BMC's word for them"""
        path = os.path.join(self.dir.name, 'flash')
        self.monitor('pmemsave', val=self.flash_at, size=FLASH, filename=path)
        with open(path, 'rb') as f:
            return f.read()


# The machine, once main() has started it
q = None
closed = []


def lingering():
    """Note that the BMC has closed a connection by itself. Such a
    connection keeps one of the BMC's network contexts for 1.5 s more. This
    build has 10 contexts where a board has 12 or more, so room() makes the
    next connection wait while three closed ones still keep theirs."""
    closed.append(time.time())


def room():
    while len([t for t in closed if time.time() - t < 1.6]) >= 3:
        time.sleep(0.1)


def req(path, body=None, auth=True, raw=None):
    room()
    r = urllib.request.Request(URL + path)
    if auth:
        r.add_header('Authorization', AUTH)
    if body is not None or raw is not None:
        r.data = raw if raw is not None else json.dumps(body).encode()
        r.add_header('Content-Type', 'application/json')
    # This image has 10 network contexts, fewer than a board: a connection
    # that still lingers can leave none for the next request
    for attempt in range(6):
        try:
            with urllib.request.urlopen(r, timeout=20) as f:
                return f.status, f.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except OSError:
            if attempt == 5:
                raise
            time.sleep(0.5)


def status():
    code, body = req('/nor')
    assert code == 200, code
    return json.loads(body)


def wait_state(want, timeout=20, done=0):
    """The status once the flash is in the state want, with done bytes of
    the image in the sectors that are written"""
    end = time.time() + timeout
    while True:
        st = status()
        if st['state'] == want and st['done'] >= done:
            return st
        if time.time() > end:
            raise RuntimeError('still %s' % st)
        time.sleep(0.2)


def where(offset):
    """The query that puts an image at offset in the flash: none for 0,
    where an image goes without one"""
    return '?offset=%d' % offset if offset else ''


def span(at, n, total):
    """The Content-Range of the n bytes that begin at at in an image of
    total bytes"""
    return 'bytes %d-%d/%d' % (at, at + n - 1, total)


class Upload:
    """One POST /nor/write, its body sent in the parts the caller chooses"""

    def __init__(self, size, auth=True, length=True, piece=False, crowd=False, on=None,
                 query=''):
        room()
        for attempt in range(6):
            if on is not None:
                # The next request of a connection that is kept
                self.c = on
                break
            try:
                self.c = http.client.HTTPConnection('127.0.0.1', HTTP, timeout=30)
                self.c.connect()
                break
            except OSError:
                if attempt == 5:
                    raise
                time.sleep(0.5)
        # The query is what follows the path: '?offset=N', or what a check
        # sends in its place
        self.c.putrequest('POST', '/nor/write' + query)
        if auth:
            self.c.putheader('Authorization', AUTH)
        self.c.putheader('Content-Type', 'application/octet-stream')
        if length:
            self.c.putheader('Content-Length', str(size))
        else:
            self.c.putheader('Transfer-Encoding', 'chunked')
        if crowd is True:
            # Headers that the server keeps, until it has room for no more
            for i in range(3):
                self.c.putheader('X-Auth-Code', 'x')
        if piece == 'long':
            # The first half of an image that comes in two requests, in
            # more characters than the server keeps of a header
            self.c.putheader('Content-Range', 'bytes 0-%d/%040d' % (size - 1, 2 * size))
        elif piece:
            # The value of the header: 'bytes first-last/total'
            self.c.putheader('Content-Range', piece)
        if crowd == 'after':
            # The same, behind the Content-Range: that one is kept
            for i in range(3):
                self.c.putheader('X-Auth-Code', 'x')
        self.c.endheaders()

    def send(self, data):
        self.c.send(data)

    def answer(self, whole=True):
        """Return the HTTP status. With whole the request has ended, so
        the answer is read to its end. An answer that comes before the end
        of its request has no end yet: the BMC ends it when the request
        ends."""
        r = self.c.getresponse()
        if whole:
            r.read()
        return r.status

    def close(self):
        self.c.close()


def stranger(method, body, auth=False):
    """A request to /nor/write that asks to go on as HTTP/2 ("Upgrade:
    h2c"), without a login unless auth: what the BMC sent back before it
    closed or went quiet. The server answers a method that the resource
    does not take itself, and hands the body on to the resource all the
    same."""
    room()
    s = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
    out = b''
    try:
        s.sendall(('%s /nor/write HTTP/1.1\r\nHost: bmc\r\n'
                   'Connection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\n'
                   'HTTP2-Settings: AAMAAABkAAQAoAAAAAIAAAAA\r\n%s'
                   'Content-Length: %d\r\n\r\n' % (
                       method, 'Authorization: %s\r\n' % AUTH if auth else '',
                       len(body))).encode() + body)
        s.settimeout(3)
        while True:
            d = s.recv(4096)
            if not d:
                break
            out += d
    except OSError:
        pass
    finally:
        s.close()
        lingering()
    return out


def raw(sends, wait=2):
    """Bytes as they are, each of sends in a write of its own, on one
    connection: what the BMC sent back within wait seconds of the last"""
    room()
    s = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
    out = b''
    try:
        for part in sends:
            s.sendall(part)
            time.sleep(0.3)
        s.settimeout(wait)
        while True:
            d = s.recv(4096)
            if not d:
                break
            out += d
    except OSError:
        pass
    finally:
        s.close()
        lingering()
    return out


def post(n, more='', query=''):
    """The headers of a POST /nor/write of n bytes with the login"""
    return ('POST /nor/write%s HTTP/1.1\r\nHost: bmc\r\nAuthorization: %s\r\n'
            'Content-Length: %d\r\n%s\r\n' % (query, AUTH, n, more)).encode()


def upload(data, offset=0):
    """A whole image in one request, for offset in the flash: the HTTP
    status"""
    u = Upload(len(data), query=where(offset))
    try:
        u.send(data)
        return u.answer()
    finally:
        u.close()


def piece(data, at, total, on=None, auth=True, keep=False, offset=0):
    """One request with the bytes of an image of total bytes that begin at
    at, on the connection on or on one of its own: the HTTP status. keep:
    the connection is not closed, and is returned as well. offset: where
    the image goes in the flash, which every piece of it says."""
    u = Upload(len(data), auth, on=on, piece=span(at, len(data), total), query=where(offset))
    try:
        u.send(data)
        code = u.answer()
    except Exception:
        u.close()
        raise
    if keep:
        return code, u.c
    u.close()
    return code


def pieces(data, n, one=True, offset=0):
    """An image in requests of n bytes, on one connection or on one each:
    the HTTP status of each"""
    codes = []
    on = None
    for at in range(0, len(data), n):
        if one:
            code, on = piece(data[at:at + n], at, len(data), on, keep=True, offset=offset)
        else:
            code = piece(data[at:at + n], at, len(data), offset=offset)
        codes.append(code)
        if code != 204:
            break
    if on is not None:
        on.close()
    return codes


seeds = itertools.count(1)


def pattern(n):
    """n bytes for the flash that differ from sector to sector, with no 00
    and no ff among them, and with another byte at every place than the
    pattern before has there"""
    seed = next(seeds)
    return bytes(1 + (i * 7 + seed) % 254 for i in range(n))


def image():
    """A new image of SIZE bytes, and its CRC-32 as GET /nor gives it"""
    data = pattern(SIZE)
    return data, '%08x' % zlib.crc32(data)


# What the flash should hold. sectors() and holds() reckon with it, and
# flash_is() keeps it.
model = bytearray()


def flash_is(want, over=True):
    """Whether the flash holds the bytes want, as QEMU reads them. A
    difference is printed. over: no job is at work, and the model takes
    the flash as it is, so that a difference is reported once."""
    got = q.flash()
    bad = [i for i in range(FLASH) if got[i] != want[i]]
    if bad:
        print('     the flash differs from the model: %d of its bytes, the first at 0x%x, '
              '%02x for %02x' % (len(bad), bad[0], got[bad[0]], want[bad[0]]), flush=True)
    if over:
        model[:] = got
    return not bad


def kept():
    """Whether the flash is as the model has it: nothing was written"""
    return flash_is(bytes(model))


def sectors(data, offset=0):
    """How many sectors a write of data at offset has to write, and how
    many of its sectors hold their bytes already: (written, unchanged), as
    the model has the flash"""
    want = bytearray(model)
    want[offset:offset + len(data)] = data
    touched = range(offset // SECTOR, -(-(offset + len(data)) // SECTOR)) if data else ()
    differ = [n for n in touched
              if want[n * SECTOR:(n + 1) * SECTOR] != model[n * SECTOR:(n + 1) * SECTOR]]
    return len(differ), len(touched) - len(differ)


def holds(st, data, offset=0, n=None):
    """Whether the job that GET /nor gives as st has put the first n bytes
    of data into the flash at offset, all of data without n, and has left
    every other byte of the flash as it was. The model has the flash as it
    was before the job. The job's offset, its done and its counts of
    sectors written and unchanged must be what the model gives, and the
    bytes of the flash must be the model's with those of data in them."""
    n = len(data) if n is None else n
    want = bytearray(model)
    want[offset:offset + n] = data[:n]
    counts = (offset, n) + sectors(data[:n], offset)
    ok = (st['offset'], st['done'], st['sectors_written'], st['sectors_unchanged']) == counts
    if not ok:
        print('     the model has offset %d, done %d, %d sectors written, %d unchanged' % counts,
              flush=True)
    return flash_is(want, st['state'] == 'idle') and ok


def written(data, offset=0):
    """Upload data for offset and wait for the job: was it written as it
    was sent, and is the rest of the flash as it was"""
    code = upload(data, offset)
    end = wait_state('idle')
    return (code == 204 and end['result'] == 'ok'
            and end['crc32'] == '%08x' % zlib.crc32(data) and end['size'] == len(data)
            and holds(end, data, offset)), '%s %s' % (code, end)


class H2:
    """An HTTP/2 connection with its frames made by hand, for the forms of
    an upload that curl does not send"""

    def __init__(self):
        room()
        self.s = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
        self.s.sendall(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + self.frame(4, 0, 0))
        self.buf = b''
        self.stream = -1

    @staticmethod
    def frame(kind, flags, stream, payload=b''):
        return len(payload).to_bytes(3, 'big') + bytes([kind, flags]) + \
            stream.to_bytes(4, 'big') + payload

    @staticmethod
    def text(value):
        return bytes([len(value)]) + value.encode()

    @staticmethod
    def answered(payload):
        """:status, which this server sends first: indexed, or a literal of
        three digits, plain or in HPACK's Huffman code"""
        known = {0x88: 200, 0x89: 204, 0x8c: 400, 0x8d: 404, 0x8e: 500}
        if payload[0] in known:
            return known[payload[0]]
        if not payload[1] & 0x80:
            return int(payload[2:5])
        bits = ''.join(format(b, '08b') for b in payload[2:2 + (payload[1] & 0x7f)])
        digits = ''
        while len(digits) < 3:
            # 0 to 2 have five bits, 3 to 9 six
            n = 5 if int(bits[:5], 2) < 3 else 6
            digits += str(int(bits[:n], 2) - (0 if n == 5 else 22))
            bits = bits[n:]
        return int(digits)

    def upload(self, data, end, length=None, piece=False, auth=True, trailers=None, query=''):
        """POST /nor/write on the next stream. end says what ends the body:
        its last 'data' frame, an 'empty' frame of its own, as some clients
        send it, 'trailers', 'headers': the request ends with its headers
        and brings no body, or 'none': the stream stays open, and no
        answer is waited for. length: a Content-Length that is not the
        body's. piece: the value of a Content-Range, for one piece of an
        image. auth=False: without the login. trailers: their header
        block, where it is not the one field that says nothing. query:
        what follows the path, '?offset=N'. Returns the HTTP status, the
        body, whether both came before anything followed the last frame,
        and what became of the stream: 'ended', 'open', or 'closed' with
        the connection."""
        self.stream += 2
        # HPACK without its table and without Huffman: indexed fields and
        # literals with an indexed name
        head = (b'\x83\x86' + b'\x04' + self.text('/nor/write' + query) + b'\x01'
                + self.text('127.0.0.1') + (b'\x0f\x08' + self.text(AUTH) if auth else b'')
                + b'\x0f\x0d' + self.text(str(len(data) if length is None else length)))
        if piece:
            # content-range is entry 30 of the static table
            head += b'\x0f\x0f' + self.text(piece)
        if end == 'headers':
            out = self.frame(1, 5, self.stream, head)
        else:
            out = self.frame(1, 4, self.stream, head) + \
                self.frame(0, 1 if end == 'data' else 0, self.stream, data)
        if end == 'empty':
            out += self.frame(0, 1, self.stream)
        elif end == 'trailers':
            out += self.frame(1, 5, self.stream,
                              trailers or b'\x00' + self.text('x-sent') + self.text('all'))
        self.s.sendall(out)
        if end == 'none':
            return None
        code = None
        body = b''
        early = None
        nudged = False
        stop = time.time() + 15
        while time.time() < stop:
            while len(self.buf) >= 9 and len(self.buf) >= 9 + int.from_bytes(self.buf[:3], 'big'):
                n, kind, flags = int.from_bytes(self.buf[:3], 'big'), self.buf[3], self.buf[4]
                mine = int.from_bytes(self.buf[5:9], 'big') == self.stream
                payload, self.buf = self.buf[9:9 + n], self.buf[9 + n:]
                if kind == 4 and not flags & 1:
                    self.s.sendall(self.frame(4, 1, 0))         # their settings
                elif kind == 1 and mine:
                    code = self.answered(payload)
                    if early is None:
                        early = not nudged
                elif kind == 0 and mine:
                    body += payload
                    if early is None:
                        early = not nudged
                if kind in (0, 1) and mine and flags & 1:
                    return code, body, bool(early), 'ended'
            try:
                self.s.settimeout(3)
                d = self.s.recv(4096)
                if not d:
                    lingering()
                    return code, body, bool(early), 'closed'
                self.buf += d
            except socket.timeout:
                # The server does not look at a frame without content
                # until more follows: a ping brings the end of the stream
                if nudged:
                    break
                nudged = True
                self.s.sendall(self.frame(6, 0, 0, bytes(8)))
            except OSError:
                lingering()
                return code, body, bool(early), 'closed'
        return code, body, bool(early), 'open'

    def reset(self):
        """RST_STREAM, with the code CANCEL, for the stream of the last upload"""
        self.s.sendall(self.frame(3, 0, self.stream, (8).to_bytes(4, 'big')))

    def close(self):
        self.s.close()


def run(cmd, timeout=60, turned_down=1, **kw):
    """A client of its own, which the BMC may turn down that many times"""
    room()
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    for i in range(turned_down):
        lingering()
    return r


# Runs a tool and prints how many connections it made. With GATE in its
# environment, "PORT METHOD N", the tool stops before its Nth request of
# that method: it connects to that port of this computer and goes on when
# the connection is closed. The tool takes SIGINT as a user's Ctrl-C, also
# when this script was started with that signal ignored.
COUNTED = '''
import os, runpy, signal, socket, sys
sys.dont_write_bytecode = True
sys.path.insert(0, %r)
import bmc_upload
made = []
connect = bmc_upload.Bmc.connect
def counted(self):
    made.append(1)
    return connect(self)
bmc_upload.Bmc.connect = counted
gate = os.environ.get("GATE", "").split()
sent = []
request = bmc_upload.Bmc.request
def gated(self, method, *args, **kwargs):
    sent.append(method)
    if gate[1:] == [method, str(sent.count(method))]:
        with socket.create_connection(("127.0.0.1", int(gate[0]))) as door:
            door.recv(1)
    return request(self, method, *args, **kwargs)
bmc_upload.Bmc.request = gated
signal.signal(signal.SIGINT, signal.default_int_handler)
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    print("connections %%d" %% len(made))
''' % HERE


def tool(name, pw, args, timeout=120):
    """Run a tool with pw in $WALLABMC_PASSWORD, or with no password if pw
    is None. The tool has no terminal: one that asks for the password
    fails."""
    env = dict(os.environ)
    env.pop('WALLABMC_PASSWORD', None)
    if pw is not None:
        env['WALLABMC_PASSWORD'] = pw
    r = run([sys.executable, '-B', '-c', COUNTED, os.path.join(HERE, name), '--insecure'] + args,
            timeout, 3, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    return r, (r.stdout + r.stderr).replace('\r', '\n').strip().splitlines()


def gated(pw, args, gate, meanwhile):
    """Run nor-write.py as tool() does, and stop it before one of its
    requests while meanwhile() runs. gate names the request: 'POST 2' is
    the tool's second POST. meanwhile() is given the tool's process, and
    is not called if the tool ends before that request. Returns the
    tool's exit status and its lines."""
    room()
    with socket.create_server(('127.0.0.1', 0)) as door:
        door.settimeout(0.2)
        env = dict(os.environ, WALLABMC_PASSWORD=pw,
                   GATE='%d %s' % (door.getsockname()[1], gate))
        p = subprocess.Popen(
            [sys.executable, '-B', '-c', COUNTED, os.path.join(HERE, 'nor-write.py'), '--insecure'] + args,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            waiting = None
            while waiting is None and p.poll() is None:
                try:
                    waiting = door.accept()[0]
                except socket.timeout:
                    pass
            if waiting is not None:
                with waiting:
                    meanwhile(p)
            out, err = p.communicate(timeout=120)
        except BaseException:
            p.kill()
            p.wait()
            raise
    for i in range(3):
        lingering()
    return p.returncode, (out + err).replace('\r', '\n').strip().splitlines()


def main():
    global q
    q = Qemu()
    try:
        q.wait(r'Address: ')
        q.p.stdin.write('\n')
        q.p.stdin.flush()
        q.wait(r'uart:~\$')
        time.sleep(1)
        data, crc = image()
        # No job has started the driver of the flash yet: the model takes
        # the machine's memory as it is
        model[:] = q.flash()

        check('GET /nor without a login is 401', req('/nor', auth=False)[0] == 401)
        st = status()
        keys = ['flash', 'state', 'stalled', 'host_off', 'size', 'offset', 'done', 'flash_size',
                'result', 'error', 'crc32', 'flash_id', 'sectors_written', 'sectors_unchanged']
        check('GET /nor has every key and no other', sorted(st) == sorted(keys), str(st))
        check('idle, none, the host off', st['state'] == 'idle' and st['result'] == 'none'
              and st['host_off'] is True, str(st))

        # a request that is turned down: answered before its body is sent
        for what, kw, want in (
                ('no login', dict(auth=False), 401),
                ('no Content-Length', dict(length=False), 411),
                ('a Content-Range that the server has no room to keep',
                 dict(piece=span(0, SIZE, 2 * SIZE), crowd=True), 400),
                ('a Content-Range that is too long for the server to keep',
                 dict(piece='long'), 400),
                ('a Content-Range that is not one', dict(piece='bytes 0-%d' % (SIZE - 1)), 416),
                ('a Content-Range in another unit',
                 dict(piece=span(0, SIZE, 2 * SIZE).replace('bytes', 'octets')), 416),
                ('a Content-Range with a sign', dict(piece='bytes -1/%d' % (2 * SIZE)), 416),
                ('a Content-Range that ends before it begins',
                 dict(piece='bytes %d-0/%d' % (SIZE - 1, 2 * SIZE)), 416),
                ('a Content-Range beyond its total', dict(piece=span(0, SIZE, SIZE - 1)), 416),
                ('a Content-Range of another length than the body',
                 dict(piece=span(0, SIZE - 1, 2 * SIZE)), 400),
                ('a piece that is not the first, and no write under way',
                 dict(piece=span(SIZE, SIZE, 2 * SIZE)), 409)
        ) + tuple(('the query %s' % query, dict(query=query), 400)
                  for query in ('?off=1', '?offset=010', '?offset=-1', '?offset=', '?offset=0x',
                                '?offset=1&x=2')):
            u = Upload(len(data), **kw)
            code = u.answer(whole=False)
            u.close()
            check('POST /nor/write with %s is %d, before any of the body' % (what, want),
                  code == want, str(code))
        check('POST /nor/write with no body is 411', upload(b'') == 411)
        check('GET /nor/write is 405', req('/nor/write')[0] == 405)
        st = status()
        check('nothing was started by those', st['state'] == 'idle' and st['result'] == 'none'
              and st['size'] == 0 and kept(), str(st))
        # The BMC takes no upload from a connection that asks to go on
        # from HTTP/1.1 as HTTP/2, with the login or without
        for auth in (False, True):
            out = stranger('POST', data, auth=auth)
            st = status()
            check('a POST with Upgrade: h2c and %s login: the connection is closed, nothing '
                  'is started' % ('the' if auth else 'no'), out.startswith(b'HTTP/1.1 101')
                  and st['state'] == 'idle' and st['result'] == 'none' and kept(),
                  '%r %s' % (out[:40], st))
        # nor one that asks for a protocol the server does not have: the
        # server answers 426 and still hands the request on. No other
        # check sends this image, so a job would show in GET /nor and in
        # the flash wherever this check stands
        before = status()
        out = raw([post(len(data), 'Connection: Upgrade\r\nUpgrade: other\r\n')
                   + pattern(len(data))])
        time.sleep(1)
        check('a POST that asks for another protocol, with the login: the 426 of the web '
              'server, nothing is started', out.startswith(b'HTTP/1.1 426')
              and status() == before and kept(), '%r %s' % (out[:40], status()))
        for path in ('/nor/probe', '/nor/hold', '/nor/abort'):
            code = req(path, {})[0]
            check('POST %s is 404' % path, code == 404, 'got %d' % code)

        # The first job starts the driver of the flash, as on a board whose
        # flash is behind a mux. The simulated flash is blank from then on.
        model[:] = b'\xff' * FLASH

        # a request that is turned down and sends its body all the same:
        # the BMC drops the body and ends the answer, and the connection
        # is good for the next request
        u = Upload(len(data), piece=span(SIZE, SIZE, 2 * SIZE))
        u.send(pattern(len(data)))
        code = u.answer()
        c = u.c
        c.request('POST', '/nor/write', body=data, headers={'Authorization': AUTH})
        r = c.getresponse()
        r.read()
        u.close()
        end = wait_state('idle')
        check('a 409 whose body comes all the same, then an image on the same connection',
              (code, r.status) == (409, 204) and end['result'] == 'ok' and end['crc32'] == crc
              and holds(end, data), '%s %s %s' % (code, r.status, end))

        # a header that the server dropped does no harm where the request
        # still has its Content-Range
        data, crc = image()
        u = Upload(len(data), piece=span(0, SIZE, SIZE), crowd='after')
        u.send(data)
        code = u.answer()
        u.close()
        end = wait_state('idle')
        check('a request that keeps its Content-Range and loses another header is taken',
              code == 204 and end['result'] == 'ok' and end['crc32'] == crc and holds(end, data),
              '%s %s' % (code, end))

        # the same for a request without a login
        data, crc = image()
        u = Upload(len(data), auth=False)
        u.send(pattern(len(data)))
        code = u.answer()
        c = u.c
        c.request('POST', '/nor/write', body=data, headers={'Authorization': AUTH})
        r = c.getresponse()
        r.read()
        u.close()
        end = wait_state('idle')
        check('a 401 whose body comes all the same, then an image on the same connection',
              (code, r.status) == (401, 204) and end['result'] == 'ok' and end['crc32'] == crc
              and holds(end, data), '%s %s %s' % (code, r.status, end))

        # too large: the job starts, and the flash's size turns it down. So
        # it does an image that the flash has room for, but not at its
        # offset, and an offset that needs more than 32 bits. One that
        # needs more than 64 bits is read as the largest that the BMC has
        for what, n, offset in (
                ('one byte more than the flash has', FLASH + 1, 0),
                ('one byte behind the last byte of the flash', 1, FLASH),
                ('a sector that ends one byte behind the flash', SECTOR, FLASH - SECTOR + 1),
                ('one byte at 4 GiB', 1, 1 << 32),
                ('one byte at 2^64', 1, 1 << 64)):
            u = Upload(n, query=where(offset))
            u.send(bytes(min(n, PART)))
            code = u.answer(whole=False)
            u.close()
            st = wait_state('idle')
            check('%s: 500 once the flash is known, image beyond the flash' % what,
                  code == 500 and st['result'] == 'failed'
                  and st['error'] == 'image beyond the flash' and st['size'] == n
                  and st['flash_size'] == FLASH
                  and holds(st, b'', min(offset, (1 << 64) - 1)), '%s %s' % (code, st))

        # a Content-Length that needs more than 32 bits
        u = Upload(5 << 30)
        u.send(bytes(PART))
        code = u.answer(whole=False)
        u.close()
        st = wait_state('idle')
        check('5 GiB in one request: 500, and GET /nor has its size', code == 500
              and st['error'] == 'image beyond the flash' and st['size'] == 5 << 30
              and holds(st, b''), '%s %s' % (code, st))

        # a good write
        data, crc = image()
        code = upload(data)
        mid = status()
        check('%d bytes: 204, and the job is still at work or done' % SIZE, code == 204
              and mid['state'] in ('writing', 'idle') and mid['size'] == SIZE,
              '%s %s' % (code, mid))
        st = wait_state('idle')
        check('then idle and ok, with the CRC-32', st['result'] == 'ok' and st['crc32'] == crc
              and st['size'] == SIZE and st['flash_size'] == FLASH and st['flash_id'] == ''
              and st['error'] == '' and holds(st, data), str(st))
        out = q.cmd('nor status')
        check('nor status: last job ok', 'last job: ok, %d bytes, crc32 %s, at 0x0, %d sectors '
              'written, %d unchanged' % (SIZE, crc, st['sectors_written'],
                                         st['sectors_unchanged']) in out, out.strip())
        check('nor status: flash line', 'flash: no ID, 4 sectors (0 MiB)' in out, out.strip())

        # the edges of a sector, which is the BMC's buffer, and the last
        # sector of an image, of which the flash keeps the rest
        bad = []
        for n in (1, SECTOR - 1, SECTOR, SECTOR + 1, 2 * SECTOR - 1, 2 * SECTOR, 2 * SECTOR + 1,
                  FLASH - 1, FLASH):
            ok, detail = written(pattern(n))
            if not ok:
                bad.append('%d: %s' % (n, detail))
        check('images of 1 to %d bytes are written, and the flash keeps what is behind them'
              % FLASH, not bad, ' | '.join(bad))

        # an image at an offset: inside one sector, from inside a sector
        # into the next, from inside the first sector to inside the last,
        # and the last byte of the flash
        bad = []
        for offset, n in ((SECTOR + THIRD, THIRD), (SECTOR - THIRD, 2 * THIRD),
                          (THIRD, FLASH - 2 * THIRD), (FLASH - 1, 1)):
            ok, detail = written(pattern(n), offset)
            if not ok:
                bad.append('%d at %d: %s' % (n, offset, detail))
        check('images that begin and end inside sectors are written, and the flash keeps what '
              'is before and behind them', not bad, ' | '.join(bad))
        # the offset as a hexadecimal number
        other = pattern(SECTOR)
        u = Upload(len(other), query='?offset=0x%x' % PART)
        u.send(other)
        code = u.answer()
        u.close()
        end = wait_state('idle')
        check('an image at ?offset=0x%x: 204, and the flash has it there' % PART, code == 204
              and end['result'] == 'ok' and holds(end, other, PART), '%s %s' % (code, end))
        # a sector that holds its bytes already is left alone, and counted.
        # n: the sectors that the image has bytes in
        data, crc = image()
        n = len(range(0, SIZE, SECTOR))
        ok, detail = written(data)
        again, detail = written(data)
        st = status()
        check('the same image again: every sector is unchanged, none is written', ok and again
              and (st['sectors_written'], st['sectors_unchanged']) == (0, n), detail)
        # Bits that go from 1 to 0 take no erase. A bit that must go from
        # 0 to 1 takes one, and the simulated flash keeps such a bit at 0
        # until its sector is erased. Either way the sector keeps its other
        # bytes. This byte is in the second sector of the image.
        low = bytes([data[PART] & (data[PART] - 1)])
        ok, detail = written(low, PART)
        check('a byte of which one bit goes from 1 to 0: its sector is written, and keeps its '
              'other bytes', ok and status()['sectors_written'] == 1, detail)
        ok, detail = written(data)
        st = status()
        check('the image again, of which one bit must go from 0 to 1: that sector is erased '
              'and written, the others are unchanged', ok
              and (st['sectors_written'], st['sectors_unchanged']) == (1, n - 1), detail)
        # Images of ff bytes over sectors that are written. A sector of
        # them: the sector is erased, and nothing of it is programmed. A
        # page of them at the start of the next sector: the erase leaves
        # that page blank, and the sector's other page is programmed again
        # with what it held. A pattern over the blank sector then takes no
        # erase. These writes run the step that passes over a blank page:
        # the bytes cannot tell it from one that programs ff
        ok, detail = written(pattern(2 * SECTOR), SECTOR)
        bad = [] if ok else ['a pattern of two sectors: %s' % detail]
        for what, n, offset in (('a sector', SECTOR, SECTOR), ('a page', PAGE, 2 * SECTOR)):
            ok, detail = written(b'\xff' * n, offset)
            if not ok:
                bad.append('%s: %s' % (what, detail))
        check('images of ff bytes over written sectors: a sector of them leaves the sector '
              'blank, a page of them leaves the rest of its sector as it was', not bad,
              ' | '.join(bad))
        ok, detail = written(pattern(SECTOR), SECTOR)
        check('and a pattern over the blank sector is written', ok, detail)

        # in small parts, and two images on one connection
        data, crc = image()
        u = Upload(len(data))
        for at in range(0, len(data), SECTOR // 5):
            u.send(data[at:at + SECTOR // 5])
            time.sleep(0.01)
        code = u.answer()
        st = wait_state('idle')
        check('an image sent a fifth of a sector at a time', code == 204 and st['result'] == 'ok'
              and st['crc32'] == crc and holds(st, data), '%s %s' % (code, st))
        data, crc = image()
        c = u.c
        c.request('POST', '/nor/write', body=data, headers={'Authorization': AUTH})
        r = c.getresponse()
        r.read()
        u.close()
        st = wait_state('idle')
        check('a second image on the same connection', r.status == 204 and st['result'] == 'ok'
              and st['crc32'] == crc and holds(st, data), '%s %s' % (r.status, st))

        # bytes behind the body in the same segment are not the image's
        data, crc = image()
        out = raw([post(len(data)) + data[:-THIRD], data[-THIRD:] + b'\r\n'])
        end = wait_state('idle')
        check('an image with a line end behind it in the same segment: 204, only the image '
              'is written', out.startswith(b'HTTP/1.1 204') and end['result'] == 'ok'
              and end['crc32'] == crc and end['size'] == len(data) and holds(end, data),
              '%r %s' % (out[:40], end))
        # A letter behind the body starts another request for the server,
        # which then never hands over the end of the body: that write
        # must not stay, nor take what the connection sends next. Failed,
        # it leaves the sectors that were done.
        data, crc = image()
        out = raw([post(len(data)) + data[:-THIRD], data[-THIRD:] + b'G',
                   b'ET /nor HTTP/1.1\r\nHost: bmc\r\n\r\n'], wait=12)
        end = wait_state('idle', timeout=70)
        check('an image with a letter behind it in the same segment: written whole, or failed',
              end['result'] == 'ok' and end['crc32'] == crc and holds(end, data)
              or end['result'] == 'failed' and holds(end, data, n=end['done']),
              '%r %s' % (out[:60], end))
        ok, detail = written(pattern(SIZE))
        check('and an upload works after it', ok, detail)
        # A second request that is sent before the first has its answer,
        # its request line in one segment with the last bytes of the first
        # image. The server joins the two URLs, hands those last bytes to
        # nobody, and passes the second body on with no word of a new
        # request. With a query on the first request the two URLs still
        # name /nor/write, so the handler reads the query with every call
        # that brings data: two URLs in a row are none, and the write ends.
        # Nothing of the second image may come into the flash, neither at
        # its own offset nor as the end of the first image.
        data, crc = image()
        other = pattern(SECTOR)
        line, rest = post(len(other), query=where(3 * SECTOR)).split(b'\r\n', 1)
        out = raw([post(len(data), query='?offset=0') + data[:-THIRD],
                   data[-THIRD:] + line + b'\r\n', rest + other])
        end = wait_state('idle')
        check('a second request behind the last bytes of an image for ?offset=0: one answer, '
              '400, and the write ends', out.startswith(b'HTTP/1.1 400')
              and out.count(b'HTTP/1.1') == 1 and end['result'] == 'failed'
              and end['error'] == 'upload ended early', '%r %s' % (out[:40], end))
        check('and the flash has nothing of the second image', holds(end, data, n=2 * SECTOR),
              str(end))
        # Without a query on the first request the two URLs name nothing.
        # The web server answers 404 and calls nobody, and the write ends
        # with the connection.
        data, crc = image()
        out = raw([post(len(data)) + data[:-THIRD], data[-THIRD:] + line + b'\r\n',
                   rest + other])
        end = wait_state('idle')
        check('the same behind an image without a query: the 404 of the web server, and the '
              'write ends with nothing of the second image',
              end['result'] == 'failed' and end['error'] == 'upload ended early'
              and holds(end, data, n=2 * SECTOR) and out.startswith(b'HTTP/1.1 404')
              and b'HTTP/1.1 204' not in out, '%r %s' % (out[:40], end))
        ok, detail = written(pattern(SIZE))
        check('and an upload works after both', ok, detail)

        # an image in pieces, each a request with a Content-Range
        data, crc = image()
        codes = pieces(data, -(-SIZE // 3))
        end = wait_state('idle')
        check('an image in three pieces on one connection: 204 each', codes == [204, 204, 204]
              and end['result'] == 'ok' and end['crc32'] == crc and holds(end, data),
              '%s %s' % (codes, end))
        data, crc = image()
        codes = pieces(data, SECTOR, one=False)
        end = wait_state('idle')
        check('in pieces of a sector, each on a connection of its own',
              codes == [204, 204, 204] and end['result'] == 'ok' and end['crc32'] == crc
              and holds(end, data), '%s %s' % (codes, end))
        data, crc = image()
        codes = pieces(data, SECTOR // 7)
        end = wait_state('idle')
        check('in pieces of a seventh of a sector',
              codes == [204] * len(range(0, SIZE, SECTOR // 7)) and end['result'] == 'ok'
              and end['crc32'] == crc and holds(end, data), '%s %s' % (codes, end))
        # every piece of an image says where in the flash the image goes
        other = pattern(SIZE - THIRD)
        codes = pieces(other, -(-len(other) // 3), offset=THIRD)
        end = wait_state('idle')
        check('in three pieces for an offset inside a sector: 204 each, and the flash has '
              'the image there', codes == [204, 204, 204] and end['result'] == 'ok'
              and end['crc32'] == '%08x' % zlib.crc32(other) and holds(end, other, THIRD),
              '%s %s' % (codes, end))
        code = piece(bytes(PART), 0, FLASH + 1)
        st = wait_state('idle')
        check('the first piece of one byte more than the flash has: 500, image beyond the '
              'flash', code == 500 and st['error'] == 'image beyond the flash'
              and holds(st, b''), '%s %s' % (code, st))
        # a total that needs more than 32 bits
        code = piece(bytes(PART), 0, 5 << 30)
        st = wait_state('idle')
        check('the first piece of 5 GiB: 500, and GET /nor has its size', code == 500
              and st['error'] == 'image beyond the flash' and st['size'] == 5 << 30
              and holds(st, b''), '%s %s' % (code, st))

        # what a piece must be: the next one of the write that is under
        # way. That write has put its first sector into the flash, and
        # waits with a third of its second.
        data, crc = image()
        code = piece(data[:PART], 0, len(data))
        mid = status()
        check('the first piece: 204, and the job is writing', code == 204
              and mid['state'] == 'writing' and mid['size'] == SIZE
              and holds(mid, data, n=SECTOR), '%s %s' % (code, mid))
        for what, at, n, total, offset in (
                ('one that leaves a gap', PART + 1, SIZE - PART - 1, SIZE, 0),
                ('one that was sent before', THIRD, PART - THIRD, SIZE, 0),
                ('one of an image of another size', PART, SIZE + 1 - PART, SIZE + 1, 0),
                ('the first one again', 0, PART, SIZE, 0),
                ('one for another offset', PART, SIZE - PART, SIZE, SECTOR)):
            code = piece(bytes(n), at, total, offset=offset)
            check('a piece that is %s is 409, and the write goes on' % what,
                  code == 409 and status()['state'] == 'writing', str(code))
        check('a whole image meanwhile is 409, and the write goes on',
              upload(pattern(SIZE)) == 409 and status()['state'] == 'writing')
        code = piece(data[PART:], PART, len(data), auth=False)
        check('the next piece without a login is 401, and the write goes on',
              code == 401 and status()['state'] == 'writing', str(code))
        # A request without a login that is cut in mid-body is the last
        # one that the server lets in: its end must not end the write
        u = Upload(SIZE - PART, auth=False, piece=span(PART, SIZE - PART, SIZE))
        code = u.answer(whole=False)
        u.close()
        time.sleep(1.5)
        check('a request without a login that hangs up between two pieces: the write goes on',
              code == 401 and status()['state'] == 'writing', str(code))
        # A sector of bytes that are no image's: more than the sector that
        # the write waits with still lacks
        out = stranger('PUT', b'\xee' * SECTOR)
        check('a PUT with Upgrade: h2c and no login between two pieces is dropped',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        out = stranger('POST', b'\xee' * SECTOR)
        check('a POST with Upgrade: h2c and no login between two pieces: the write goes on',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        for auth in (False, True):
            out = raw([('POST /nor/write HTTP/1.1\r\nHost: bmc\r\n%sConnection: Upgrade\r\n'
                        'Upgrade: other\r\nContent-Length: %d\r\n\r\n'
                        % ('Authorization: %s\r\n' % AUTH if auth else '', SECTOR)).encode()
                       + b'\xee' * SECTOR])
            check('a POST that asks for another protocol, with %s login, between two pieces: '
                  'the write goes on' % ('the' if auth else 'no'),
                  out.startswith(b'HTTP/1.1 426') and status()['state'] == 'writing',
                  repr(out[:60]))
        # The server joins the paths of two requests when the second
        # follows the body of the first in one segment: /nor and /write
        raw([b'POST /nor HTTP/1.1\r\nHost: bmc\r\nContent-Length: 10\r\n\r\nAAAAA',
             b'AAAAAPOST /write HTTP/1.1\r\nHost: bmc\r\nContent-Length: 4\r\n\r\nBBBB'])
        time.sleep(0.5)
        check('a POST to /nor with "POST /write" behind its body, between two pieces: the '
              'write goes on', status()['state'] == 'writing')
        out = q.cmd('power on')
        check('power on refused between two pieces', 'power on failed (err=-16)' in out,
              out.strip())
        out = q.cmd('mux BootFlash')
        check('the writer holds the mux on the BMC between two pieces',
              'of SoC BMC Off, on BMC for simflash, not routed by hand' in out, out.strip())
        out = q.cmd('mux BootFlash SoC')
        check('the mux is not routed by hand between two pieces, and the write goes on',
              'BootFlash is routed only by the BMC subsystem that holds it' in out
              and status()['state'] == 'writing', out.strip())
        out = q.cmd(MUX_LINES)
        check('the mux lines read 0x6 between two pieces: the BMC has the flash',
              'Read value 0x6' in out, out.strip())
        # While a request that was turned down stays open, the web server
        # answers the next piece itself, and takes it once that one has gone
        held = Upload(SIZE - PART, auth=False, piece=span(PART, SIZE - PART, SIZE))
        code = held.answer(whole=False)
        other = Upload(SIZE - PART, piece=span(PART, SIZE - PART, SIZE))
        mine = other.answer(whole=False)
        other.close()
        lingering()
        held.close()
        time.sleep(1.5)
        check('the next piece while a refused request is open: the 409 of the web server',
              (code, mine) == (401, 409) and status()['state'] == 'writing',
              '%s %s' % (code, mine))
        code = piece(data[PART:], PART, len(data))
        end = wait_state('idle')
        check('and the piece that is the next one ends the write well, with nothing else in it',
              code == 204 and end['result'] == 'ok' and end['crc32'] == crc and holds(end, data),
              '%s %s' % (code, end))

        # a piece that is cut, an abort between two pieces, and a sender
        # of pieces that never comes back
        data, crc = image()
        u = Upload(PART, piece=span(0, PART, SIZE))
        u.send(data[:THIRD])
        wait_state('writing')
        u.close()
        st = wait_state('idle')
        check('a piece whose sender closes: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early' and holds(st, data, n=0), str(st))
        code = piece(data[:PART], 0, len(data))
        q.cmd('nor abort')
        st = wait_state('idle')
        check('nor abort between two pieces: aborted', code == 204 and st['result'] == 'failed'
              and st['error'] == 'aborted' and holds(st, data, n=SECTOR), '%s %s' % (code, st))
        code = piece(data[PART:], PART, len(data))
        check('and the next piece is 409', code == 409 and kept(), str(code))
        data, crc = image()
        code = piece(data[:PART], 0, len(data))
        began = time.time()
        st = wait_state('idle', 80)
        took = time.time() - began
        check('no piece for a minute: upload stalled', code == 204 and st['result'] == 'failed'
              and st['error'] == 'upload stalled' and 55 < took < 70
              and holds(st, data, n=SECTOR), '%.0f s %s' % (took, st))
        out = q.cmd(MUX_LINES)
        check('the mux lines read 0x0 after it: the host has the flash',
              'Read value 0x0' in out, out.strip())
        out = q.cmd('mux BootFlash')
        check('and nobody holds the mux', 'of SoC BMC Off, not routed by hand' in out,
              out.strip())
        out = q.cmd('power on')
        check('power on works after it', 'power on failed' not in out, out.strip())
        out = q.cmd('power state')
        check('and the host is on', 'Host power state: on' in out, out.strip())
        q.cmd('power off')

        # a sender that goes away, and what it leaves in the flash
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:PART])
        st = wait_state('writing', done=SECTOR)
        check('half an image: the job is writing', st['done'] == SECTOR and st['size'] == SIZE
              and holds(st, data, n=SECTOR), str(st))
        u.close()
        st = wait_state('idle')
        check('the sender closes: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early', str(st))
        check('and the flash keeps the sector that was written, and has no more of the image',
              holds(st, data, n=SECTOR), str(st))
        out = q.cmd('nor status')
        check('nor status: where the job stopped', re.search(
            r'last job: failed: upload ended early \(err=-\d+\), after %d of %d bytes, '
            r'stopped at 0x%x' % (SECTOR, SIZE, SECTOR), out), out.strip())
        # The same for an image at an offset inside a sector. Its first
        # sector takes the image's bytes up to the end of that sector, and
        # done counts those.
        data, crc = image()
        first = SECTOR - THIRD
        u = Upload(len(data), query=where(THIRD))
        u.send(data[:SECTOR])
        st = wait_state('writing', done=first)
        check('half an image for an offset inside a sector: done is its bytes in the first '
              'sector', st['done'] == first and holds(st, data, THIRD, n=first), str(st))
        out = q.cmd('nor status')
        check('nor status during a write: how far the job is',
              'simflash: writing, host off' in out
              and 'last job: running, %d of %d bytes, at 0x%x' % (first, SIZE, THIRD) in out,
              out.strip())
        u.close()
        st = wait_state('idle')
        out = q.cmd('nor status')
        check('the sender closes: the flash keeps those bytes, and nor status has where the '
              'job stopped', st['result'] == 'failed' and st['error'] == 'upload ended early'
              and holds(st, data, THIRD, n=first)
              and 'after %d of %d bytes, stopped at 0x%x' % (first, SIZE, SECTOR) in out,
              '%s %s' % (st, out.strip()))
        # A write that ends before its first sector is whole leaves the
        # flash as it was. A first piece of a third of a sector has its
        # 204 while nothing is in the flash yet
        data, crc = image()
        code = piece(data[:THIRD], 0, len(data))
        q.cmd('nor abort')
        st = wait_state('idle')
        check('nor abort after a first piece of a third of a sector: aborted, no sector '
              'written', code == 204 and st['result'] == 'failed' and st['error'] == 'aborted'
              and st['done'] == 0 and holds(st, data, n=0), '%s %s' % (code, st))

        # a sender that goes silent: the HTTP server drops it
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:PART])
        began = time.time()
        wait_state('writing')
        st = wait_state('idle', 40)
        took = time.time() - began
        u.close()
        lingering()
        check('a silent sender is dropped: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early' and took < 35
              and holds(st, data, n=SECTOR), '%.0f s %s' % (took, st))

        # what else is turned down while an image is on its way
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:PART])
        wait_state('writing', done=SECTOR)
        other = Upload(len(data))
        code = other.answer(whole=False)
        other.close()
        lingering()
        check('a second upload meanwhile is 409', code == 409, str(code))
        out = q.cmd('nor probe')
        check('nor probe meanwhile is refused', 'a job is already running' in out, out.strip())
        out = q.cmd('nor hold 5')
        check('nor hold meanwhile is refused', 'a job is already running' in out, out.strip())
        out = q.cmd('power on')
        check('power on refused meanwhile', 'power on failed (err=-16)' in out, out.strip())
        out = q.cmd(MUX_LINES)
        check('the mux lines read 0x6 meanwhile', 'Read value 0x6' in out, out.strip())
        # A power off is not turned down: a job of the flash writer holds
        # no host rail. The job and its lockout go on
        code = req('/redfish/v1/Systems/system/Actions/ComputerSystem.Reset',
                   {'ResetType': 'ForceOff'})[0]
        check('Redfish ForceOff meanwhile is taken: 204, and the write goes on',
              code == 204 and status()['state'] == 'writing', 'got %d' % code)
        code = req('/redfish/v1/Systems/system/Actions/ComputerSystem.Reset',
                   {'ResetType': 'On'})[0]
        check('Redfish On meanwhile is 503', code == 503, 'got %d' % code)
        # A sender with no login must not get bytes into the image, nor
        # end the upload: neither with a body that goes on, nor with one
        # that is whole
        out = stranger('PUT', b'\xee' * SECTOR)
        check('a PUT with Upgrade: h2c and no login meanwhile is taken up and dropped',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        out = stranger('PATCH', b'\xee')
        check('and so is a PATCH whose body is whole',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        # The web server must still keep the upload's place for its client
        other = Upload(len(data), auth=False)
        code = other.answer(whole=False)
        other.close()
        lingering()
        check('a POST with no login after those still gets the 409 of the web server',
              code == 409, str(code))
        check('the write is still there', status()['state'] == 'writing')
        u.send(data[PART:])
        code = u.answer()
        u.close()
        end = wait_state('idle')
        check('and ends well with the rest of its image, and with nothing else in it',
              code == 204 and end['result'] == 'ok' and end['crc32'] == crc and holds(end, data),
              '%s %s' % (code, end))

        # an abort in mid-upload: it is acted on between two sectors, and
        # the flash keeps the sectors that were done
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:PART])
        wait_state('writing', done=SECTOR)
        q.cmd('nor abort')
        st = wait_state('idle')
        check('nor abort in mid-upload: aborted, and the flash keeps the sector that was done',
              st['result'] == 'failed' and st['error'] == 'aborted'
              and holds(st, data, n=SECTOR), str(st))
        u.send(data[PART:])
        code = u.answer()
        u.close()
        check('the rest of that image is answered 500', code == 500 and kept(), str(code))
        # the same with a probe before the rest: the flash has no write of
        # that image any more, and the writer takes none of the rest
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:PART])
        wait_state('writing', done=SECTOR)
        q.cmd('nor abort')
        ok = holds(wait_state('idle'), data, n=SECTOR)
        q.cmd('nor probe')
        wait_state('idle')
        u.send(data[PART:])
        code = u.answer()
        u.close()
        check('the rest of an image after another job is answered 500', ok and code == 500
              and kept(), str(code))
        # and one that comes just before the last of an image: the last
        # sector, whose bytes come with the abort or behind it, stays off
        # the flash
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:-THIRD])
        wait_state('writing', done=2 * SECTOR)
        q.cmd('nor abort')
        u.send(data[-THIRD:])
        code = u.answer()
        u.close()
        st = wait_state('idle')
        check('nor abort before the last bytes of an image: aborted', code in (204, 500)
              and st['result'] == 'failed' and st['error'] == 'aborted', '%s %s' % (code, st))
        check('and the flash has no last sector of that image', holds(st, data, n=2 * SECTOR),
              str(st))
        out = q.cmd(MUX_LINES)
        check('the mux lines read 0x0 after the job', 'Read value 0x0' in out, out.strip())
        out = q.cmd('power on')
        check('power on works after the job', 'power on failed' not in out, out.strip())
        out = q.cmd('power state')
        check('host is on', 'Host power state: on' in out, out.strip())
        u = Upload(len(data))
        code = u.answer(whole=False)
        u.close()
        check('an upload with the host on is 409, and GET /nor says host_off false',
              code == 409 and status()['host_off'] is False, str(code))
        check('and so is the first piece of one', piece(data[:PART], 0, len(data)) == 409)
        q.cmd('power off')

        # the shell
        out = q.cmd('nor abort')
        ok, detail = written(pattern(SIZE))
        check('an abort sent while idle does not hit the next job', ok, detail)
        out = q.cmd('nor probe')
        check('nor probe prints the flash', 'flash: no ID, 4 sectors (0 MiB)' in out,
              out.strip())
        out = q.cmd('nor status')
        check('nor status after a probe', 'last job: probe ok' in out, out.strip())
        st = status()
        check('GET /nor after a probe: ok, size 0', st['result'] == 'ok' and st['size'] == 0,
              str(st))
        check('GET /nor after a probe: no flash ID, as the simulated flash has none',
              st['flash_id'] == '', str(st))
        check('and the flash size', st['flash_size'] == FLASH and kept(), str(st))

        # a hold: the mux at the MCU, the flash left alone
        out = q.cmd('nor hold 30')
        st = wait_state('holding')
        check('nor hold: holding', 'held for 30 s' in out and st['result'] == 'none',
              '%s %s' % (out.strip(), st))
        u = Upload(len(data))
        code = u.answer(whole=False)
        u.close()
        check('an upload while the flash is held is 409', code == 409
              and status()['state'] == 'holding', str(code))
        out = q.cmd('power on')
        check('power on refused while the flash is held', 'power on failed (err=-16)' in out,
              out.strip())
        out = q.cmd(MUX_LINES)
        check('the mux lines read 0x6 while the flash is held', 'Read value 0x6' in out,
              out.strip())
        q.cmd('nor abort')
        st = wait_state('idle')
        check('an aborted hold: failed, aborted', st['result'] == 'failed'
              and st['error'] == 'aborted', str(st))
        q.cmd('nor hold 1')
        st = wait_state('idle')
        out = q.cmd('nor status')
        check('a hold that ran its time: ok', st['result'] == 'ok'
              and 'last job: hold ok' in out, '%s %s' % (st, out.strip()))
        # A hold leaves the flash alone: it reads neither its ID nor its size
        check('GET /nor after a hold: no flash size, no flash ID, and the flash is as it was',
              st['flash_size'] == 0 and st['flash_id'] == '' and kept(), str(st))
        out = q.cmd(MUX_LINES)
        check('the mux lines read 0x0 after the hold', 'Read value 0x0' in out, out.strip())
        # a hold takes 1 to 600 seconds, as a decimal number
        before = status()
        bad = [seconds for seconds in ('0', '601', '-1', 'x')
               if 'nor hold failed: 1 to 600 seconds (err=-22)'
               not in q.cmd('nor hold ' + seconds)]
        check('nor hold with 0, 601, -1 or x is refused, and nothing is started',
              not bad and status() == before, ' '.join(bad))

        # HTTP/2 with frames made here. A client that stays connected must
        # not keep the resource: another client uploads after it.
        data, crc = image()
        h2 = H2()
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('HTTP/2, the body ended by its last frame: 204, and the stream ends',
              code == 204 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc
              and holds(st, data), '%s %s %s' % (code, how, st))
        ok, detail = written(pattern(SIZE))
        check('another client uploads while that one stays connected', ok, detail)
        data, crc = image()
        code, body, early, how = h2.upload(data, 'trailers')
        st = wait_state('idle')
        check('HTTP/2, the body ended by trailers: 204, and the stream ends',
              code == 204 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc
              and holds(st, data), '%s %s %s' % (code, how, st))
        # The answer comes with the last byte that was announced: the
        # server does not look at an empty frame until more follows
        data, crc = image()
        code, body, early, how = h2.upload(data, 'empty')
        st = wait_state('idle')
        check('HTTP/2, the body ended by an empty frame: 204 before that frame is looked at',
              code == 204 and early and st['result'] == 'ok' and st['crc32'] == crc
              and holds(st, data), '%s %s %s %s' % (code, early, how, st))
        h2.close()
        # The flash has the sectors of the body that were whole: two
        data, crc = image()
        h2 = H2()
        code, body, early, how = h2.upload(data, 'data', SIZE + SECTOR)
        st = wait_state('idle')
        check('HTTP/2, a body shorter than its Content-Length: 400, upload ended early',
              code == 400 and st['result'] == 'failed' and st['error'] == 'upload ended early'
              and holds(st, data, n=2 * SECTOR), '%s %s %s' % (code, how, st))
        data, crc = image()
        code, body, early, how = h2.upload(data, 'data', PART)
        st = wait_state('idle')
        check('HTTP/2, a body longer than its Content-Length: 204, and what was announced is '
              'written', code == 204 and st['result'] == 'ok' and st['size'] == PART
              and st['crc32'] == '%08x' % zlib.crc32(data[:PART]) and holds(st, data[:PART]),
              '%s %s %s' % (code, how, st))
        # The server passes trailers on as the headers of a request. They
        # have no login: behind a body that is too short the 401 is the
        # answer, and the write ends. Behind a whole body the server drops
        # the 401 and logs that. The last check of the run counts that line.
        data, crc = image()
        code, body, early, how = h2.upload(data[:PART], 'trailers', len(data))
        st = wait_state('idle')
        check('HTTP/2, trailers behind a body that is too short: 401, and the write ends',
              code == 401 and how == 'ended' and st['result'] == 'failed'
              and st['error'] == 'upload ended early' and holds(st, data, n=SECTOR),
              '%s %s %s' % (code, how, st))
        ok, detail = written(pattern(SIZE))
        check('another client uploads while the connection of that 401 stays open', ok, detail)
        data, crc = image()
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('and so does the next stream of that connection', code == 204 and how == 'ended'
              and st['result'] == 'ok' and st['crc32'] == crc and holds(st, data),
              '%s %s %s' % (code, how, st))
        # Trailers with a login are a request like any other. These
        # announce a piece that no write expects: the server drops the 409,
        # and the image before them is written
        data, crc = image()
        code, body, early, how = h2.upload(
            data, 'trailers', trailers=b'\x0f\x08' + h2.text(AUTH) + b'\x0f\x0d' + h2.text('1')
            + b'\x0f\x0f' + h2.text('bytes 1-1/2'))
        st = wait_state('idle')
        check('HTTP/2, trailers that are a request with the login, behind a whole body: 204, '
              'and the image is written', code == 204 and how == 'ended' and st['result'] == 'ok'
              and st['crc32'] == crc and holds(st, data), '%s %s %s' % (code, how, st))
        h2.close()
        # One stream at a time on a connection, as the project's Kconfig
        # has it: the handler counts on that
        h2 = H2()
        h2.upload(b'', 'none', 1, auth=False)
        code, body, early, how = h2.upload(b'x', 'data', auth=False)
        check('a second HTTP/2 stream beside an open one: the server closes the connection',
              how == 'closed', '%s %s' % (code, how))
        h2.close()
        # Without a login nothing starts, whatever ends the request
        h2 = H2()
        before = status()
        code, body, early, how = h2.upload(bytes(SIZE), 'data', auth=False)
        check('HTTP/2 without a login: 401, the stream ends, nothing is started',
              code == 401 and how == 'ended' and status() == before and kept(),
              '%s %s' % (code, how))
        code, body, early, how = h2.upload(b'', 'headers', SIZE, auth=False)
        check('HTTP/2, a request that ends with its headers, without a login: 401, nothing is '
              'started', code == 401 and how == 'ended' and status() == before and kept(),
              '%s %s' % (code, how))
        # With the login the server answers such a request itself, before
        # it tells the handler of the end, and drops the handler's 400
        code, body, early, how = h2.upload(b'', 'headers', SIZE)
        st = wait_state('idle')
        check('HTTP/2, a request that ends with its headers, with the login: the 200 of the '
              'web server, upload ended early', code == 200 and how == 'ended'
              and st['result'] == 'failed' and st['error'] == 'upload ended early'
              and holds(st, b''), '%s %s %s' % (code, how, st))
        h2.close()
        # While another client uploads, the web server turns an HTTP/2
        # request down itself
        data, crc = image()
        u = Upload(len(data))
        u.send(data[:PART])
        wait_state('writing', done=SECTOR)
        h2 = H2()
        code, body, early, how = h2.upload(b'', 'headers', SIZE, auth=False)
        h2.close()
        lingering()
        check('HTTP/2 without a login while another client uploads: the 409 of the web server, '
              'and the write goes on', code == 409 and status()['state'] == 'writing',
              '%s %s' % (code, how))
        u.send(data[PART:])
        code = u.answer()
        u.close()
        st = wait_state('idle')
        check('and that upload is written', code == 204 and st['result'] == 'ok'
              and st['crc32'] == crc and holds(st, data), '%s %s' % (code, st))
        # A stream that its client resets in mid-image: the server tells
        # nobody. The next request ends that write, and can start its own
        # once the flash is back.
        cut = pattern(SIZE)
        data, crc = image()
        h2 = H2()
        h2.upload(cut[:PART], 'none', len(cut))
        wait_state('writing', done=SECTOR)
        h2.reset()
        time.sleep(0.5)
        other = Upload(len(data))
        code = other.answer(whole=False)
        other.close()
        lingering()
        check('another client behind a reset stream: the 409 of the web server, and the write '
              'still waits', code == 409 and status()['state'] == 'writing', str(code))
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('HTTP/2, an upload after a stream that was reset in mid-image: 409, and that '
              'write ends', code == 409 and st['result'] == 'failed'
              and st['error'] == 'upload ended early' and holds(st, cut, n=SECTOR),
              '%s %s %s' % (code, how, st))
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('and the one after it is written', code == 204 and how == 'ended'
              and st['result'] == 'ok' and st['crc32'] == crc and holds(st, data),
              '%s %s %s' % (code, how, st))
        h2.close()
        # The number of a reset stream used again: a request like any
        # other, which is asked for its login before its body is taken
        # One byte less than a sector first: a single byte taken behind
        # the reset would write that sector
        data, crc = image()
        h2 = H2()
        h2.upload(data[:SECTOR - 1], 'none', len(data))
        wait_state('writing')
        h2.reset()
        h2.stream -= 2
        code, body, early, how = h2.upload(data[SECTOR - 1:], 'data', auth=False)
        st = wait_state('idle')
        check('HTTP/2, the rest of a body on its reset stream, without a login: 401, and '
              'that write ends with nothing written', code == 401 and how == 'ended'
              and st['result'] == 'failed' and st['error'] == 'upload ended early'
              and st['done'] == 0 and holds(st, data, n=0), '%s %s %s' % (code, how, st))
        h2.close()
        # A piece whose stream is reset, then the same piece again on the
        # same connection: the write was given up with the first of the two
        data, crc = image()
        h2 = H2()
        first = h2.upload(data[:PART], 'data', piece=span(0, PART, SIZE))
        h2.upload(b'', 'none', SIZE - PART, piece=span(PART, SIZE - PART, SIZE))
        h2.reset()
        code, body, early, how = h2.upload(data[PART:], 'data',
                                           piece=span(PART, SIZE - PART, SIZE))
        st = wait_state('idle')
        check('HTTP/2, the next piece again behind its reset stream: turned down, upload '
              'ended early', first[0] == 204 and code in (409, 500)
              and st['result'] == 'failed' and st['error'] == 'upload ended early'
              and holds(st, data, n=SECTOR), '%s %s %s' % (first[0], code, st))
        h2.close()
        # an image in pieces, each on a stream of its own
        data, crc = image()
        n = -(-SIZE // 3)
        h2 = H2()
        got = [h2.upload(data[at:at + n], end, piece=span(at, len(data[at:at + n]), SIZE))
               for at, end in ((0, 'data'), (n, 'trailers'), (2 * n, 'data'))]
        h2.close()
        st = wait_state('idle')
        check('HTTP/2, an image in three pieces: 204 each, each stream ended',
              [g[0] for g in got] == [204, 204, 204] and all(g[3] == 'ended' for g in got)
              and st['result'] == 'ok' and st['crc32'] == crc and holds(st, data),
              '%s %s' % ([(g[0], g[3]) for g in got], st))
        # an image for an offset: over HTTP/2 the query comes in ":path"
        data, crc = image()
        h2 = H2()
        code, body, early, how = h2.upload(data, 'data', query=where(THIRD))
        h2.close()
        st = wait_state('idle')
        check('HTTP/2, an image for an offset inside a sector: 204, and the flash has it there',
              code == 204 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc
              and holds(st, data, THIRD), '%s %s %s' % (code, how, st))

        # HTTP/2 and HTTP/1.1 as curl speaks them
        if shutil.which('curl'):
            with tempfile.TemporaryDirectory() as d:
                img = os.path.join(d, 'fw.bin')
                for what, args, offset, want in (
                        ('over HTTP/2', ['--http2-prior-knowledge', '--data-binary', '@' + img],
                         0, '204 2'),
                        ('-T over HTTP/2', ['--http2-prior-knowledge', '-X', 'POST', '-T', img],
                         0, '204 2'),
                        # this image ends with the flash
                        ('over HTTP/2, for an offset',
                         ['--http2-prior-knowledge', '--data-binary', '@' + img], PART, '204 2'),
                        # as docs/nor.md has it, for an offset: -T sends the
                        # file as it is read, where --data-binary reads all
                        # of it first
                        ('-X POST -T over HTTP/1.1, for an offset',
                         ['--http1.1', '-X', 'POST', '-T', img], THIRD, '204 1.1')):
                    data, crc = image()
                    open(img, 'wb').write(data)
                    r = run(['curl', '-sS', '-u', 'admin:testpw'] + args +
                            ['-H', 'Content-Type: application/octet-stream',
                             '-w', '\n%{http_code} %{http_version}',
                             URL + '/nor/write' + where(offset)])
                    st = wait_state('idle')
                    check('curl %s: %s, then ok' % (what, want), r.stdout.endswith('\n' + want)
                          and st['result'] == 'ok' and st['crc32'] == crc
                          and holds(st, data, offset), (r.stdout + r.stderr).strip()[-300:])
                # begun as HTTP/1.1 with a request to go on as HTTP/2: the
                # BMC takes no upload from such a connection
                open(img, 'wb').write(pattern(SIZE))
                before = status()
                r = run(['curl', '-sS', '-u', 'admin:testpw', '--http2', '--data-binary',
                         '@' + img, '-H', 'Content-Type: application/octet-stream',
                         '-w', '\n%{http_code} %{http_version}', URL + '/nor/write'])
                time.sleep(1)
                check('curl with an upgrade to HTTP/2: the 500 of the web server, and nothing '
                      'is started', r.stdout.endswith('\n500 2') and status() == before
                      and kept(), 'rc=%d %s' % (r.returncode, (r.stdout + r.stderr).strip()[-200:]))
                r = run(['curl', '-sS', '--http2-prior-knowledge', '-u', 'admin:wrong',
                         '--data-binary', '@' + img, '-w', '\n%{http_code} %{http_version}',
                         URL + '/nor/write'])
                check('curl over HTTP/2 with a wrong password: 401', r.stdout.endswith('\n401 2')
                      and kept(), (r.stdout + r.stderr).strip()[-300:])
                # An image that curl holds back until the server says 100
                # Continue, which this one never does. curl has the answer
                # at once and then waits for its end, which comes when the
                # BMC drops the silent connection.
                big = os.path.join(d, 'big.img')
                open(big, 'wb').write(bytes(2 * 1024 * 1024))
                for what, user, want in (('a wrong password', 'admin:wrong', 401),
                                         ('more than the flash holds', 'admin:testpw', 500)):
                    room()
                    began = time.time()
                    r = run(['curl', '-sS', '-u', user, '--data-binary', '@' + big,
                             '-w', '\n%{http_code}', URL + '/nor/write'])
                    took = time.time() - began
                    check('curl with 2 MiB and %s: %d' % (what, want),
                          r.stdout.endswith('\n%d' % want) and took < 20,
                          '%.1f s %s' % (took, (r.stdout + r.stderr).strip()[-200:]))
                    wait_state('idle')
                # With -f curl ends at the status line, as docs/nor.md has it
                room()
                began = time.time()
                r = run(['curl', '-sS', '-f', '-u', 'admin:wrong', '-T', big, '-X', 'POST',
                         '-w', '\n%{http_code}', URL + '/nor/write'])
                took = time.time() - began
                check('curl -f with 2 MiB and a wrong password: 401 at once',
                      r.stdout.endswith('\n401') and r.returncode == 22 and took < 5 and kept(),
                      '%.1f s rc=%d %s' % (took, r.returncode, (r.stdout + r.stderr).strip()[-200:]))
                ok, detail = written(pattern(SIZE))
                check('and an upload works after those', ok, detail)
                # Two pieces in one run of curl. Over HTTP/1.1 the web server
                # gives its 204 a chunked coding, and sends the empty chunk a
                # moment behind the headers. curl ends a 204 at its headers.
                # If it then keeps the connection, it takes that chunk for
                # the answer to the second piece and fails. The BMC has both
                # pieces either way, so the check is of what the BMC did.
                data, crc = image()
                n = SIZE // 2
                halves = [os.path.join(d, 'a.img'), os.path.join(d, 'b.img')]
                open(halves[0], 'wb').write(data[:n])
                open(halves[1], 'wb').write(data[n:])
                common = ['-f', '-u', 'admin:testpw', '--http1.1',
                          '-H', 'Content-Type: application/octet-stream', '-w', '%{http_code} ']
                r = run(['curl', '-sS'] + common + ['-H', 'Content-Range: ' + span(0, n, SIZE),
                         '--data-binary', '@' + halves[0], URL + '/nor/write', '--next', '-sS']
                        + common + ['-H', 'Content-Range: ' + span(n, SIZE - n, SIZE),
                                    '--data-binary', '@' + halves[1], URL + '/nor/write'])
                st = wait_state('idle')
                check('curl with two pieces in one run: 204 to the first, both taken, then ok',
                      r.stdout.split()[:1] == ['204'] and st['result'] == 'ok'
                      and st['crc32'] == crc and holds(st, data),
                      (r.stdout + r.stderr).strip()[-300:])
        else:
            print('     (no curl: HTTP as curl speaks it not tried)', flush=True)

        # the client script, as a user runs it
        with tempfile.TemporaryDirectory() as d:
            img = os.path.join(d, 'fw.bin')
            pw = 'testpw'
            pwfile = os.path.join(d, 'pw.txt')
            open(pwfile, 'w').write(pw + '\n')
            # -p and --password-file override the password in the
            # environment. --offset takes a decimal number or a hexadecimal
            # one. Both of these are inside a sector, and the image behind
            # the second ends with the flash
            for env_pw, extra, offset in (
                    (pw, [], 0), (pw, ['--pieces', str(SECTOR)], 0), ('wrong', ['-p', pw], 0),
                    ('wrong', ['--password-file', pwfile], 0),
                    (pw, ['--offset', str(THIRD)], THIRD),
                    (pw, ['--pieces', str(SECTOR), '--offset', '0x%x' % PART], PART)):
                data, crc = image()
                open(img, 'wb').write(data)
                counts = sectors(data, offset)
                r, lines = tool('nor-write.py', env_pw, extra + [URL, img])
                check('nor-write.py %s: ok, on one connection'
                      % ' '.join(extra).replace(pwfile, 'FILE'),
                      r.returncode == 0 and lines[-2:] == [
                          'ok, crc32 %s (%d sectors written, %d unchanged)' % ((crc,) + counts),
                          'connections 1'] and holds(status(), data, offset),
                      ' | '.join(lines[-4:]))
            # The flash holds that image at that offset now
            r, lines = tool('nor-write.py', pw, ['--offset', str(PART), URL, img])
            check('nor-write.py with the image that the flash holds: ok, no sector written',
                  r.returncode == 0 and lines[-2:] == [
                      'ok, crc32 %s (0 sectors written, %d unchanged)' % (crc, sum(counts)),
                      'connections 1'] and holds(status(), data, PART), ' | '.join(lines[-4:]))
            big = os.path.join(d, 'big.img')
            open(big, 'wb').write(bytes(FLASH + 1))
            r, lines = tool('nor-write.py', pw, [URL, big])
            check('nor-write.py with an image larger than the flash',
                  r.returncode == 1 and lines[-1] == 'nor-write: image beyond the flash',
                  ' | '.join(lines[-3:]))
            # The largest offset that the tool takes is the largest that the
            # BMC has
            for what, offset in (('that ends one byte behind the flash', str(PART + 1)),
                                 ('for the largest offset', '0x%x' % ((1 << 64) - 1))):
                r, lines = tool('nor-write.py', pw, ['--offset', offset, URL, img])
                check('nor-write.py with an image %s' % what,
                      r.returncode == 1 and lines[-1] == 'nor-write: image beyond the flash'
                      and kept(), ' | '.join(lines[-3:]))
            q.cmd('power on')
            r, lines = tool('nor-write.py', pw, [URL, img])
            check('nor-write.py with the host on', r.returncode == 1
                  and lines[-1] == 'nor-write: the host is not off', ' | '.join(lines[-3:]))
            q.cmd('power off')
            q.cmd('nor hold 30')
            wait_state('holding')
            r, lines = tool('nor-write.py', pw, [URL, img])
            check('nor-write.py while the flash is held', r.returncode == 1
                  and lines[-1] == 'nor-write: another job has the flash: it is holding',
                  ' | '.join(lines[-3:]))
            q.cmd('nor abort')
            wait_state('idle')
            # The last job failed, with an image of this size. An upload that
            # the web server turns down has started no job: the tool must
            # not give that older job's error.
            u = Upload(len(data))
            u.send(data[:THIRD])
            wait_state('writing')
            u.close()
            wait_state('idle')
            held = Upload(SIZE - PART, auth=False, piece=span(PART, SIZE - PART, SIZE))
            held.answer(whole=False)
            r, lines = tool('nor-write.py', pw, [URL, img])
            held.close()
            lingering()
            check('nor-write.py while another client holds the endpoint, after a failed job',
                  r.returncode == 1 and lines[-1].startswith(
                      'nor-write: the BMC turned the write down with the host off and the flash '
                      'idle') and "the BMC's SD card writer has a job" in lines[-1],
                  ' | '.join(lines[-3:]))
            # While another client is inside a request to /nor, the web
            # server answers every GET /nor itself, with 409. The tool asks
            # again a second later, up to five times. This client goes
            # after two seconds
            data, crc = image()
            open(img, 'wb').write(data)
            counts = sectors(data)
            room()
            other = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
            other.sendall(b'POST /nor HTTP/1.1\r\nHost: bmc\r\nContent-Length: 1\r\n\r\n')
            answer = other.recv(4096)
            timer = threading.Timer(2, other.close)
            timer.start()
            r, lines = tool('nor-write.py', pw, [URL, img])
            # A tool that gave up at once has left that client where it
            # was: it goes now, and the web server needs a moment for that
            timer.cancel()
            other.close()
            lingering()
            for attempt in range(50):
                if req('/nor')[0] != 409:
                    break
                time.sleep(0.2)
            check('nor-write.py while another client is inside a request to /nor: it asks '
                  'again, then ok', answer.startswith(b'HTTP/1.1 405') and r.returncode == 0
                  and lines[-2:-1] == ['ok, crc32 %s (%d sectors written, %d unchanged)'
                                       % ((crc,) + counts)]
                  and holds(status(), data) and lines[-1] != 'connections 1',
                  ' | '.join(lines[-4:]))
            # The tool between two of its requests: gated() stops it there.
            # First before its second piece, while a request that was turned
            # down is open. The web server answers that piece itself, the
            # write still waits for it, and the tool says so. Sent by
            # another sender, the piece then ends the write well.
            data, crc = image()
            open(img, 'wb').write(data)
            held = []

            def refuse(p):
                held.append(Upload(SIZE - SECTOR, auth=False,
                                   piece=span(SECTOR, SIZE - SECTOR, SIZE)))
                held[0].answer(whole=False)

            code, lines = gated(pw, ['--pieces', str(SECTOR), URL, img], 'POST 2', refuse)
            mid = status()
            for u in held:
                u.close()
            lingering()
            time.sleep(1.5)
            check('nor-write.py --pieces, a later piece while a refused request is open: the '
                  'write still waits for the piece', code == 1 and lines[-1].startswith(
                      'nor-write: the BMC did not take the piece at byte %d: another client '
                      'was inside a request to /nor/write' % SECTOR)
                  and mid['state'] == 'writing' and holds(mid, data, n=SECTOR),
                  ' | '.join(lines[-3:]))
            code = piece(data[SECTOR:], SECTOR, len(data))
            end = wait_state('idle')
            check('and that piece from another sender ends the write well', code == 204
                  and end['result'] == 'ok' and end['crc32'] == crc and holds(end, data),
                  '%s %s' % (code, end))
            # A write that fails behind its first sector: the tool says how
            # much of the image the flash holds
            data, crc = image()
            open(img, 'wb').write(data)

            def abort(p):
                q.cmd('nor abort')
                wait_state('idle')

            code, lines = gated(pw, ['--pieces', str(SECTOR), URL, img], 'POST 2', abort)
            check('nor-write.py --pieces, nor abort between two pieces: aborted, and how much '
                  'the flash holds', holds(status(), data, n=SECTOR) and code == 1
                  and lines[-1] == 'nor-write: aborted, after %d of %d bytes: the flash holds '
                  'that much of the image' % (SECTOR, SIZE), ' | '.join(lines[-3:]))
            # Before its first look behind the last byte, with another job
            # on the flash by then: the tool does not wait for that job
            data, crc = image()
            open(img, 'wb').write(data)
            seen = []

            def hold(p):
                seen.append(wait_state('idle'))
                q.cmd('nor hold 30')
                wait_state('holding')

            began = time.time()
            code, lines = gated(pw, [URL, img], 'GET 2', hold)
            took = time.time() - began
            q.cmd('nor abort')
            wait_state('idle')
            check('nor-write.py with a hold behind its write: another job has run, said at '
                  'once', seen[:1] and holds(seen[0], data) and code == 1
                  and lines[-1].startswith(
                      'nor-write: another job has run on the flash since this write')
                  and took < 15, '%.0f s %s' % (took, ' | '.join(lines[-3:])))
            # Ctrl-C there: the BMC has all of the image and finishes the
            # write, as the tool says
            data, crc = image()
            open(img, 'wb').write(data)

            def interrupt(p):
                p.send_signal(signal.SIGINT)
                p.wait(20)

            code, lines = gated(pw, [URL, img], 'GET 2', interrupt)
            end = wait_state('idle')
            out = q.cmd('nor status')
            check('nor-write.py interrupted behind its last byte: the write is finished, and '
                  'nor status says how', end['result'] == 'ok' and end['crc32'] == crc
                  and holds(end, data)
                  and 'last job: ok, %d bytes, crc32 %s' % (SIZE, crc) in out and code == 1
                  and lines[-1].startswith('nor-write: interrupted. ')
                  and 'A write that has all of its data is finished' in lines[-1],
                  ' | '.join(lines[-3:]))
            r, lines = tool('nor-write.py', 'wrong', [URL, img])
            check('nor-write.py with a wrong password', r.returncode == 1
                  and lines[-1] == 'nor-write: wrong password' and kept(), ' | '.join(lines[-3:]))
            r, lines = tool('nor-write.py', None, ['-p', pw, '--password-file', pwfile, URL, img])
            check('nor-write.py with -p and --password-file: an argument error',
                  r.returncode == 2 and 'not allowed with argument' in lines[-1],
                  ' | '.join(lines[-2:]))
            # The tools check their arguments before they ask for the
            # password: these runs have no password, and no terminal to ask on
            r, lines = tool('nor-write.py', None, [URL, os.path.join(d, 'none.img')])
            check('nor-write.py with no such image: an error, no prompt',
                  r.returncode == 1 and lines[-1].startswith('nor-write: [Errno 2]'),
                  ' | '.join(lines[-2:]))
            # An offset that the BMC would turn down, and one that the BMC
            # would take for another: it has 64 bits for an offset
            for what, offset in (('010', '010'), ('2^64', str(1 << 64))):
                r, lines = tool('nor-write.py', None, ['--offset', offset, URL, img])
                check('nor-write.py with --offset %s: an argument error, no prompt' % what,
                      r.returncode == 2 and 'argument --offset: %s: want a decimal number'
                      % offset in lines[-1] and lines[-1].endswith(', below 2^64'),
                      ' | '.join(lines[-2:]))
            for name, hint in (('nor-write.py', ''),
                               ('fw-upload.py', '; an upload path goes in --uri')):
                r, lines = tool(name, None, [URL + '/nor', img])
                check('%s with a path on the BMC: an argument error, no prompt' % name,
                      r.returncode == 2
                      and lines[-1].endswith(': the BMC takes no path' + hint),
                      ' | '.join(lines[-2:]))
            # fw-upload.py has the same client. With /nor/write as its push URI
            # its image is written to the flash, at offset 0. A refusal ends the
            # upload, and no "Uploaded" line comes before it. The file starts
            # with an MCUboot header that fw-upload.py accepts.
            fw = os.path.join(d, 'bmc.bin')
            head = bytes.fromhex('3db8f396000000002000000001000000') + bytes(16)
            data = head + bytes(SIZE - len(head))
            open(fw, 'wb').write(data)
            r, lines = tool('fw-upload.py', pw, ['--uri', '/nor/write', URL, fw])
            st = wait_state('idle')
            check('fw-upload.py with /nor/write as its push URI: taken, on one connection',
                  r.returncode == 0 and lines[-2:] == [
                      'Upload accepted; the BMC will install it on its next reboot.',
                      'connections 1'] and st['result'] == 'ok' and st['size'] == SIZE
                  and holds(st, data), ' | '.join(lines[-3:]))
            open(fw, 'wb').write(head + bytes(2 * 1024 * 1024 - len(head)))
            r, lines = tool('fw-upload.py', 'wrong', ['--uri', '/nor/write', URL, fw])
            check('fw-upload.py with a wrong password: the refusal, and no "Uploaded" line',
                  r.returncode == 1 and lines[-1] == 'upload failed: HTTP 401'
                  and not any(line.startswith('Uploaded') for line in lines) and kept(),
                  ' | '.join(lines[-3:]))

        # A hexdump write goes through the writer's sector code, and GET
        # /nor counts its sectors as it counts an image's: four bytes
        # across two sectors that hold zeroes, twice
        c = 'hexdump write nor 0x%x 4 a1b2c3d4' % (SECTOR - 2)
        want = bytearray(model)
        want[SECTOR - 2:SECTOR + 2] = bytes.fromhex('a1b2c3d4')
        out = q.cmd(c)
        st = status()
        out += q.cmd(c)
        end = status()
        check('hexdump write across two sectors: both are counted as written, the '
              'second time as unchanged, and only the four bytes have changed',
              out.count('nor: wrote 4 bytes at 0x1fe') == 2
              and (st['sectors_written'], st['sectors_unchanged']) == (2, 0)
              and (end['sectors_written'], end['sectors_unchanged']) == (0, 2)
              and flash_is(want),
              '%s %s' % (st, end))

        errs = [line for line in q.text().splitlines()
                if 'FATAL' in line or 'Fault' in line or 'assert' in line.lower()]
        check('no fault on the console', not errs, ' | '.join(errs[:3]))
        # The codes of the writer's calls, as the handler logs them: a piece
        # that is not the next one, data for a write that has ended, and
        # data when another job has had the flash since
        said = [line for line in q.text().splitlines() if 'NOR write:' in line]
        codes = ('of %d for 0x0 refused (err=-22)' % SIZE, 'to come (err=-5)',
                 'to come (err=-27)')
        check('the log has -EINVAL for a piece out of order, -EIO for data after its write '
              'has ended and -EFBIG for data after another job',
              all(any(c in line for line in said) for c in codes),
              ' | '.join(next((line for line in said if c in line), 'no ' + c) for c in codes))
        # and one request of this run had two URLs in a row
        changed = [line for line in said if 'the URL of the request has changed' in line]
        check('the log has the request whose URL changed, once', len(changed) == 1,
              '%d times' % len(changed))
        # The server warns when it drops a second answer to a request. The
        # warning is in the build only if it has the server's log. Four
        # requests of this run get one, all over HTTP/2: the image and the
        # piece that end with trailers, the trailers with a login, and the
        # request with the login that ends with its headers.
        logs = b'Already sent headers' in open(ELF, 'rb').read()
        again = [line for line in q.text().splitlines() if 'Already sent headers' in line]
        check('four requests were answered twice: three with trailers behind a whole body, '
              'one that ended with its headers', logs and len(again) == 4,
              '%d times' % len(again)
              if logs else 'this build cannot say so: make it as boards/qemu_cortex_m3.md has it')
    finally:
        q.p.kill()
        q.p.wait()
        q.dir.cleanup()
        if '-v' in sys.argv:
            print(q.text())
    print('%d failed' % len(fails))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
