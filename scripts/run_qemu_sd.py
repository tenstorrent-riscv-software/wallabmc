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
            # A long line is echoed with a line break where the terminal wraps
            flat = t.replace('\n', '')
            if line in flat and t.count('\n') >= 1 + len(line) // 70 and \
               t.rstrip(' ').endswith('uart:~$'):
                log.append('> %s' % t)
                return t
            time.sleep(0.05)
        raise RuntimeError('%r did not finish: %r' % (line, self.text()[start:]))


closed = []


def lingering():
    """The BMC has closed a connection: it ends an answer that turns an
    image down that way, since it cannot end one before the request has
    ended. Such a connection stays with the BMC for 1.5 s more, and this
    image has 10 where a board has 12 or more: the next connection waits
    while three of them linger."""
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
    """One POST /sd/write, its body sent in the pieces the caller chooses"""

    def __init__(self, size, query='', auth=True, length=True, piece=False, crowd=False,
                 on=None):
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
        self.c.putrequest('POST', '/sd/write' + query)
        if auth:
            self.c.putheader('Authorization', AUTH)
        self.c.putheader('Content-Type', 'application/octet-stream')
        if length:
            self.c.putheader('Content-Length', str(size))
        else:
            self.c.putheader('Transfer-Encoding', 'chunked')
        if crowd:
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
        self.c.endheaders()

    def send(self, data):
        try:
            self.c.send(data)
        except OSError:
            # Closed by the BMC behind an answer that turns the image down
            pass

    def answer(self):
        """(HTTP status, the status of the slot or None, whether the answer
        was whole): one that turns the image down early has no end, and the
        BMC closes the connection behind it"""
        r = self.c.getresponse()
        out = b''
        whole = True
        try:
            while True:
                d = r.read1(4096)
                if not d:
                    break
                out += d
        except (http.client.HTTPException, OSError):
            whole = False
            lingering()
        try:
            return r.status, json.loads(out), whole
        except ValueError:
            return r.status, None, whole

    def close(self):
        self.c.close()


def stranger(method, body):
    """A request to /sd/write with no login that asks to go on as HTTP/2
    ("Upgrade: h2c"): what the BMC sent back before it closed or went
    quiet. The server answers a method that the resource does not take
    itself, and hands the body on to the resource all the same."""
    room()
    s = socket.create_connection(('127.0.0.1', HTTP), timeout=10)
    out = b''
    try:
        s.sendall(('%s /sd/write HTTP/1.1\r\nHost: bmc\r\n'
                   'Connection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\n'
                   'HTTP2-Settings: AAMAAABkAAQAoAAAAAIAAAAA\r\n'
                   'Content-Length: %d\r\n\r\n' % (method, len(body))).encode() + body)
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


def upload(data, query=''):
    """A whole upload: (HTTP status, the status in the answer)"""
    u = Upload(len(data), query)
    try:
        u.send(data)
        return u.answer()[:2]
    finally:
        u.close()


def piece(data, at, total, query='', on=None, auth=True, keep=False):
    """One request with the bytes of an image of total bytes that begin at
    at, on the connection on or on one of its own: (HTTP status, the status
    in the answer or None for an answer without one). keep: the connection
    is not closed, and is returned as well."""
    u = Upload(len(data), query, auth, on=on,
               piece='bytes %d-%d/%d' % (at, at + len(data) - 1, total))
    try:
        u.send(data)
        code, st, whole = u.answer()
    except Exception:
        u.close()
        raise
    if keep:
        return code, st, u.c
    u.close()
    return code, st


def pieces(data, n, query='', one=True):
    """An image in requests of n bytes, on one connection or on one each:
    the HTTP status of each and the status in the last answer"""
    codes = []
    on = None
    st = None
    for at in range(0, len(data), n):
        if one:
            code, st, on = piece(data[at:at + n], at, len(data), query, on, keep=True)
        else:
            code, st = piece(data[at:at + n], at, len(data), query)
        codes.append(code)
        if code != 204:
            break
    if on is not None:
        on.close()
    return codes, st


def written(data, query=''):
    """Upload data and wait for the job: was it written as it was sent"""
    code, st = upload(data, query)
    end = wait_state('idle')
    return (code == (200 if query else 202) and st is not None and end['result'] == 'ok'
            and end['crc32'] == '%08x' % zlib.crc32(data) and end['size'] == len(data)
            and end['done'] == len(data)), '%s %s %s' % (code, st, end)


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

    def upload(self, data, end, length=None, piece=False):
        """POST /sd/write on the next stream. end says what ends the body:
        its last 'data' frame, an 'empty' frame of its own, as some clients
        send it, or 'trailers'. length: a Content-Length that is not the
        body's. piece: the value of a Content-Range, for one piece of an
        image. Returns the HTTP status, the body, whether both came before
        anything followed the last frame, and what became of the stream:
        'ended', 'open', or 'closed' with the connection."""
        self.stream += 2
        # HPACK without its table and without Huffman: indexed fields and
        # literals with an indexed name
        head = (b'\x83\x86' + b'\x04' + self.text('/sd/write') + b'\x01'
                + self.text('127.0.0.1') + b'\x0f\x08' + self.text(AUTH) + b'\x0f\x0d'
                + self.text(str(len(data) if length is None else length)))
        if piece:
            # content-range is entry 30 of the static table
            head += b'\x0f\x0f' + self.text(piece)
        out = self.frame(1, 4, self.stream, head) + \
            self.frame(0, 1 if end == 'data' else 0, self.stream, data)
        if end == 'empty':
            out += self.frame(0, 1, self.stream)
        elif end == 'trailers':
            out += self.frame(1, 5, self.stream, b'\x00' + self.text('x-sent') + self.text('all'))
        self.s.sendall(out)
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

    def close(self):
        self.s.close()


def run(cmd, timeout=60, turned_down=1):
    """A client of its own, which the BMC may turn down that many times"""
    room()
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    for i in range(turned_down):
        lingering()
    return r


def tool(name, pw, args, timeout=120):
    r = run([sys.executable, '-B', os.path.join(HERE, name), '--password-file', pw] + args,
            timeout, 3)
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

        # an image that is turned down: answered before its body is read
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
                 dict(piece='bytes 1500-2999/3000'), 409),
                ('?verify=2', dict(query='?verify=2'), 400),
                ('?verify', dict(query='?verify'), 400),
                ('?verify=0&x=1', dict(query='?verify=0&x=1'), 400),
                ('?', dict(query='?'), 400)):
            u = Upload(len(data), **kw)
            code, st, whole = u.answer()
            u.close()
            check('POST /sd/write with %s is %d, before any of the body' % (what, want),
                  code == want and (st is None) == (want == 401), '%s %s' % (code, st))
        code, st = upload(b'')
        check('POST /sd/write with no body is 411', code == 411, str(code))
        check('GET /sd/write is 405', req('/sd/write')[0] == 405)
        check('nothing was started by those', status()['result'] == 'none')
        # a probe, a hold and an abort are the shell's
        for path in ('/sd/probe', '/sd/hold', '/sd/abort'):
            code = req(path, {})[0]
            check('POST %s is 404' % path, code == 404, 'got %d' % code)

        # too large: the job starts, and the card's size turns it down
        u = Upload(5000)
        u.send(bytes(700))
        code, st, whole = u.answer()
        u.close()
        check('5000 bytes: 413 once the card is known, image larger than card',
              code == 413 and st['result'] == 'failed' and st['error'] == 'image larger than card'
              and st['state'] == 'idle' and st['card_size'] == 2048 and not whole,
              '%s %s %s' % (code, st, whole))

        # a good write
        code, st = upload(data)
        check('1500 bytes: 202, the card has them and their CRC-32', code == 202
              and st['state'] in ('verifying', 'idle') and st['crc32'] == crc
              and st['size'] == 1500 and st['card_size'] == 2048 and st['error'] == '',
              '%s %s' % (code, st))
        st = wait_state('idle')
        check('then idle and ok', st['result'] == 'ok' and st['crc32'] == crc
              and st['size'] == 1500 and st['done'] == 1500 and st['error'] == '', str(st))
        out = q.cmd('sd status')
        check('sd status: last job ok', 'last job: ok, 1500 bytes, crc32 %s' % crc in out, out.strip())
        check('sd status: card line', 'card: 4 sectors (0 MiB)' in out, out.strip())

        # no read-back: the answer is the end of the job
        code, st = upload(data, '?verify=0')
        check('?verify=0: 200, idle and ok in the answer', code == 200 and st['state'] == 'idle'
              and st['result'] == 'ok' and st['crc32'] == crc, '%s %s' % (code, st))
        code, st = upload(data, '?verify=1')
        check('?verify=1: 202, as without it', code == 202 and wait_state('idle')['result'] == 'ok',
              '%s %s' % (code, st))

        # the padding of the last sector and the edges of the BMC's buffer,
        # which is two sectors in this image
        bad = []
        for n in (1, 511, 512, 513, 1023, 1024, 1025, 2047, 2048):
            ok, detail = written(bytes((i * 13 + n) & 0xff for i in range(n)))
            if not ok:
                bad.append('%d: %s' % (n, detail))
        check('images of 1 to 2048 bytes are written and read back', not bad, ' | '.join(bad))

        # in small pieces, and two on one connection
        u = Upload(len(data))
        for off in range(0, len(data), 100):
            u.send(data[off:off + 100])
            time.sleep(0.01)
        code, st, whole = u.answer()
        check('an image sent 100 bytes at a time', code == 202 and whole
              and wait_state('idle')['crc32'] == crc, '%s %s' % (code, st))
        c = u.c
        c.request('POST', '/sd/write?verify=0', body=data,
                  headers={'Authorization': AUTH})
        r = c.getresponse()
        st = json.loads(r.read())
        u.close()
        check('a second image on the same connection', r.status == 200 and st['result'] == 'ok'
              and st['crc32'] == crc, '%s %s' % (r.status, st))

        # an image in pieces, each a request with a Content-Range: the
        # job's end is in the last answer
        codes, st = pieces(data, 500)
        end = wait_state('idle')
        check('an image in three pieces on one connection: 204, 204, 202',
              codes == [204, 204, 202] and st is not None and st['crc32'] == crc
              and end['result'] == 'ok' and end['crc32'] == crc and end['done'] == 1500,
              '%s %s %s' % (codes, st, end))
        codes, st = pieces(data, 512, one=False)
        end = wait_state('idle')
        check('in pieces of a sector, each on a connection of its own',
              codes == [204, 204, 202] and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s' % (codes, end))
        codes, st = pieces(data, 97, '?verify=0')
        check('in pieces of 97 bytes without the read-back: 200 at the end',
              codes == [204] * 15 + [200] and st['state'] == 'idle' and st['result'] == 'ok'
              and st['crc32'] == crc, '%s %s' % (codes, st))
        code, st = piece(data[:700], 0, len(data), '?verify=0')
        last, st = piece(data[700:], 700, len(data), '?verify=1')
        check('the read-back is the choice of the piece that starts the write',
              (code, last) == (204, 200) and st['result'] == 'ok', '%s %s %s' % (code, last, st))
        code, st = piece(bytes(700), 0, 5000)
        check('the first piece of 5000 bytes: 413, image larger than card', code == 413
              and st['error'] == 'image larger than card' and st['state'] == 'idle',
              '%s %s' % (code, st))

        # what a piece must be: the next one of the write that is under way
        code, st = piece(data[:700], 0, len(data))
        mid = status()
        check('the first piece: 204 without a body, and the job is writing', code == 204
              and st is None and mid['state'] == 'writing' and mid['size'] == 1500,
              '%s %s %s' % (code, st, mid))
        for what, at, n, total in (('one that leaves a gap', 800, 700, 1500),
                                   ('one that was sent before', 100, 600, 1500),
                                   ('one of an image of another size', 700, 801, 1501)):
            code, st = piece(bytes(n), at, total)
            check('a piece that is %s is 409, and the write goes on' % what,
                  code == 409 and st['state'] == 'writing' and status()['state'] == 'writing',
                  '%s %s' % (code, st))
        code, st = piece(data[700:], 700, len(data), auth=False)
        check('the next piece without a login is 401, and the write goes on',
              code == 401 and status()['state'] == 'writing', '%s %s' % (code, st))
        out = stranger('PUT', b'\xee' * 400)
        check('a PUT with Upgrade: h2c and no login between two pieces is dropped',
              out.startswith(b'HTTP/1.1 101') and status()['state'] == 'writing', repr(out[:60]))
        out = q.cmd('power on')
        check('power on refused between two pieces', 'power on failed (err=-16)' in out,
              out.strip())
        code, st = piece(data[700:], 700, len(data))
        end = wait_state('idle')
        check('and the piece that is the next one ends the write well, with nothing else in it',
              code == 202 and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s %s' % (code, st, end))

        # a new image gives up one in pieces that is under way
        other = bytes((i * 11 + 5) & 0xff for i in range(1500))
        code, st = piece(other[:700], 0, len(other))
        ok, detail = written(data)
        check('an image in one request while one in pieces is under way: written',
              code == 204 and ok, '%s %s' % (code, detail))
        code, st = piece(other[700:], 700, len(other))
        check('and the next piece of the one that was given up is 409', code == 409
              and st['state'] == 'idle' and st['crc32'] == crc, '%s %s' % (code, st))
        code, st = piece(other[:700], 0, len(other))
        codes, st = pieces(data, 750)
        end = wait_state('idle')
        check('an image in pieces while one in pieces is under way: written',
              code == 204 and codes == [204, 202] and end['result'] == 'ok'
              and end['crc32'] == crc, '%s %s %s' % (code, codes, end))
        time.sleep(1.5)     # the BMC's log thread prints late
        check('the BMC logs each one that it gave up',
              q.text().count('SD write: Given up at 700 of 1500 bytes') == 2)

        # a piece that is cut, an abort between two pieces, and a sender
        # of pieces that never comes back
        u = Upload(700, piece='bytes 0-699/1500')
        u.send(data[:300])
        wait_state('writing')
        u.close()
        st = wait_state('idle')
        check('a piece whose sender closes: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early', str(st))
        code, st = piece(data[:700], 0, len(data))
        q.cmd('sd abort')
        st = wait_state('idle')
        check('sd abort between two pieces: aborted', code == 204 and st['result'] == 'failed'
              and st['error'] == 'aborted', '%s %s' % (code, st))
        code, st = piece(data[700:], 700, len(data))
        check('and the next piece is 409', code == 409 and st['error'] == 'aborted',
              '%s %s' % (code, st))
        code, st = piece(data[:700], 0, len(data))
        began = time.time()
        st = wait_state('idle', 80)
        took = time.time() - began
        check('no piece for a minute: upload stalled', code == 204 and st['result'] == 'failed'
              and st['error'] == 'upload stalled' and 55 < took < 70, '%.0f s %s' % (took, st))
        out = q.cmd('power on')
        check('power on works after it', 'failed' not in out, out.strip())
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

        # a sender that goes silent: the HTTP server drops it
        u = Upload(len(data))
        u.send(data[:700])
        began = time.time()
        wait_state('writing')
        st = wait_state('idle', 40)
        took = time.time() - began
        u.close()
        check('a silent sender is dropped: upload ended early', st['result'] == 'failed'
              and st['error'] == 'upload ended early' and took < 35, '%.0f s %s' % (took, st))

        # what else is turned down while an image is on its way
        u = Upload(len(data))
        u.send(data[:700])
        wait_state('writing')
        other = Upload(len(data))
        code = other.answer()[0]
        other.close()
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
        # The web server must still keep the upload's place: had it taken
        # those two for requests that ended, this POST would start one, and
        # a request that starts ends the upload before its login is checked
        other = Upload(len(data), auth=False)
        code = other.answer()[0]
        other.close()
        lingering()
        check('a POST with no login after those still gets the 409 of the web server',
              code == 409, str(code))
        check('the write is still there', status()['state'] == 'writing')
        u.send(data[700:])
        code, st, whole = u.answer()
        u.close()
        end = wait_state('idle')
        check('and ends well with the rest of its image, and with nothing else in it',
              code == 202 and whole and end['result'] == 'ok' and end['crc32'] == crc,
              '%s %s %s' % (code, st, end))

        # an abort in mid-upload
        u = Upload(len(data))
        u.send(data[:700])
        wait_state('writing')
        q.cmd('sd abort')
        st = wait_state('idle')
        check('sd abort in mid-upload: aborted', st['result'] == 'failed'
              and st['error'] == 'aborted', str(st))
        try:
            u.send(data[700:])
            code, st, whole = u.answer()
        except OSError as e:
            code, st = type(e).__name__, None
        u.close()
        check('the rest of that image is answered 500, aborted', code == 500
              and st['error'] == 'aborted', '%s %s' % (code, st))
        out = q.cmd('power on')
        check('power on works after the job', 'failed' not in out, out.strip())
        out = q.cmd('power state')
        check('host is on', 'Host power state: on' in out, out.strip())
        u = Upload(len(data))
        code, st, whole = u.answer()
        u.close()
        check('an upload with the host on is 409, and says host_off false',
              code == 409 and st['host_off'] is False, '%s %s' % (code, st))
        code, st = piece(data[:700], 0, len(data))
        check('and so is the first piece of one', code == 409 and st['host_off'] is False,
              '%s %s' % (code, st))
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
        code, st, whole = u.answer()
        u.close()
        check('an upload while the slot is held is 409', code == 409 and st['state'] == 'holding',
              '%s %s' % (code, st))
        out = q.cmd('power on')
        check('power on refused while the slot is held', 'power on failed (err=-16)' in out,
              out.strip())
        code, st = piece(data[:700], 0, len(data))
        check('the first piece of an image while the slot is held is 409',
              code == 409 and st['state'] == 'holding', '%s %s' % (code, st))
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
        check('the rail was held for every job and released after', held > 20 and held == freed,
              '%d held, %d released' % (held, freed))

        # HTTP/2 with the end of the body in a frame of its own: the answer
        # does not wait for that frame
        h2 = H2()
        code, body, early, how = h2.upload(data, 'empty')
        st = wait_state('idle')
        check('HTTP/2, the body ended by an empty frame: 202 when the card has the image',
              code == 202 and early and crc in body.decode(errors='replace'),
              '%s %s %r' % (code, early, body[:80]))
        check('and the stream ends once the server has seen that frame', how == 'ended'
              and st['result'] == 'ok' and st['crc32'] == crc, '%s %s' % (how, st))
        # ended by its last frame, by a client that stays: the server must
        # be told that the request is over, or it keeps the resource for
        # that connection
        code, body, early, how = h2.upload(data, 'data')
        st = wait_state('idle')
        check('HTTP/2, the body ended by its last frame: 202, and the stream ends',
              code == 202 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s %s' % (code, how, st))
        ok, detail = written(data)
        check('another client uploads while that one stays connected', ok, detail)
        code, body, early, how = h2.upload(data, 'trailers')
        st = wait_state('idle')
        check('HTTP/2, the body ended by trailers: 202, and the stream ends',
              code == 202 and how == 'ended' and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s %s' % (code, how, st))
        code, body, early, how = h2.upload(data, 'data', 1000)
        st = wait_state('idle')
        check('HTTP/2, a body longer than its Content-Length: 400, upload ended early',
              code == 400 and st['result'] == 'failed' and st['error'] == 'upload ended early',
              '%s %s %s' % (code, how, st))
        h2.close()
        ok, detail = written(data)
        check('an upload works after those', ok, detail)
        # an image in pieces, each on a stream of its own, whatever ends
        # the body of a piece. The one that an empty frame ends has a
        # connection of its own: the ping that makes the server look at
        # such a frame also makes it close the connection.
        h2 = H2()
        got = [h2.upload(data[:500], 'empty', piece='bytes 0-499/1500')]
        h2.close()
        h2 = H2()
        for at, end in ((500, 'trailers'), (1000, 'data')):
            got.append(h2.upload(data[at:at + 500], end,
                                 piece='bytes %d-%d/1500' % (at, at + 499)))
        h2.close()
        st = wait_state('idle')
        check('HTTP/2, an image in three pieces: 204, 204, 202, each stream ended',
              [g[0] for g in got] == [204, 204, 202] and all(g[3] == 'ended' for g in got)
              and st['result'] == 'ok' and st['crc32'] == crc,
              '%s %s' % ([(g[0], g[2], g[3]) for g in got], st))
        check('and the piece that an empty frame ends is answered before that frame',
              got[0][2], str(got[0]))

        # HTTP/2, as a browser or curl may speak it
        if shutil.which('curl'):
            with tempfile.TemporaryDirectory() as d:
                img = os.path.join(d, 'os.img')
                open(img, 'wb').write(data)
                r = run(['curl', '-sS', '--http2-prior-knowledge', '-u', 'admin:testpw',
                         '--data-binary', '@' + img, '-w', '\n%{http_code} %{http_version}',
                         URL + '/sd/write'])
                st = wait_state('idle')
                check('curl over HTTP/2: 202, then ok', r.stdout.endswith('\n202 2')
                      and st['result'] == 'ok' and st['crc32'] == crc,
                      (r.stdout + r.stderr).strip()[-300:])
                r = run(['curl', '-sS', '--http2-prior-knowledge', '-u', 'admin:wrong',
                         '--data-binary', '@' + img, '-w', '\n%{http_code} %{http_version}',
                         URL + '/sd/write'])
                check('curl over HTTP/2 with a wrong password: 401', r.stdout.endswith('\n401 2'),
                      (r.stdout + r.stderr).strip()[-300:])
                # as docs/sd-card.md has it: -T sends the file as it is
                # read, where --data-binary reads all of it first
                r = run(['curl', '-sS', '--http1.1', '-u', 'admin:testpw',
                         '-H', 'Content-Type: application/octet-stream', '-X', 'POST',
                         '-T', img, '-w', '\n%{http_code} %{http_version}', URL + '/sd/write'])
                st = wait_state('idle')
                check('curl -X POST -T over HTTP/1.1: 202, then ok', r.stdout.endswith('\n202 1.1')
                      and st['result'] == 'ok' and st['crc32'] == crc,
                      (r.stdout + r.stderr).strip()[-300:])
                # begun as HTTP/1.1: the server then calls with headers for
                # every piece of the body
                r = run(['curl', '-sS', '--http2', '-u', 'admin:testpw',
                         '--data-binary', '@' + img, '-w', '\n%{http_code} %{http_version}',
                         URL + '/sd/write'])
                st = wait_state('idle')
                check('curl with an upgrade to HTTP/2: 202, then ok', r.stdout.endswith('\n202 2')
                      and st['result'] == 'ok' and st['crc32'] == crc,
                      (r.stdout + r.stderr).strip()[-300:])
                # an image that curl holds back until the server says 100
                # Continue: a refusal must not wait for it
                big = os.path.join(d, 'big.img')
                open(big, 'wb').write(bytes(2 * 1024 * 1024))
                for what, user, want in (('a wrong password', 'admin:wrong', 401),
                                         ('more than the card holds', 'admin:testpw', 413)):
                    room()
                    began = time.time()
                    r = run(['curl', '-sS', '-u', user, '--data-binary', '@' + big,
                             '-w', '\n%{http_code}', URL + '/sd/write'])
                    took = time.time() - began
                    check('curl with 2 MiB and %s: %d, without a wait' % (what, want),
                          r.stdout.endswith('\n%d' % want) and took < 6,
                          '%.1f s %s' % (took, (r.stdout + r.stderr).strip()[-200:]))
                    wait_state('idle')
                ok, detail = written(data)
                check('and an upload works after those', ok, detail)
        else:
            print('     (no curl: HTTP/2 as curl speaks it not tried)', flush=True)

        # the client script, as a user runs it
        with tempfile.TemporaryDirectory() as d:
            img = os.path.join(d, 'os.img')
            pw = os.path.join(d, 'pw.txt')
            open(img, 'wb').write(data)
            open(pw, 'w').write('testpw\n')
            for extra, last in (([], 'ok, crc32 %s' % crc),
                                (['--pieces', '512'], 'ok, crc32 %s' % crc),
                                (['--pieces', '700', '--no-verify'],
                                 'ok, crc32 %s (not read back)' % crc),
                                (['--no-verify'], 'ok, crc32 %s (not read back)' % crc)):
                r, lines = tool('sd-write.py', pw, extra + [URL, img])
                check('sd-write.py %s' % ' '.join(extra), r.returncode == 0 and lines[-1] == last,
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
            open(pw, 'w').write('wrong\n')
            r, lines = tool('sd-write.py', pw, [URL, img])
            check('sd-write.py with a wrong password', r.returncode == 1
                  and lines[-1] == 'sd-write: wrong password', ' | '.join(lines[-3:]))

        errs = [l for l in q.text().splitlines() if 'FATAL' in l or 'Fault' in l or 'assert' in l.lower()]
        check('no fault on the console', not errs, ' | '.join(errs[:3]))
    finally:
        q.p.kill()
        if '-v' in sys.argv:
            print(q.text())
    print('%d failed' % len(fails))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
