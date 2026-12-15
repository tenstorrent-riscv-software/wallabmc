#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
Write a raw image to the SD card slot of a WallaBMC board. The host must be
off, and everything on the card is overwritten.

    sd-write.py -k 192.0.2.10 os.img

The BMC is reached over HTTPS; one that serves no HTTPS is given as
http, which needs --insecure as the password then crosses the network in
the clear. The admin password is -p, --password-file, $WALLABMC_PASSWORD
or prompted for. The image is POSTed to /sd/write and the BMC writes it to the
card as it arrives, then reads the card back. GET /sd says how that went.
bmc_upload.py, beside this script, is the HTTP client. docs/sd-card.md has the
rest.
"""
import argparse
import getpass
import json
import os
import sys
import time
import zlib

# No __pycache__ beside the scripts for the module that this one imports
sys.dont_write_bytecode = True
from bmc_upload import CHUNK, Bmc, HttpError, bmc_url  # noqa: E402


def progress(what, done, total):
    if sys.stdout.isatty():
        print(f"\r{what} {done}/{total} bytes ({done * 100 // total}%)", end="", flush=True)


def fail(msg):
    if sys.stdout.isatty():
        print()
    sys.exit("sd-write: " + msg)


class Slot:
    """Talk to the BMC's SD slot over one connection for all requests,
    because every TLS handshake keeps the BMC busy for about a second."""

    def __init__(self, bmc):
        self.bmc = bmc
        self.sock = None

    def drop(self):
        if self.sock is not None:
            self.sock.close()
        self.sock = None

    def request(self, *args, **kwargs):
        if self.sock is None:
            self.sock = self.bmc.connect()
        try:
            code, _, body = self.bmc.request(*args, sock=self.sock, **kwargs)
        except (OSError, HttpError):
            self.drop()
            raise
        if code >= 400:
            # Such an answer may have come before the request had ended
            self.drop()
        return code, body

    def status(self):
        try:
            code, body = self.request("GET", "/sd")
        except (OSError, HttpError):
            # Try once more, on a new connection. The BMC closes a connection
            # that was idle for too long.
            code, body = self.request("GET", "/sd")
        for _ in range(5):
            if code != 409:
                break
            # The web server's own answer while another client is inside a
            # request to /sd: that passes
            time.sleep(1)
            code, body = self.request("GET", "/sd")
        if code == 401:
            fail("wrong password")
        if code == 308:
            fail("this BMC serves HTTPS only: leave out http://")
        if code == 404:
            fail("GET /sd: HTTP 404: this BMC has no SD card writer")
        if code != 200:
            fail(f"GET /sd: HTTP {code}")
        return json.loads(body)


def busy(st):
    """Why the slot cannot take a write, or None"""
    if not st["host_off"]:
        return "the host is not off"
    if st["state"] != "idle":
        return "another job has the slot: it is " + st["state"]
    return None


def refused(code, st, size, at):
    """Say why the BMC did not take the request that began at byte at"""
    # A failed result is this upload's only after a 500 or for a later
    # piece. Any other refusal started no job, so the result is an older one.
    if (code == 500 or at) and st["result"] == "failed" and st["size"] == size:
        if code == 500 and st["error"] == "upload ended early":
            # The BMC ended the write itself when it gave the upload up
            fail("the card took no data for 5 s and the BMC gave the upload up")
        fail(st["error"])
    if code == 500 and st["state"] != "idle" and st["size"] == size:
        fail(f"the card took no data for 5 s and the BMC gave the upload up; "
             f"its job is still {st['state']}")
    if (code == 409 and at and st["state"] != "idle" and st["result"] == "none"
            and st["size"] == size):
        # This upload's own write, which still waits for the piece
        fail(f"the BMC did not take the piece at byte {at}: another client was inside a "
             "request to /sd/write. The write waits a minute for the piece and then "
             "fails: write the image again")
    if busy(st):
        fail(busy(st))
    if code == 409:
        fail("the BMC turned the write down with the host off and the slot idle: another "
             "client is uploading or a host power operation was in progress (try again), "
             "the BMC's boot flash writer has a job (nor status in its shell shows it), "
             "or a host power off did not complete or the card writer did not start (see "
             "the BMC's log)")
    fail(f"POST /sd/write: HTTP {code}")


def main():
    p = argparse.ArgumentParser(
        description="Write a raw image to the SD card slot of a WallaBMC board. "
                    "The host must be off. EVERYTHING ON THE CARD IS OVERWRITTEN.")
    p.add_argument("bmc", help="BMC address: https, or http when only port 80 answers, which needs --insecure")
    p.add_argument("image", help="raw image to write")
    pw = p.add_mutually_exclusive_group()
    pw.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                    help="BMC admin password (default $WALLABMC_PASSWORD, prompted for if neither)")
    pw.add_argument("--password-file", metavar="FILE",
                    help="file that holds the BMC admin password")
    p.add_argument("-k", "--insecure", action="store_true",
                   help="reach the BMC insecurely: over http, the password in the clear, or over https without "
                   "verifying the TLS certificate")
    p.add_argument("--cafile", help="CA certificate to verify the BMC against")
    p.add_argument("--pieces", type=int, default=0, metavar="BYTES",
                   help="send the image in requests of at most BYTES each, as a browser "
                        "has to (default: in one request)")
    args = p.parse_args()
    if args.pieces < 0:
        p.error("--pieces must be a number of bytes")
    try:
        url = bmc_url(args.bmc, args.insecure)
    except ValueError as e:
        p.error(str(e))

    crc = 0
    size = 0
    with open(args.image, "rb") as image:
        if args.password_file is not None:
            with open(args.password_file) as f:
                args.password = f.read().rstrip("\r\n")
        # Ask now: reading a large image for its CRC-32 takes a while
        if args.password is None:
            args.password = getpass.getpass("BMC password: ")
        while True:
            block = image.read(1024 * 1024)
            if not block:
                break
            crc = zlib.crc32(block, crc)
            size += len(block)
        if size == 0:
            fail(f"{args.image} is empty")
        print(f"{args.image}: {size} bytes, crc32 {crc:08x}")

        slot = Slot(Bmc(url, args.password, args.insecure, args.cafile))

        # Ask for the slot's state first, so that a wrong password, a host that
        # is on or a busy slot is reported before any of the image is sent
        st = slot.status()
        if busy(st):
            fail(busy(st))

        # Give every request a Content-Range, also the only request of an
        # image. Without one the BMC turns down a request of which it had to
        # drop a header, such as a Host of more than 47 characters.
        start = time.monotonic()
        image.seek(0)
        at = 0
        while at < size:
            n = min(args.pieces or size, size - at)
            code, _ = slot.request(
                "POST", "/sd/write", image, "application/octet-stream", CHUNK, 0,
                lambda sent, total, at=at: progress("Sending", at + sent, size), n,
                (f"Content-Range: bytes {at}-{at + n - 1}/{size}",))
            if code != 204:
                refused(code, slot.status(), size, at)
            at += n

    if sys.stdout.isatty():
        print()
    print(f"Sent in {time.monotonic() - start:.0f} s, the BMC reads the card back")

    while True:
        st = slot.status()
        # Idle, or another job has the slot by now. The status names no job:
        # one of this image's size is taken for this write, and the CRC-32
        # below then says whether the card holds this image
        if st["state"] == "idle" or st["size"] != size:
            break
        if st["stalled"]:
            fail(f"the BMC is still {st['state']} and has not moved for a while (stalled)")
        if st["state"] == "verifying":
            progress("Read back", st["done"], size)
        time.sleep(1)
    if sys.stdout.isatty():
        print()

    if st["state"] == "idle" and st["result"] == "none":
        fail("the BMC knows of no write: it has reset since it took the image")
    if st["size"] != size:
        fail("another job has run on the slot since this write, and the BMC keeps the "
             "result of its last job only: write the image again to be sure")
    if st["result"] != "ok":
        fail(st["error"])
    if st["crc32"] != f"{crc:08x}":
        fail(f"the BMC received an image with crc32 {st['crc32']}; "
             f"the file has crc32 {crc:08x}")
    print(f"ok, crc32 {crc:08x}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, HttpError, ValueError) as e:
        fail(str(e))
    except KeyboardInterrupt:
        fail("interrupted. The BMC gives up an upload whose sender has gone. It finishes "
             "a read-back that has begun: sd abort in its shell stops the read-back, and "
             "the card is then left without its sector 0")
