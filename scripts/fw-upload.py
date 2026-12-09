#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
Upload a firmware image to a WallaBMC with a Redfish HTTP push update.

    fw-upload.py -k 10.0.0.1 build/wallabmc/zephyr/zephyr.signed.bin

The BMC is reached over HTTPS; one that serves no HTTPS, such as the P550's,
is given as http://address. The image is POSTed over HTTP/1.1 to the
UpdateService's HttpPushUri, written to the socket in pieces of --chunk
bytes. Over TLS each piece becomes one TLS record, so --chunk bounds the
record size the BMC has to buffer, which is what MBEDTLS_SSL_IN_CONTENT_LEN
sizes. Only the standard library is used.
"""
import argparse
import base64
import getpass
import json
import os
import socket
import ssl
import struct
import sys
import time
from urllib.parse import urlsplit

# MCUboot image_header: magic, load_addr, hdr_size, protect_tlv_size, img_size,
# flags, version (major, minor, revision, build), pad
IMAGE_HEADER = struct.Struct("<IIHHIIBBHII")
IMAGE_MAGIC = 0x96f3b83d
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


def check_image(data):
    """Validate the MCUboot header the way the BMC does, return a version string."""
    if len(data) < IMAGE_HEADER.size:
        raise ValueError("file is shorter than an MCUboot image header")
    magic, _, hdr_size, _, img_size, _, major, minor, rev, build, _ = IMAGE_HEADER.unpack_from(data)
    if magic != IMAGE_MAGIC:
        raise ValueError("not an MCUboot image (no magic); use the .signed.bin from the build")
    if hdr_size < IMAGE_HEADER.size or hdr_size + img_size > len(data):
        raise ValueError("MCUboot header does not match the file size")
    return f"{major}.{minor}.{rev}+{build}"


def main():
    p = argparse.ArgumentParser(description="Upload a firmware image to a WallaBMC with a Redfish HTTP push update")
    p.add_argument("url", help="BMC address, or http://address for a BMC that serves no HTTPS")
    p.add_argument("image", help="firmware image, the build's zephyr.signed.bin")
    p.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                   help="BMC admin password (default $WALLABMC_PASSWORD, prompted for if neither)")
    p.add_argument("-k", "--insecure", action="store_true", help="do not verify the TLS certificate")
    p.add_argument("--cafile", help="CA certificate to verify the BMC against")
    p.add_argument("-c", "--chunk", type=int, default=4096, metavar="BYTES",
                   help="bytes per socket write, and so per TLS record (default 4096, max 16384)")
    p.add_argument("-d", "--delay", type=float, default=0, metavar="SECONDS",
                   help="pause between chunks")
    p.add_argument("--uri", help="push URI (default: HttpPushUri from /redfish/v1/UpdateService)")
    p.add_argument("--reboot", action="store_true", help="reboot the BMC after a successful upload")
    p.add_argument("-t", "--timeout", type=float, default=60, help="socket timeout in seconds (default 60)")
    p.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    args = p.parse_args()

    if not 1 <= args.chunk <= TLS_MAX_RECORD:
        p.error(f"--chunk must be between 1 and {TLS_MAX_RECORD}")
    try:
        url = bmc_url(args.url)
    except ValueError as e:
        p.error(str(e))

    with open(args.image, "rb") as f:
        image = f.read()
    try:
        version = check_image(image)
    except ValueError as e:
        sys.exit(f"{args.image}: {e}")

    if args.password is None:
        args.password = getpass.getpass("BMC password: ")
    bmc = Bmc(url, args.password, args.insecure, args.cafile, args.timeout)

    try:
        uri = args.uri
        if not uri:
            uri = bmc.get_json("/redfish/v1/UpdateService").get("HttpPushUri")
            if not uri:
                sys.exit("the BMC's UpdateService has no HttpPushUri; is it built with firmware updates?")

        def progress(sent, total):
            if not args.quiet and sys.stdout.isatty():
                print(f"\rUploading {sent}/{total} bytes ({sent * 100 // total}%)", end="", flush=True)

        if not args.quiet:
            print(f"Image version {version}, {len(image)} bytes, to {uri} in {args.chunk} byte chunks")
        start = time.monotonic()
        status, _, body = bmc.request("POST", uri, image, "application/octet-stream",
                                      args.chunk, args.delay, progress)
        if not args.quiet:
            print(f"\rUploaded {len(image)} bytes in {time.monotonic() - start:.1f}s" + " " * 20)
        if status != 204:
            text = body.decode("utf-8", "replace").strip()
            sys.exit(f"upload failed: HTTP {status}" + (f": {text}" if text else ""))
        print("Upload accepted; the BMC will install it on its next reboot.")

        if args.reboot:
            mgr = bmc.get_json("/redfish/v1/Managers")["Members"][0]["@odata.id"]
            bmc.timeout = 3  # the BMC reboots without answering
            try:
                status, _, _ = bmc.request("POST", f"{mgr}/Actions/Manager.Reset",
                                           json.dumps({"ResetType": "ForceRestart"}).encode())
            except (OSError, HttpError):
                status = None
            if status not in (None, 200, 204):
                sys.exit(f"reboot request failed: HTTP {status}")
            print("Reboot requested.")
    except (OSError, HttpError, ValueError) as e:
        sys.exit(f"\n{args.url}: {e}")


if __name__ == "__main__":
    main()
