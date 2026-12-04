# SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
What the tools that upload a blob to a WallaBMC share: fw-upload.py, for a
firmware image, and sd-write.py, for the image of an SD card.

The blob is POSTed over HTTP/1.1, written to the socket in pieces of chunk
bytes. Over TLS each piece becomes one TLS record, so chunk bounds the record
size the BMC has to buffer, which is what MBEDTLS_SSL_IN_CONTENT_LEN sizes.
It goes in one request or, the way a browser has to send it, in several that
each say with a Content-Range where they belong. Only the standard library is
used.
"""
import base64
import json
import select
import socket
import ssl
import time
from urllib.parse import urlsplit

TLS_MAX_RECORD = 16384
# Bytes per socket write, and so per TLS record. The BMC takes no record
# larger than its MBEDTLS_SSL_IN_CONTENT_LEN, which is 4096.
CHUNK = 3072


class HttpError(Exception):
    pass


class Bmc:
    def __init__(self, url, password, insecure=False, cafile=None, timeout=60):
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"bad URL {url!r}, want http[s]://host[:port]")
        self.tls = u.scheme == "https"
        self.host = u.hostname
        self.port = u.port or (443 if self.tls else 80)
        self.auth = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
        self.timeout = timeout
        self.ctx = None
        if self.tls:
            self.ctx = ssl.create_default_context(cafile=cafile)
            if insecure:
                self.ctx.check_hostname = False
                self.ctx.verify_mode = ssl.CERT_NONE

    def connect(self):
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self.ctx:
            sock = self.ctx.wrap_socket(sock, server_hostname=self.host)
        return sock

    @staticmethod
    def answered(sock):
        """Has the BMC sent something: it answers before it has the whole
        body only to turn it down. That takes a BMC that sends nothing else
        on the connection, a TLS session ticket for one: it sends none, and
        scripts/test-tls-resumption.sh is there to notice if it ever does."""
        return (hasattr(sock, "pending") and sock.pending() > 0) or \
            bool(select.select([sock], [], [], 0)[0])

    def send(self, sock, method, path, body=b"", size=None, content_type=None, headers=(),
             chunk=None, delay=0, progress=None, close=True):
        """One HTTP/1.1 request on sock. body is bytes, or a file that size
        bytes are read from. close: the request says that it is the last of
        its connection. Returns (status, headers, body, whole): whole is
        False for an answer that came before all of the body had gone, which
        turns the request down; the BMC closes the connection behind it."""
        if size is None:
            size = len(body)
        head = [
            f"{method} {path} HTTP/1.1",
            f"Host: {self.host}",
            f"Authorization: {self.auth}",
            "Accept: application/json",
        ]
        if close:
            head.append("Connection: close")
        if size:
            head.append(f"Content-Type: {content_type or 'application/json'}")
            head.append(f"Content-Length: {size}")
        head.extend(headers)

        # The headers go in a record of their own, then the body in chunk pieces
        sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
        sent = 0
        chunk = chunk or size or 1
        try:
            while sent < size and not self.answered(sock):
                n = min(chunk, size - sent)
                piece = body[sent:sent + n] if isinstance(body, bytes) else body.read(n)
                if len(piece) != n:
                    raise HttpError(f"{getattr(body, 'name', 'the body')} shrank while it "
                                    "was being sent")
                sock.sendall(piece)
                sent += n
                if progress:
                    progress(sent, size)
                if delay and sent < size:
                    time.sleep(delay)
        except OSError:
            # The BMC closes the connection behind an answer that turns the
            # body down: that answer says why
            pass
        return self.response(sock, sent == size) + (sent == size,)

    def request(self, method, path, body=b"", content_type=None, chunk=None, delay=0,
                progress=None):
        """One HTTP/1.1 request on its own connection. Returns (status, headers, body)."""
        with self.connect() as sock:
            return self.send(sock, method, path, body, None, content_type, (), chunk, delay,
                             progress)[:3]

    @staticmethod
    def response(sock, whole=True):
        """whole: the answer is to end as it says it does. One that came
        before the request had ended has no end: the BMC closes the
        connection behind it, on what was still on its way."""
        def more():
            try:
                return sock.recv(4096)
            except OSError:
                if whole:
                    raise
                return b""

        data = b""
        while b"\r\n\r\n" not in data:
            got = more()
            if not got:
                raise HttpError("connection closed before a response")
            data += got
        head, body = data.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        try:
            status = int(lines[0].split()[1])
        except (IndexError, ValueError):
            raise HttpError(f"bad status line {lines[0]!r}")
        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
        if headers.get("transfer-encoding", "").lower() == "chunked":
            # Zephyr sends dynamic responses chunked over HTTP/1.1
            raw, body = body, b""
            while True:
                while b"\r\n" not in raw:
                    got = more()
                    if not got:
                        if not whole:
                            return status, headers, body
                        raise HttpError("connection closed inside a chunked response")
                    raw += got
                size, _, raw = raw.partition(b"\r\n")
                size = int(size.split(b";")[0], 16)
                if size == 0:
                    return status, headers, body
                while len(raw) < size + 2:
                    got = more()
                    if not got:
                        if not whole:
                            return status, headers, body + raw[:size]
                        raise HttpError("connection closed inside a chunked response")
                    raw += got
                body += raw[:size]
                raw = raw[size + 2:]
        length = headers.get("content-length")
        if length is None:
            # No length: the body ends when the connection closes
            while True:
                got = more()
                if not got:
                    return status, headers, body
                body += got
        length = int(length)
        while len(body) < length:
            got = more()
            if not got:
                break
            body += got
        return status, headers, body[:length]

    def get_json(self, path):
        status, _, body = self.request("GET", path)
        if status != 200:
            raise HttpError(f"GET {path}: HTTP {status}")
        return json.loads(body)

    def upload(self, path, blob, size=None, chunk=CHUNK, pieces=0, delay=0, progress=None):
        """POST blob to path as application/octet-stream. blob is bytes, or
        a file that size bytes are read from. pieces: 0 for one request, or
        the most bytes that a request brings: the blob then goes in
        requests that each say with a Content-Range where they belong, in
        order and on one connection, and the BMC answers 204 to each but
        the last. Returns (status, headers, body) of the last request that
        was sent: the one with the end of the blob, or one before it that
        was not answered 204."""
        if size is None:
            size = len(blob)
        with self.connect() as sock:
            # Otherwise megabytes sit in this computer's send buffer, and
            # what is sent says nothing about what the BMC has
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
            at = 0
            while True:
                n = min(pieces, size - at) if pieces else size
                last = at + n == size
                headers = (f"Content-Range: bytes {at}-{at + n - 1}/{size}",) if pieces else ()

                def part(sent, total, at=at):
                    progress(at + sent, size)

                status, hdrs, body, whole = self.send(
                    sock, "POST", path, blob[at:at + n] if isinstance(blob, bytes) else blob, n,
                    "application/octet-stream", headers, chunk, delay,
                    part if progress else None, close=last)
                if last or status != 204 or not whole:
                    return status, hdrs, body
                at += n
