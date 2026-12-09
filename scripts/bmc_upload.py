# SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
The HTTP client of the tools that upload a blob to a WallaBMC.

The blob is POSTed over HTTP/1.1, written to the socket in pieces of chunk
bytes. Over TLS each piece becomes one TLS record, so chunk bounds the record
size the BMC has to buffer, which is what MBEDTLS_SSL_IN_CONTENT_LEN sizes.
Only the standard library is used.
"""
import base64
import json
import socket
import ssl
import time
from urllib.parse import urlsplit

TLS_MAX_RECORD = 16384


class HttpError(Exception):
    pass


def bmc_url(arg):
    """The BMC argument split into its parts, or a ValueError saying what is wrong with it."""
    try:
        u = urlsplit(arg if "://" in arg else f"https://{arg}")
        if u.scheme not in ("http", "https") or not u.hostname or u.port == 0:
            raise ValueError
    except ValueError:  # brackets that do not match, a port that is no number
        raise ValueError(f"bad BMC {arg!r}, want address, https://address or http://address") from None
    if u.path.strip("/") or u.query or u.fragment:
        raise ValueError(f"{arg!r}: the BMC takes no path; an upload path goes in --uri")
    return u


class Bmc:
    def __init__(self, url, password, insecure=False, cafile=None, timeout=60):
        self.tls = url.scheme == "https"
        self.host = url.hostname
        self.port = url.port or (443 if self.tls else 80)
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

    def request(self, method, path, body=b"", content_type=None, chunk=None, delay=0, progress=None):
        """One HTTP/1.1 request on its own connection. Returns (status, headers, body)."""
        headers = [
            f"{method} {path} HTTP/1.1",
            f"Host: {self.host}",
            f"Authorization: {self.auth}",
            "Accept: application/json",
            "Connection: close",
        ]
        if body:
            headers.append(f"Content-Type: {content_type or 'application/json'}")
            headers.append(f"Content-Length: {len(body)}")
        head = ("\r\n".join(headers) + "\r\n\r\n").encode()

        with self.connect() as sock:
            # The headers go in a record of their own, then the body in --chunk pieces
            sock.sendall(head)
            sent = 0
            chunk = chunk or len(body) or 1
            while sent < len(body):
                piece = body[sent:sent + chunk]
                sock.sendall(piece)
                sent += len(piece)
                if progress:
                    progress(sent, len(body))
                if delay and sent < len(body):
                    time.sleep(delay)
            return self.response(sock)

    @staticmethod
    def response(sock):
        data = b""
        while b"\r\n\r\n" not in data:
            more = sock.recv(4096)
            if not more:
                raise HttpError("connection closed before a response")
            data += more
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
                    more = sock.recv(4096)
                    if not more:
                        raise HttpError("connection closed inside a chunked response")
                    raw += more
                size, _, raw = raw.partition(b"\r\n")
                size = int(size.split(b";")[0], 16)
                if size == 0:
                    return status, headers, body
                while len(raw) < size + 2:
                    more = sock.recv(4096)
                    if not more:
                        raise HttpError("connection closed inside a chunked response")
                    raw += more
                body += raw[:size]
                raw = raw[size + 2:]
        length = headers.get("content-length")
        if length is None:
            # No length: the body ends when the connection closes
            while True:
                more = sock.recv(4096)
                if not more:
                    return status, headers, body
                body += more
        length = int(length)
        while len(body) < length:
            more = sock.recv(4096)
            if not more:
                break
            body += more
        return status, headers, body[:length]

    def get_json(self, path):
        status, _, body = self.request("GET", path)
        if status != 200:
            raise HttpError(f"GET {path}: HTTP {status}")
        return json.loads(body)
