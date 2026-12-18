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
import contextlib
import http.client
import json
import socket
import ssl
import time
from urllib.parse import urlsplit

TLS_MAX_RECORD = 16384
# Bytes per socket write, and so per TLS record. The BMC takes no record
# larger than its MBEDTLS_SSL_IN_CONTENT_LEN, which is 4096, and records of
# that size have failed at times: 3072 leaves a margin.
CHUNK = 3072


class HttpError(Exception):
    pass


def probe_scheme(host, insecure):
    """The scheme of a BMC given as an address alone: https when port 443 takes a connection, which
    a BMC built with HTTPS does; http when only port 80 does, a ValueError unless insecure, as
    that sends the admin password in the clear; https when neither does, so that the error is the
    usual one. A port 80 that answers a plain GET with a redirect to https is a BMC's way of saying
    HTTPS, which is not then insecure."""
    for port, scheme in ((443, "https"), (80, "http")):
        try:
            if scheme == "http":
                c = http.client.HTTPConnection(host, port, timeout=2)
                try:
                    c.request("GET", "/")
                    r = c.getresponse()
                    if 300 <= r.status < 400 and r.getheader("Location", "").lower().startswith("https://"):
                        return "https"
                finally:
                    c.close()
            else:
                socket.create_connection((host, port), timeout=2).close()
        except (OSError, http.client.HTTPException):
            continue
        if scheme == "http" and not insecure:
            raise ValueError(f"{host} serves no HTTPS, only HTTP, which sends the admin password "
                             "in the clear: give --insecure if that is meant")
        return scheme
    return "https"


def bmc_url(arg, insecure=False, path_hint=""):
    """The BMC argument split into its parts, or a ValueError saying what is wrong with it.
    http:// is refused unless insecure, as it sends the admin password in the clear. An address
    with no scheme and no port takes the scheme that probe_scheme() finds.
    path_hint is appended to the error for an address with a path."""
    try:
        u = urlsplit(arg if "://" in arg else f"https://{arg}")
        if u.scheme not in ("http", "https") or not u.hostname or u.port == 0:
            raise ValueError
    except ValueError:  # brackets that do not match, a port that is no number
        raise ValueError(f"bad BMC {arg!r}, want address, https://address or http://address") from None
    if "://" not in arg and u.port is None:
        u = urlsplit(f"{probe_scheme(u.hostname, insecure)}://{arg}")
    if u.scheme == "http" and not insecure:
        raise ValueError(f"{arg!r}: http:// sends the admin password in the clear: "
                         "give --insecure if that is meant")
    if u.path.strip("/") or u.query or u.fragment:
        raise ValueError(f"{arg!r}: the BMC takes no path{path_hint}")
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

    def early(self, sock):
        """Return what the BMC has sent while a body is still going out,
        without waiting for it: b"" for nothing. An answer that comes
        before the BMC has the whole body is always a refusal."""
        sock.setblocking(False)
        try:
            return sock.recv(4096)
        except (BlockingIOError, ssl.SSLWantReadError):
            return b""
        finally:
            sock.settimeout(self.timeout)

    def request(self, method, path, body=b"", content_type=None, chunk=None, delay=0,
                progress=None, size=None, headers=(), sock=None):
        """Send one HTTP/1.1 request and read its answer. Without sock the
        request gets a connection of its own. With sock it uses that
        connection and leaves it open. Close sock after an answer of 400 or
        above, because the request may not have been sent to its end. body
        is bytes, or a file from which size bytes are read. Returns (status,
        headers, body)."""
        if size is None:
            size = len(body)
        head = [
            f"{method} {path} HTTP/1.1",
            f"Host: {self.host}",
            f"Authorization: {self.auth}",
            "Accept: application/json",
        ]
        if sock is None:
            head.append("Connection: close")
        if size:
            head.append(f"Content-Type: {content_type or 'application/json'}")
            head.append(f"Content-Length: {size}")
        head.extend(headers)
        head = ("\r\n".join(head) + "\r\n\r\n").encode()

        with contextlib.ExitStack() as stack:
            if sock is None:
                sock = stack.enter_context(self.connect())
            # The headers go in a record of their own, then the body in chunk pieces
            sock.sendall(head)
            sent = 0
            chunk = chunk or size or 1
            while sent < size:
                # Stop sending at an early answer: the BMC would read and
                # drop the rest, which is a long wait for a card image
                answer = self.early(sock)
                if answer:
                    return self.response(sock, answer, early=True)
                n = min(chunk, size - sent)
                piece = body[sent:sent + n] if isinstance(body, bytes) else body.read(n)
                if len(piece) != n:
                    raise HttpError("the file changed while it was being sent")
                try:
                    sock.sendall(piece)
                except socket.timeout:
                    raise
                except OSError:
                    # The BMC has closed the connection. Its answer says why.
                    return self.response(sock, early=True)
                sent += n
                if progress:
                    progress(sent, size)
                if delay and sent < size:
                    time.sleep(delay)
            return self.response(sock)

    @staticmethod
    def response(sock, data=b"", early=False):
        """Read one answer. data: what has been read of it already. early:
        the answer came before the request had ended. The BMC ends such an
        answer only when the request ends, so take the status and headers
        and do not wait for more."""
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
        if early:
            return status, headers, b""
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
                # Read the chunk and the line end behind it. The line end
                # behind the last, empty chunk ends the answer. Left unread,
                # it would be taken for the start of the next answer on a
                # connection that is kept.
                while len(raw) < size + 2:
                    more = sock.recv(4096)
                    if not more:
                        raise HttpError("connection closed inside a chunked response")
                    raw += more
                if size == 0:
                    return status, headers, body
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
