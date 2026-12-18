#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_qemu_sd.py [-v] ZEPHYR.ELF

Tests the SD card writer of the firmware itself, on QEMU: its HTTP
endpoints, the upload of an image in one request and in pieces, what
becomes of one that is cut, aborted or turned down, the shell's sd
commands beside an upload, and scripts/sd-write.py.

The image that CI tests has no HTTP server, so this wants a qemu_cortex_m3
image built for it, with the Redfish server over plain HTTP and the admin
password "testpw". boards/qemu_cortex_m3.md has the build line. The card
is that image's RAM disk of four sectors. docs/sd-card.md, "Testing the
card writer", lists this beside the writer's other tests.

It needs qemu-system-arm, and forwards the host's port 8080 to the BMC,
so one run at a time. It tests HTTP/2 with frames of its own, and with
curl installed also as curl speaks it. -v prints the BMC's console at the
end.
"""
import base64
import http.client
import json
import os
import re
import shutil
import socket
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
HTTP = 8080
URL = 'http://127.0.0.1:%d' % HTTP
AUTH = 'Basic ' + base64.b64encode(b'admin:testpw').decode()
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
fails = []
log = []


def check(what, cond, detail=''):
    print('%s %s %s' % ('ok  ' if cond else 'FAIL', what, detail), flush=True)
    if not cond:
        fails.append(what)


class Qemu:
    def __init__(self):
        cmd = ('qemu-system-arm -M lm3s6965evb -nographic -kernel %s -net nic,model=stellaris '
               '-net user,hostfwd=tcp::%d-:80' % (ELF, HTTP)).split()
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, bufsize=0)
        self.buf = ''
        self.lock = threading.Lock()
        threading.Thread(target=self._rd, daemon=True).start()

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
        # Slowly: the shell's receive ring holds 64 characters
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
    code, body = req('/sd')
    assert code == 200, code
    return json.loads(body)


def wait_state(want, timeout=20, done=0):
    """The status once the slot is in the state want, with done bytes written"""
    end = time.time() + timeout
    while True:
        st = status()
        if st['state'] == want and st['done'] >= done:
            return st
        if time.time() > end:
            raise RuntimeError('still %s' % st)
        time.sleep(0.2)


class Upload:
    """One POST /sd/write, its body sent in the parts the caller chooses"""

    def __init__(self, size, auth=True, length=True, piece=False, crowd=False, on=None):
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
        self.c.putrequest('POST', '/sd/write')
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
    """A request to /sd/write that asks to go on as HTTP/2 ("Upgrade:
    h2c"), without a login unless auth: what the BMC sent back before it
    closed or went quiet. The server answers a method that the resource
    does not take itself, and hands the body on to the resource all the
    same."""
    room()
    s = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
    out = b''
    try:
        s.sendall(('%s /sd/write HTTP/1.1\r\nHost: bmc\r\n'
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


def post(n, more=''):
    """The headers of a POST /sd/write of n bytes with the login"""
    return ('POST /sd/write HTTP/1.1\r\nHost: bmc\r\nAuthorization: %s\r\n'
            'Content-Length: %d\r\n%s\r\n' % (AUTH, n, more)).encode()


def upload(data):
    """A whole image in one request: the HTTP status"""
    u = Upload(len(data))
    try:
        u.send(data)
        return u.answer()
    finally:
        u.close()


def piece(data, at, total, on=None, auth=True, keep=False):
    """One request with the bytes of an image of total bytes that begin at
    at, on the connection on or on one of its own: the HTTP status. keep:
    the connection is not closed, and is returned as well."""
    u = Upload(len(data), auth, on=on, piece='bytes %d-%d/%d' % (at, at + len(data) - 1, total))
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


def pieces(data, n, one=True):
    """An image in requests of n bytes, on one connection or on one each:
    the HTTP status of each"""
    codes = []
    on = None
    for at in range(0, len(data), n):
        if one:
            code, on = piece(data[at:at + n], at, len(data), on, keep=True)
        else:
            code = piece(data[at:at + n], at, len(data))
        codes.append(code)
        if code != 204:
            break
    if on is not None:
        on.close()
    return codes


def written(data):
    """Upload data and wait for the job: was it written as it was sent"""
    code = upload(data)
    end = wait_state('idle')
    return (code == 204 and end['result'] == 'ok'
            and end['crc32'] == '%08x' % zlib.crc32(data) and end['size'] == len(data)
            and end['done'] == len(data)), '%s %s' % (code, end)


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

    def upload(self, data, end, length=None, piece=False, auth=True, trailers=None):
        """POST /sd/write on the next stream. end says what ends the body:
        its last 'data' frame, an 'empty' frame of its own, as some clients
        send it, 'trailers', 'headers': the request ends with its headers
        and brings no body, or 'none': the stream stays open, and no
        answer is waited for. length: a Content-Length that is not the
        body's. piece: the value of a Content-Range, for one piece of an
        image. auth=False: without the login. trailers: their header
        block, where it is not the one field that says nothing. Returns
        the HTTP status, the body, whether both came before anything
        followed the last frame, and what became of the stream: 'ended',
        'open', or 'closed' with the connection."""
        self.stream += 2
        # HPACK without its table and without Huffman: indexed fields and
        # literals with an indexed name
        head = (b'\x83\x86' + b'\x04' + self.text('/sd/write') + b'\x01'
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


# Runs a tool and prints how many connections it made
COUNTED = '''
import runpy, sys
sys.dont_write_bytecode = True
sys.path.insert(0, %r)
import bmc_upload
made = []
connect = bmc_upload.Bmc.connect
def counted(self):
    made.append(1)
    return connect(self)
bmc_upload.Bmc.connect = counted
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


def main():
    q = Qemu()
    try:
        q.wait(r'Address: ')
        q.p.stdin.write('\n')
        q.p.stdin.flush()
        q.wait(r'uart:~\$')
        time.sleep(1)
        data = bytes((i * 7 + 3) & 0xff for i in range(1500))
        crc = '%08x' % zlib.crc32(data)

        check('GET /sd without a login is 401', req('/sd', auth=False)[0] == 401)
        st = status()
        keys = ['slot', 'state', 'stalled', 'host_off', 'size', 'done', 'card_size',
                'result', 'error', 'crc32', 'card_detect', 'boot_signature']
        check('GET /sd has every key and no other', sorted(st) == sorted(keys), str(st))
        check('idle, none, the host off', st['state'] == 'idle' and st['result'] == 'none'
              and st['host_off'] is True, str(st))

        # a request that is turned down: answered before its body is sent
        for what, kw, want in (
                ('no login', dict(auth=False), 401),
                ('no Content-Length', dict(length=False), 411),
                ('a Content-Range that the server has no room to keep',
                 dict(piece='bytes 0-1499/3000', crowd=True), 400),
                ('a Content-Range that is too long for the server to keep',
                 dict(piece='long'), 400),
                ('a Content-Range that is not one', dict(piece='bytes 0-1499'), 416),
                ('a Content-Range in another unit', dict(piece='octets 0-1499/3000'), 416),
                ('a Content-Range with a sign', dict(piece='bytes -1/3000'), 416),
                ('a Content-Range that ends before it begins',
                 dict(piece='bytes 1499-0/3000'), 416),
                ('a Content-Range beyond its total', dict(piece='bytes 0-1499/1499'), 416),
                ('a Content-Range of another length than the body',
                 dict(piece='bytes 0-1498/3000'), 400),
                ('a piece that is not the first, and no write under way',
                 dict(piece='bytes 1500-2999/3000'), 409)):
            u = Upload(len(data), **kw)
            code = u.answer(whole=False)
            u.close()
            check('POST /sd/write with %s is %d, before any of the body' % (what, want),
                  code == want, str(code))
        check('POST /sd/write with no body is 411', upload(b'') == 411)
        check('GET /sd/write is 405', req('/sd/write')[0] == 405)
        st = status()
        check('nothing was started by those', st['state'] == 'idle' and st['result'] == 'none'
              and st['size'] == 0, str(st))
        # The BMC takes no upload from a connection that asks to go on
        # from HTTP/1.1 as HTTP/2, with the login or without
        for auth in (False, True):
            out = stranger('POST', data, auth=auth)
            st = status()
            check('a POST with Upgrade: h2c and %s login: the connection is closed, nothing '
                  'is started' % ('the' if auth else 'no'), out.startswith(b'HTTP/1.1 101')
                  and st['state'] == 'idle' and st['result'] == 'none', '%r %s' % (out[:40], st))
        # nor one that asks for a protocol the server does not have: the
        # server answers 426 and still hands the request on. The image is
        # sent backwards: no other check writes these bytes, so a job
        # would show in GET /sd wherever this check stands
        before = status()
        out = raw([post(len(data), 'Connection: Upgrade\r\nUpgrade: other\r\n')
                   + data[::-1]])
        time.sleep(1)
        check('a POST that asks for another protocol, with the login: the 426 of the web '
              'server, nothing is started', out.startswith(b'HTTP/1.1 426')
              and status() == before, '%r %s' % (out[:40], status()))
        for path in ('/sd/probe', '/sd/hold', '/sd/abort'):
            code = req(path, {})[0]
            check('POST %s is 404' % path, code == 404, 'got %d' % code)

        # a request that is turned down and sends its body all the same:
        # the BMC drops the body and ends the answer, and the connection
        # is good for the next request
        u = Upload(len(data), piece='bytes 1500-2999/3000')
        u.send(data)
        code = u.answer()
        c = u.c
        c.request('POST', '/sd/write', body=data, headers={'Authorization': AUTH})
        r = c.getresponse()
        r.read()
        u.close()
        end = wait_state('idle')
        check('a 409 whose body comes all the same, then an image on the same connection',
              (code, r.status) == (409, 204) and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s %s' % (code, r.status, end))

        # a header that the server dropped does no harm where the request
        # still has its Content-Range
        u = Upload(len(data), piece='bytes 0-1499/1500', crowd='after')
        u.send(data)
        code = u.answer()
        u.close()
        end = wait_state('idle')
        check('a request that keeps its Content-Range and loses another header is taken',
              code == 204 and end['result'] == 'ok' and end['crc32'] == crc, '%s %s' % (code, end))

        # the same for a request without a login
        u = Upload(len(data), auth=False)
        u.send(data)
        code = u.answer()
        c = u.c
        c.request('POST', '/sd/write', body=data, headers={'Authorization': AUTH})
        r = c.getresponse()
        r.read()
        u.close()
        end = wait_state('idle')
        check('a 401 whose body comes all the same, then an image on the same connection',
              (code, r.status) == (401, 204) and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s %s' % (code, r.status, end))

        # too large: the job starts, and the card's size turns it down
        u = Upload(5000)
        u.send(bytes(700))
        code = u.answer(whole=False)
        u.close()
        st = wait_state('idle')
        check('5000 bytes: 500 once the card is known, image larger than card',
              code == 500 and st['result'] == 'failed' and st['error'] == 'image larger than card'
              and st['card_size'] == 2048, '%s %s' % (code, st))

        # a Content-Length that needs more than 32 bits
        u = Upload(5 << 30)
        u.send(bytes(700))
        code = u.answer(whole=False)
        u.close()
        st = wait_state('idle')
        check('5 GiB in one request: 500, and GET /sd has its size', code == 500
              and st['error'] == 'image larger than card' and st['size'] == 5 << 30,
              '%s %s' % (code, st))

        # a good write
        code = upload(data)
        mid = status()
        check('1500 bytes: 204, and the job is still at work or done', code == 204
              and mid['state'] in ('writing', 'verifying', 'idle') and mid['size'] == 1500,
              '%s %s' % (code, mid))
        st = wait_state('idle')
        check('then idle and ok, with the CRC-32', st['result'] == 'ok' and st['crc32'] == crc
              and st['size'] == 1500 and st['done'] == 1500 and st['card_size'] == 2048
              and st['error'] == '', str(st))
        out = q.cmd('sd status')
        check('sd status: last job ok', 'last job: ok, 1500 bytes, crc32 %s' % crc in out, out.strip())
        check('sd status: card line', 'card: 4 sectors (0 MiB)' in out, out.strip())

        # the padding of the last sector and the edges of the BMC's buffer,
        # which is two sectors in this image
        bad = []
        for n in (1, 511, 512, 513, 1023, 1024, 1025, 2047, 2048):
            ok, detail = written(bytes((i * 13 + n) & 0xff for i in range(n)))
            if not ok:
                bad.append('%d: %s' % (n, detail))
        check('images of 1 to 2048 bytes are written and read back', not bad, ' | '.join(bad))

        # in small parts, and two images on one connection
        u = Upload(len(data))
        for off in range(0, len(data), 100):
            u.send(data[off:off + 100])
            time.sleep(0.01)
        code = u.answer()
        st = wait_state('idle')
        check('an image sent 100 bytes at a time', code == 204 and st['result'] == 'ok'
              and st['crc32'] == crc, '%s %s' % (code, st))
        c = u.c
        c.request('POST', '/sd/write', body=data, headers={'Authorization': AUTH})
        r = c.getresponse()
        r.read()
        u.close()
        st = wait_state('idle')
        check('a second image on the same connection', r.status == 204 and st['result'] == 'ok'
              and st['crc32'] == crc, '%s %s' % (r.status, st))

        # bytes behind the body in the same segment are not the image's
        out = raw([post(len(data)) + data[:1200], data[1200:] + b'\r\n'])
        end = wait_state('idle')
        check('an image with a line end behind it in the same segment: 204, only the image '
              'is written', out.startswith(b'HTTP/1.1 204') and end['result'] == 'ok'
              and end['crc32'] == crc and end['size'] == len(data), '%r %s' % (out[:40], end))
        # A letter behind the body starts another request for the server,
        # which then never hands over the end of the body: that write
        # must not stay, nor take what the connection sends next
        out = raw([post(len(data)) + data[:1200], data[1200:] + b'G',
                   b'ET /sd HTTP/1.1\r\nHost: bmc\r\n\r\n'], wait=12)
        end = wait_state('idle', timeout=70)
        check('an image with a letter behind it in the same segment: written whole, or failed',
              end['result'] == 'ok' and end['crc32'] == crc or end['result'] == 'failed',
              '%r %s' % (out[:60], end))
        ok, detail = written(data)
        check('and an upload works after it', ok, detail)

        # an image in pieces, each a request with a Content-Range
        codes = pieces(data, 500)
        end = wait_state('idle')
        check('an image in three pieces on one connection: 204 each', codes == [204, 204, 204]
              and end['result'] == 'ok' and end['crc32'] == crc and end['done'] == 1500,
              '%s %s' % (codes, end))
        codes = pieces(data, 512, one=False)
        end = wait_state('idle')
        check('in pieces of a sector, each on a connection of its own',
              codes == [204, 204, 204] and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s' % (codes, end))
        codes = pieces(data, 97)
        end = wait_state('idle')
        check('in pieces of 97 bytes', codes == [204] * 16 and end['result'] == 'ok'
              and end['crc32'] == crc, '%s %s' % (codes, end))
        code = piece(bytes(700), 0, 5000)
        st = wait_state('idle')
        check('the first piece of 5000 bytes: 500, image larger than card', code == 500
              and st['error'] == 'image larger than card', '%s %s' % (code, st))
        # a total that needs more than 32 bits
        code = piece(bytes(700), 0, 5 << 30)
        st = wait_state('idle')
        check('the first piece of 5 GiB: 500, and GET /sd has its size', code == 500
              and st['error'] == 'image larger than card' and st['size'] == 5 << 30,
              '%s %s' % (code, st))

        # what a piece must be: the next one of the write that is under way
        code = piece(data[:700], 0, len(data))
        mid = status()
        check('the first piece: 204, and the job is writing', code == 204
              and mid['state'] == 'writing' and mid['size'] == 1500, '%s %s' % (code, mid))
        for what, at, n, total in (('one that leaves a gap', 800, 700, 1500),
                                   ('one that was sent before', 100, 600, 1500),
                                   ('one of an image of another size', 700, 801, 1501),
                                   ('the first one again', 0, 700, 1500)):
            code = piece(bytes(n), at, total)
            check('a piece that is %s is 409, and the write goes on' % what,
                  code == 409 and status()['state'] == 'writing', str(code))
        check('a whole image meanwhile is 409, and the write goes on',
              upload(data) == 409 and status()['state'] == 'writing')
        code = piece(data[700:], 700, len(data), auth=False)
        check('the next piece without a login is 401, and the write goes on',
              code == 401 and status()['state'] == 'writing', str(code))
        # A request without a login that is cut in mid-body is the last
        # one that the server lets in: its end must not end the write
        u = Upload(800, auth=False, piece='bytes 700-1499/1500')
        code = u.answer(whole=False)
        u.close()
        time.sleep(1.5)
        check('a request without a login that hangs up between two pieces: the write goes on',
              code == 401 and status()['state'] == 'writing', str(code))
        out = stranger('PUT', b'\xee' * 400)
        check('a PUT with Upgrade: h2c and no login between two pieces is dropped',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        out = stranger('POST', b'\xee' * 400)
        check('a POST with Upgrade: h2c and no login between two pieces: the write goes on',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        for auth in (False, True):
            out = raw([('POST /sd/write HTTP/1.1\r\nHost: bmc\r\n%sConnection: Upgrade\r\n'
                        'Upgrade: other\r\nContent-Length: 400\r\n\r\n'
                        % ('Authorization: %s\r\n' % AUTH if auth else '')).encode()
                       + b'\xee' * 400])
            check('a POST that asks for another protocol, with %s login, between two pieces: '
                  'the write goes on' % ('the' if auth else 'no'),
                  out.startswith(b'HTTP/1.1 426') and status()['state'] == 'writing',
                  repr(out[:60]))
        # The server joins the paths of two requests when the second
        # follows the body of the first in one segment: /sd and /write
        raw([b'POST /sd HTTP/1.1\r\nHost: bmc\r\nContent-Length: 10\r\n\r\nAAAAA',
             b'AAAAAPOST /write HTTP/1.1\r\nHost: bmc\r\nContent-Length: 4\r\n\r\nBBBB'])
        time.sleep(0.5)
        check('a POST to /sd with "POST /write" behind its body, between two pieces: the write '
              'goes on', status()['state'] == 'writing')
        out = q.cmd('power on')
        check('power on refused between two pieces', 'power on failed (err=-16)' in out,
              out.strip())
        # While a request that was turned down stays open, the web server
        # answers the next piece itself, and takes it once that one has gone
        held = Upload(800, auth=False, piece='bytes 700-1499/1500')
        code = held.answer(whole=False)
        other = Upload(800, piece='bytes 700-1499/1500')
        mine = other.answer(whole=False)
        other.close()
        lingering()
        held.close()
        time.sleep(1.5)
        check('the next piece while a refused request is open: the 409 of the web server',
              (code, mine) == (401, 409) and status()['state'] == 'writing',
              '%s %s' % (code, mine))
        code = piece(data[700:], 700, len(data))
        end = wait_state('idle')
        check('and the piece that is the next one ends the write well, with nothing else in it',
              code == 204 and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s' % (code, end))

        # a piece that is cut, an abort between two pieces, and a sender
        # of pieces that never comes back
        u = Upload(700, piece='bytes 0-699/1500')
        u.send(data[:300])
        wait_state('writing')
        u.close()
        st = wait_state('idle')
        check('a piece whose sender closes: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early', str(st))
        code = piece(data[:700], 0, len(data))
        q.cmd('sd abort')
        st = wait_state('idle')
        check('sd abort between two pieces: aborted', code == 204 and st['result'] == 'failed'
              and st['error'] == 'aborted', '%s %s' % (code, st))
        code = piece(data[700:], 700, len(data))
        check('and the next piece is 409', code == 409, str(code))
        code = piece(data[:700], 0, len(data))
        began = time.time()
        st = wait_state('idle', 80)
        took = time.time() - began
        check('no piece for a minute: upload stalled', code == 204 and st['result'] == 'failed'
              and st['error'] == 'upload stalled' and 55 < took < 70, '%.0f s %s' % (took, st))
        out = q.cmd('power on')
        check('power on works after it', 'power on failed' not in out, out.strip())
        out = q.cmd('power state')
        check('and the host is on', 'Host power state: on' in out, out.strip())
        q.cmd('power off')

        # a sender that goes away, and what it leaves on the card
        mbr = bytes(510) + b'\x55\xaa' + bytes(988)
        ok, detail = written(mbr)
        q.cmd('sd probe')
        st = wait_state('idle')
        check('a probe finds 55 AA after an image that ends sector 0 so',
              ok and st['boot_signature'] is True, '%s %s' % (detail, st))
        u = Upload(len(mbr))
        u.send(mbr[:1100])
        st = wait_state('writing', done=1024)
        check('half an image: the job is writing', st['done'] == 1024 and st['size'] == 1500, str(st))
        u.close()
        st = wait_state('idle')
        check('the sender closes: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early', str(st))
        q.cmd('sd probe')
        st = wait_state('idle')
        check('and sector 0 is left zeroed', st['result'] == 'ok'
              and st['boot_signature'] is False, str(st))
        # A write that ends before its first chunk is written leaves the
        # card as it was. A chunk is 1024 bytes in this image, so a first
        # piece of 512 has its 204 while nothing is on the card yet
        ok, detail = written(mbr)
        code = piece(data[:512], 0, len(data))
        q.cmd('sd abort')
        st = wait_state('idle')
        check('sd abort after a first piece of half a chunk: aborted, no chunk written',
              ok and code == 204 and st['result'] == 'failed' and st['error'] == 'aborted'
              and st['done'] == 0, '%s %s %s' % (detail, code, st))
        q.cmd('sd probe')
        st = wait_state('idle')
        check('and sector 0 still ends in 55 AA', st['result'] == 'ok'
              and st['boot_signature'] is True, str(st))

        # a sender that goes silent: the HTTP server drops it
        u = Upload(len(data))
        u.send(data[:700])
        began = time.time()
        wait_state('writing')
        st = wait_state('idle', 40)
        took = time.time() - began
        u.close()
        lingering()
        check('a silent sender is dropped: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early' and took < 35, '%.0f s %s' % (took, st))

        # what else is turned down while an image is on its way
        u = Upload(len(data))
        u.send(data[:700])
        wait_state('writing')
        other = Upload(len(data))
        code = other.answer(whole=False)
        other.close()
        lingering()
        check('a second upload meanwhile is 409', code == 409, str(code))
        out = q.cmd('sd probe')
        check('sd probe meanwhile is refused', 'a job is already running' in out, out.strip())
        out = q.cmd('sd hold 5')
        check('sd hold meanwhile is refused', 'a job is already running' in out, out.strip())
        out = q.cmd('power on')
        check('power on refused meanwhile', 'power on failed (err=-16)' in out, out.strip())
        code = req('/redfish/v1/Systems/system/Actions/ComputerSystem.Reset',
                   {'ResetType': 'ForceOff'})[0]
        check('Redfish ForceOff meanwhile is 503', code == 503, 'got %d' % code)
        code = req('/redfish/v1/Systems/system/Actions/ComputerSystem.Reset',
                   {'ResetType': 'On'})[0]
        check('Redfish On meanwhile is 503', code == 503, 'got %d' % code)
        # A sender with no login must not get bytes into the image, nor
        # end the upload: neither with a body that goes on, nor with one
        # that is whole
        out = stranger('PUT', b'\xee' * 400)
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
        u.send(data[700:])
        code = u.answer()
        u.close()
        end = wait_state('idle')
        check('and ends well with the rest of its image, and with nothing else in it',
              code == 204 and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s' % (code, end))

        # an abort in mid-upload
        u = Upload(len(data))
        u.send(data[:700])
        wait_state('writing')
        q.cmd('sd abort')
        st = wait_state('idle')
        check('sd abort in mid-upload: aborted', st['result'] == 'failed'
              and st['error'] == 'aborted', str(st))
        u.send(data[700:])
        code = u.answer()
        u.close()
        check('the rest of that image is answered 500', code == 500, str(code))
        # the same with a probe before the rest: the slot has no write of
        # that image any more, and the writer takes none of the rest
        u = Upload(len(data))
        u.send(data[:700])
        wait_state('writing')
        q.cmd('sd abort')
        wait_state('idle')
        q.cmd('sd probe')
        wait_state('idle')
        u.send(data[700:])
        code = u.answer()
        u.close()
        check('the rest of an image after another job is answered 500', code == 500, str(code))
        # and one that comes just before the last of an image: sector 0,
        # which is written last, stays off the card
        u = Upload(len(mbr))
        u.send(mbr[:1400])
        wait_state('writing', done=1024)
        q.cmd('sd abort')
        u.send(mbr[1400:])
        code = u.answer()
        u.close()
        st = wait_state('idle')
        check('sd abort before the last bytes of an image: aborted', code in (204, 500)
              and st['result'] == 'failed' and st['error'] == 'aborted', '%s %s' % (code, st))
        q.cmd('sd probe')
        st = wait_state('idle')
        check('and the card has no sector 0 of that image', st['result'] == 'ok'
              and st['boot_signature'] is False, str(st))
        out = q.cmd('power on')
        check('power on works after the job', 'power on failed' not in out, out.strip())
        out = q.cmd('power state')
        check('host is on', 'Host power state: on' in out, out.strip())
        u = Upload(len(data))
        code = u.answer(whole=False)
        u.close()
        check('an upload with the host on is 409, and GET /sd says host_off false',
              code == 409 and status()['host_off'] is False, str(code))
        check('and so is the first piece of one', piece(data[:700], 0, len(data)) == 409)
        q.cmd('power off')

        # the shell
        out = q.cmd('sd abort')
        ok, detail = written(data)
        check('an abort sent while idle does not hit the next job', ok, detail)
        out = q.cmd('sd probe')
        check('sd probe prints the card', 'card: 4 sectors (0 MiB)' in out, out.strip())
        out = q.cmd('sd status')
        check('sd status after a probe', 'last job: probe ok' in out, out.strip())
        st = status()
        check('GET /sd after a probe: ok, size 0', st['result'] == 'ok' and st['size'] == 0, str(st))
        check('GET /sd after a probe: no card detect, no 55 AA',
              st['card_detect'] == '' and st['boot_signature'] is False, str(st))
        check('and the card size', st['card_size'] == 2048, str(st))

        # a hold: the slot powered and at the MCU, the card left alone
        out = q.cmd('sd hold 30')
        st = wait_state('holding')
        check('sd hold: holding', 'held for 30 s' in out and st['result'] == 'none',
              '%s %s' % (out.strip(), st))
        u = Upload(len(data))
        code = u.answer(whole=False)
        u.close()
        check('an upload while the slot is held is 409', code == 409
              and status()['state'] == 'holding', str(code))
        out = q.cmd('power on')
        check('power on refused while the slot is held', 'power on failed (err=-16)' in out,
              out.strip())
        q.cmd('sd abort')
        st = wait_state('idle')
        check('an aborted hold: failed, aborted', st['result'] == 'failed'
              and st['error'] == 'aborted', str(st))
        q.cmd('sd hold 1')
        st = wait_state('idle')
        out = q.cmd('sd status')
        check('a hold that ran its time: ok', st['result'] == 'ok'
              and 'last job: hold ok' in out, '%s %s' % (st, out.strip()))

        # the slot's rail: held for every job, and given up after it
        time.sleep(1.5)     # the BMC's log thread prints late
        held = q.text().count('Host rails held up to SLOT_EN, host in reset')
        freed = q.text().count('Host rails released')
        check('the rail was held more than 20 times and released as often',
              held > 20 and held == freed, '%d held, %d released' % (held, freed))

        # HTTP/2 with frames made here. A client that stays connected must
        # not keep the resource: another client uploads after it.
        h2 = H2()
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('HTTP/2, the body ended by its last frame: 204, and the stream ends',
              code == 204 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s %s' % (code, how, st))
        ok, detail = written(data)
        check('another client uploads while that one stays connected', ok, detail)
        code, body, early, how = h2.upload(data, 'trailers')
        st = wait_state('idle')
        check('HTTP/2, the body ended by trailers: 204, and the stream ends',
              code == 204 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s %s' % (code, how, st))
        # The answer comes with the last byte that was announced: the
        # server does not look at an empty frame until more follows
        code, body, early, how = h2.upload(data, 'empty')
        st = wait_state('idle')
        check('HTTP/2, the body ended by an empty frame: 204 before that frame is looked at',
              code == 204 and early and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s %s %s' % (code, early, how, st))
        h2.close()
        h2 = H2()
        code, body, early, how = h2.upload(data, 'data', 2000)
        st = wait_state('idle')
        check('HTTP/2, a body shorter than its Content-Length: 400, upload ended early',
              code == 400 and st['result'] == 'failed' and st['error'] == 'upload ended early',
              '%s %s %s' % (code, how, st))
        code, body, early, how = h2.upload(data, 'data', 1000)
        st = wait_state('idle')
        check('HTTP/2, a body longer than its Content-Length: 204, and what was announced is '
              'written', code == 204 and st['result'] == 'ok' and st['size'] == 1000
              and st['crc32'] == '%08x' % zlib.crc32(data[:1000]), '%s %s %s' % (code, how, st))
        # The server passes trailers on as the headers of a request. They
        # have no login: behind a body that is too short the 401 is the
        # answer, and the write ends. Behind a whole body the server drops
        # the 401 and logs that. The last check of the run counts that line.
        code, body, early, how = h2.upload(data[:700], 'trailers', len(data))
        st = wait_state('idle')
        check('HTTP/2, trailers behind a body that is too short: 401, and the write ends',
              code == 401 and how == 'ended' and st['result'] == 'failed'
              and st['error'] == 'upload ended early', '%s %s %s' % (code, how, st))
        ok, detail = written(data)
        check('another client uploads while the connection of that 401 stays open', ok, detail)
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('and so does the next stream of that connection', code == 204 and how == 'ended'
              and st['result'] == 'ok' and st['crc32'] == crc, '%s %s %s' % (code, how, st))
        # Trailers with a login are a request like any other. These
        # announce a piece that no write expects: the server drops the 409,
        # and the image before them is written
        code, body, early, how = h2.upload(
            data, 'trailers', trailers=b'\x0f\x08' + h2.text(AUTH) + b'\x0f\x0d' + h2.text('1')
            + b'\x0f\x0f' + h2.text('bytes 1-1/2'))
        st = wait_state('idle')
        check('HTTP/2, trailers that are a request with the login, behind a whole body: 204, '
              'and the image is written', code == 204 and how == 'ended' and st['result'] == 'ok'
              and st['crc32'] == crc, '%s %s %s' % (code, how, st))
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
        code, body, early, how = h2.upload(bytes(1500), 'data', auth=False)
        check('HTTP/2 without a login: 401, the stream ends, nothing is started',
              code == 401 and how == 'ended' and status() == before, '%s %s' % (code, how))
        code, body, early, how = h2.upload(b'', 'headers', 1500, auth=False)
        check('HTTP/2, a request that ends with its headers, without a login: 401, nothing is '
              'started', code == 401 and how == 'ended' and status() == before,
              '%s %s' % (code, how))
        # With the login the server answers such a request itself, before
        # it tells the handler of the end, and drops the handler's 400
        code, body, early, how = h2.upload(b'', 'headers', 1500)
        st = wait_state('idle')
        check('HTTP/2, a request that ends with its headers, with the login: the 200 of the '
              'web server, upload ended early', code == 200 and how == 'ended'
              and st['result'] == 'failed' and st['error'] == 'upload ended early',
              '%s %s %s' % (code, how, st))
        h2.close()
        # While another client uploads, the web server turns an HTTP/2
        # request down itself
        u = Upload(len(data))
        u.send(data[:700])
        wait_state('writing')
        h2 = H2()
        code, body, early, how = h2.upload(b'', 'headers', 1500, auth=False)
        h2.close()
        lingering()
        check('HTTP/2 without a login while another client uploads: the 409 of the web server, '
              'and the write goes on', code == 409 and status()['state'] == 'writing',
              '%s %s' % (code, how))
        u.send(data[700:])
        code = u.answer()
        u.close()
        st = wait_state('idle')
        check('and that upload is written', code == 204 and st['result'] == 'ok'
              and st['crc32'] == crc, '%s %s' % (code, st))
        # A stream that its client resets in mid-image: the server tells
        # nobody. The next request ends that write, and can start its own
        # once the slot is back.
        h2 = H2()
        h2.upload(data[:700], 'none', len(data))
        wait_state('writing')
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
              and st['error'] == 'upload ended early', '%s %s %s' % (code, how, st))
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('and the one after it is written', code == 204 and how == 'ended'
              and st['result'] == 'ok' and st['crc32'] == crc, '%s %s %s' % (code, how, st))
        h2.close()
        # The number of a reset stream used again: a request like any
        # other, which is asked for its login before its body is taken
        # One byte less than a chunk first: a single byte taken behind
        # the reset would write that chunk
        h2 = H2()
        h2.upload(data[:1023], 'none', len(data))
        wait_state('writing')
        h2.reset()
        h2.stream -= 2
        code, body, early, how = h2.upload(data[1023:], 'data', auth=False)
        st = wait_state('idle')
        check('HTTP/2, the rest of a body on its reset stream, without a login: 401, and '
              'that write ends with nothing written', code == 401 and how == 'ended'
              and st['result'] == 'failed' and st['error'] == 'upload ended early'
              and st['done'] == 0, '%s %s %s' % (code, how, st))
        h2.close()
        # A piece whose stream is reset, then the same piece again on the
        # same connection: the write was given up with the first of the two
        h2 = H2()
        first = h2.upload(data[:700], 'data', piece='bytes 0-699/1500')
        h2.upload(b'', 'none', 800, piece='bytes 700-1499/1500')
        h2.reset()
        code, body, early, how = h2.upload(data[700:], 'data', piece='bytes 700-1499/1500')
        st = wait_state('idle')
        check('HTTP/2, the next piece again behind its reset stream: turned down, upload '
              'ended early', first[0] == 204 and code in (409, 500)
              and st['result'] == 'failed' and st['error'] == 'upload ended early',
              '%s %s %s' % (first[0], code, st))
        h2.close()
        # an image in pieces, each on a stream of its own
        h2 = H2()
        got = [h2.upload(data[at:at + 500], end, piece='bytes %d-%d/1500' % (at, at + 499))
               for at, end in ((0, 'data'), (500, 'trailers'), (1000, 'data'))]
        h2.close()
        st = wait_state('idle')
        check('HTTP/2, an image in three pieces: 204 each, each stream ended',
              [g[0] for g in got] == [204, 204, 204] and all(g[3] == 'ended' for g in got)
              and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s' % ([(g[0], g[3]) for g in got], st))

        # HTTP/2 and HTTP/1.1 as curl speaks them
        if shutil.which('curl'):
            with tempfile.TemporaryDirectory() as d:
                img = os.path.join(d, 'os.img')
                open(img, 'wb').write(data)
                for what, args, want in (
                        ('over HTTP/2', ['--http2-prior-knowledge', '--data-binary', '@' + img],
                         '204 2'),
                        ('-T over HTTP/2', ['--http2-prior-knowledge', '-X', 'POST', '-T', img],
                         '204 2'),
                        # as docs/sd-card.md has it: -T sends the file as it
                        # is read, where --data-binary reads all of it first
                        ('-X POST -T over HTTP/1.1', ['--http1.1', '-X', 'POST', '-T', img],
                         '204 1.1')):
                    r = run(['curl', '-sS', '-u', 'admin:testpw'] + args +
                            ['-H', 'Content-Type: application/octet-stream',
                             '-w', '\n%{http_code} %{http_version}', URL + '/sd/write'])
                    st = wait_state('idle')
                    check('curl %s: %s, then ok' % (what, want), r.stdout.endswith('\n' + want)
                          and st['result'] == 'ok' and st['crc32'] == crc,
                          (r.stdout + r.stderr).strip()[-300:])
                # begun as HTTP/1.1 with a request to go on as HTTP/2: the
                # BMC takes no upload from such a connection
                before = status()
                r = run(['curl', '-sS', '-u', 'admin:testpw', '--http2', '--data-binary',
                         '@' + img, '-H', 'Content-Type: application/octet-stream',
                         '-w', '\n%{http_code} %{http_version}', URL + '/sd/write'])
                time.sleep(1)
                check('curl with an upgrade to HTTP/2: the 500 of the web server, and nothing '
                      'is started', r.stdout.endswith('\n500 2') and status() == before,
                      'rc=%d %s' % (r.returncode, (r.stdout + r.stderr).strip()[-200:]))
                r = run(['curl', '-sS', '--http2-prior-knowledge', '-u', 'admin:wrong',
                         '--data-binary', '@' + img, '-w', '\n%{http_code} %{http_version}',
                         URL + '/sd/write'])
                check('curl over HTTP/2 with a wrong password: 401', r.stdout.endswith('\n401 2'),
                      (r.stdout + r.stderr).strip()[-300:])
                # An image that curl holds back until the server says 100
                # Continue, which this one never does. curl has the answer
                # at once and then waits for its end, which comes when the
                # BMC drops the silent connection.
                big = os.path.join(d, 'big.img')
                open(big, 'wb').write(bytes(2 * 1024 * 1024))
                for what, user, want in (('a wrong password', 'admin:wrong', 401),
                                         ('more than the card holds', 'admin:testpw', 500)):
                    room()
                    began = time.time()
                    r = run(['curl', '-sS', '-u', user, '--data-binary', '@' + big,
                             '-w', '\n%{http_code}', URL + '/sd/write'])
                    took = time.time() - began
                    check('curl with 2 MiB and %s: %d' % (what, want),
                          r.stdout.endswith('\n%d' % want) and took < 20,
                          '%.1f s %s' % (took, (r.stdout + r.stderr).strip()[-200:]))
                    wait_state('idle')
                # With -f curl ends at the status line, as docs/sd-card.md has it
                room()
                began = time.time()
                r = run(['curl', '-sS', '-f', '-u', 'admin:wrong', '-T', big, '-X', 'POST',
                         '-w', '\n%{http_code}', URL + '/sd/write'])
                took = time.time() - began
                check('curl -f with 2 MiB and a wrong password: 401 at once',
                      r.stdout.endswith('\n401') and r.returncode == 22 and took < 5,
                      '%.1f s rc=%d %s' % (took, r.returncode, (r.stdout + r.stderr).strip()[-200:]))
                ok, detail = written(data)
                check('and an upload works after those', ok, detail)
                # Two pieces in one run of curl. Over HTTP/1.1 the web server
                # gives its 204 a chunked coding, and sends the empty chunk a
                # moment behind the headers. curl ends a 204 at its headers.
                # If it then keeps the connection, it takes that chunk for
                # the answer to the second piece and fails. The BMC has both
                # pieces either way, so the check is of what the BMC did.
                halves = [os.path.join(d, 'a.img'), os.path.join(d, 'b.img')]
                open(halves[0], 'wb').write(data[:750])
                open(halves[1], 'wb').write(data[750:])
                common = ['-f', '-u', 'admin:testpw', '--http1.1',
                          '-H', 'Content-Type: application/octet-stream', '-w', '%{http_code} ']
                r = run(['curl', '-sS'] + common + ['-H', 'Content-Range: bytes 0-749/1500',
                         '--data-binary', '@' + halves[0], URL + '/sd/write', '--next', '-sS']
                        + common + ['-H', 'Content-Range: bytes 750-1499/1500',
                                    '--data-binary', '@' + halves[1], URL + '/sd/write'])
                st = wait_state('idle')
                check('curl with two pieces in one run: 204 to the first, both taken, then ok',
                      r.stdout.split()[:1] == ['204'] and st['result'] == 'ok'
                      and st['crc32'] == crc, (r.stdout + r.stderr).strip()[-300:])
        else:
            print('     (no curl: HTTP as curl speaks it not tried)', flush=True)

        # the client script, as a user runs it
        with tempfile.TemporaryDirectory() as d:
            img = os.path.join(d, 'os.img')
            pw = 'testpw'
            open(img, 'wb').write(data)
            pwfile = os.path.join(d, 'pw.txt')
            open(pwfile, 'w').write(pw + '\n')
            # -p and --password-file override the password in the environment
            for env_pw, extra in ((pw, []), (pw, ['--pieces', '512']), ('wrong', ['-p', pw]),
                                  ('wrong', ['--password-file', pwfile])):
                r, lines = tool('sd-write.py', env_pw, extra + [URL, img])
                check('sd-write.py %s: ok, on one connection'
                      % ' '.join(extra).replace(pwfile, 'FILE'),
                      r.returncode == 0 and lines[-2:] == ['ok, crc32 %s' % crc, 'connections 1'],
                      ' | '.join(lines[-4:]))
            big = os.path.join(d, 'big.img')
            open(big, 'wb').write(bytes(5000))
            r, lines = tool('sd-write.py', pw, [URL, big])
            check('sd-write.py with an image larger than the card',
                  r.returncode == 1 and lines[-1] == 'sd-write: image larger than card',
                  ' | '.join(lines[-3:]))
            q.cmd('power on')
            r, lines = tool('sd-write.py', pw, [URL, img])
            check('sd-write.py with the host on', r.returncode == 1
                  and lines[-1] == 'sd-write: the host is not off', ' | '.join(lines[-3:]))
            q.cmd('power off')
            q.cmd('sd hold 30')
            wait_state('holding')
            r, lines = tool('sd-write.py', pw, [URL, img])
            check('sd-write.py while the slot is held', r.returncode == 1
                  and lines[-1] == 'sd-write: another job has the slot: it is holding',
                  ' | '.join(lines[-3:]))
            q.cmd('sd abort')
            wait_state('idle')
            # The last job failed, with an image of this size. An upload that
            # the web server turns down has started no job: the tool must
            # not give that older job's error.
            u = Upload(len(data))
            u.send(data[:300])
            wait_state('writing')
            u.close()
            wait_state('idle')
            held = Upload(800, auth=False, piece='bytes 700-1499/1500')
            held.answer(whole=False)
            r, lines = tool('sd-write.py', pw, [URL, img])
            held.close()
            lingering()
            check('sd-write.py while another client holds the endpoint, after a failed job',
                  r.returncode == 1 and lines[-1].startswith(
                      'sd-write: the BMC turned the write down with the host off and the slot idle')
                  and "the BMC's boot flash writer has a job" in lines[-1],
                  ' | '.join(lines[-3:]))
            # While another client is inside a request to /sd, the web
            # server answers every GET /sd itself, with 409. The tool asks
            # again a second later, up to five times. This client goes
            # after two seconds
            room()
            other = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
            other.sendall(b'POST /sd HTTP/1.1\r\nHost: bmc\r\nContent-Length: 1\r\n\r\n')
            answer = other.recv(4096)
            timer = threading.Timer(2, other.close)
            timer.start()
            r, lines = tool('sd-write.py', pw, [URL, img])
            # A tool that gave up at once has left that client where it
            # was: it goes now, and the web server needs a moment for that
            timer.cancel()
            other.close()
            lingering()
            for attempt in range(50):
                if req('/sd')[0] != 409:
                    break
                time.sleep(0.2)
            check('sd-write.py while another client is inside a request to /sd: it asks again, '
                  'then ok', answer.startswith(b'HTTP/1.1 405') and r.returncode == 0
                  and lines[-2:-1] == ['ok, crc32 %s' % crc] and lines[-1] != 'connections 1',
                  ' | '.join(lines[-4:]))
            r, lines = tool('sd-write.py', 'wrong', [URL, img])
            check('sd-write.py with a wrong password', r.returncode == 1
                  and lines[-1] == 'sd-write: wrong password', ' | '.join(lines[-3:]))
            r, lines = tool('sd-write.py', None, ['-p', pw, '--password-file', pwfile, URL, img])
            check('sd-write.py with -p and --password-file: an argument error',
                  r.returncode == 2 and 'not allowed with argument' in lines[-1],
                  ' | '.join(lines[-2:]))
            # The tools check their arguments before they ask for the
            # password: these runs have no password, and no terminal to ask on
            r, lines = tool('sd-write.py', None, [URL, os.path.join(d, 'none.img')])
            check('sd-write.py with no such image: an error, no prompt',
                  r.returncode == 1 and lines[-1].startswith('sd-write: [Errno 2]'),
                  ' | '.join(lines[-2:]))
            for name, hint in (('sd-write.py', ''),
                               ('fw-upload.py', '; an upload path goes in --uri')):
                r, lines = tool(name, None, [URL + '/sd', img])
                check('%s with a path on the BMC: an argument error, no prompt' % name,
                      r.returncode == 2
                      and lines[-1].endswith(': the BMC takes no path' + hint),
                      ' | '.join(lines[-2:]))
            # fw-upload.py has the same client. With /sd/write as its push URI
            # its image is written as a card image. A refusal ends the upload,
            # and no "Uploaded" line comes before it. The file starts with an
            # MCUboot header that fw-upload.py accepts.
            fw = os.path.join(d, 'fw.bin')
            head = bytes.fromhex('3db8f396000000002000000001000000') + bytes(16)
            open(fw, 'wb').write(head + bytes(1500 - len(head)))
            r, lines = tool('fw-upload.py', pw, ['--uri', '/sd/write', URL, fw])
            st = wait_state('idle')
            check('fw-upload.py with /sd/write as its push URI: taken, on one connection',
                  r.returncode == 0 and lines[-2:] == [
                      'Upload accepted; the BMC will install it on its next reboot.',
                      'connections 1'] and st['result'] == 'ok' and st['size'] == 1500,
                  ' | '.join(lines[-3:]))
            open(fw, 'wb').write(head + bytes(2 * 1024 * 1024 - len(head)))
            r, lines = tool('fw-upload.py', 'wrong', ['--uri', '/sd/write', URL, fw])
            check('fw-upload.py with a wrong password: the refusal, and no "Uploaded" line',
                  r.returncode == 1 and lines[-1] == 'upload failed: HTTP 401'
                  and not any(l.startswith('Uploaded') for l in lines),
                  ' | '.join(lines[-3:]))

        errs = [l for l in q.text().splitlines() if 'FATAL' in l or 'Fault' in l or 'assert' in l.lower()]
        check('no fault on the console', not errs, ' | '.join(errs[:3]))
        # The codes of the writer's calls, as the handler logs them: a piece
        # that is not the next one, data for a write that has ended, and
        # data when another job has had the slot since
        said = [l for l in q.text().splitlines() if 'SD write:' in l]
        codes = ('of 1500 refused (err=-22)', 'to come (err=-5)', 'to come (err=-27)')
        check('the log has -EINVAL for a piece out of order, -EIO for data after its write '
              'has ended and -EFBIG for data after another job',
              all(any(c in l for l in said) for c in codes),
              ' | '.join(next((l for l in said if c in l), 'no ' + c) for c in codes))
        # The server warns when it drops a second answer to a request. The
        # warning is in the build only if it has the server's log. Four
        # requests of this run get one, all over HTTP/2: the image and the
        # piece that end with trailers, the trailers with a login, and the
        # request with the login that ends with its headers.
        logs = b'Already sent headers' in open(ELF, 'rb').read()
        again = [l for l in q.text().splitlines() if 'Already sent headers' in l]
        check('four requests were answered twice: three with trailers behind a whole body, '
              'one that ended with its headers', logs and len(again) == 4,
              '%d times' % len(again)
              if logs else 'this build cannot say so: make it as boards/qemu_cortex_m3.md has it')
    finally:
        q.p.kill()
        if '-v' in sys.argv:
            print(q.text())
    print('%d failed' % len(fails))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
