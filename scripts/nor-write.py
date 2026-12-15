#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
Write an image to the host's boot flash through a WallaBMC board. The host
must be off. The flash is overwritten from --offset for the length of the
image, and the rest of it is kept.

    nor-write.py -k 192.0.2.10 fw.bin

The BMC is reached over HTTPS; one that serves no HTTPS is given as
http, which needs --insecure as the password then crosses the network in
the clear. The admin password is -p, --password-file, $WALLABMC_PASSWORD
or prompted for. The image is POSTed to /nor/write and the BMC writes it to the
flash as it arrives, a sector at a time, each read back. GET /nor says how that
went. bmc_upload.py, beside this script, is the HTTP client. docs/nor.md has
the rest.
"""
import argparse
import getpass
import json
import os
import re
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
    sys.exit("nor-write: " + msg)


class Flash:
    """Talk to the BMC's boot flash writer over one connection for all
    requests, because every TLS handshake keeps the BMC busy for about a
    second."""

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
            code, body = self.request("GET", "/nor")
        except (OSError, HttpError):
            # Try once more, on a new connection. The BMC closes a connection
            # that was idle for too long.
            code, body = self.request("GET", "/nor")
        for _ in range(5):
            if code != 409:
                break
            # The web server's own answer while another client is inside a
            # request to /nor: that passes
            time.sleep(1)
            code, body = self.request("GET", "/nor")
        if code == 401:
            fail("wrong password")
        if code == 308:
            fail("this BMC serves HTTPS only: leave out http://")
        if code == 404:
            fail("GET /nor: HTTP 404: this BMC has no boot flash writer")
        if code != 200:
            fail(f"GET /nor: HTTP {code}")
        return json.loads(body)


def busy(st):
    """Why the flash cannot take a write, or None"""
    if not st["host_off"]:
        return "the host is not off"
    if st["state"] != "idle":
        return "another job has the flash: it is " + st["state"]
    return None


def stopped(st):
    """How a write of this image failed, and how much of it the flash holds"""
    why = st["error"]
    if 0 < st["done"] < st["size"]:
        why += (f", after {st['done']} of {st['size']} bytes: the flash holds that much "
                "of the image")
    return why


def refused(code, st, size, offset, at):
    """Say why the BMC did not take the request that began at byte at"""
    # A failed result is this upload's only after a 500 or for a later
    # piece. Any other refusal started no job, so the result is an older one.
    mine = (st["size"], st["offset"]) == (size, offset)
    if (code == 500 or at) and st["result"] == "failed" and mine:
        if code == 500 and st["error"] == "upload ended early":
            # The BMC ended the write itself when it gave the upload up
            st = dict(st, error="the flash took no data for 5 s and the BMC gave the upload up")
        fail(stopped(st))
    if code == 500 and st["state"] != "idle" and mine:
        fail(f"the flash took no data for 5 s and the BMC gave the upload up; "
             f"its job is still {st['state']}")
    if code == 409 and at and st["state"] != "idle" and st["result"] == "none" and mine:
        # This upload's own write, which still waits for the piece
        fail(f"the BMC did not take the piece at byte {at}: another client was inside a "
             "request to /nor/write. The write waits a minute for the piece and then "
             "fails: write the image again")
    if busy(st):
        fail(busy(st))
    if code == 409:
        fail("the BMC turned the write down with the host off and the flash idle: another "
             "client is uploading or a host power operation was in progress (try again), "
             "the BMC's SD card writer has a job (sd status in its shell shows it), "
             "or a host power off did not complete or the boot flash writer did not start "
             "(see the BMC's log)")
    fail(f"POST /nor/write: HTTP {code}")


def number(text):
    """An offset as the BMC takes it"""
    if not re.fullmatch(r"0x[0-9a-fA-F]+|0|[1-9][0-9]*", text) or int(text, 0) >= 2 ** 64:
        raise argparse.ArgumentTypeError(
            f"{text}: want a decimal number with no leading zero, or a hexadecimal one "
            "behind 0x, below 2^64")
    return int(text, 0)


def main():
    p = argparse.ArgumentParser(
        description="Write an image to the host's boot flash through a WallaBMC board. "
                    "The host must be off. THE FLASH IS OVERWRITTEN from --offset for the "
                    "length of the image; the rest of it is kept.")
    p.add_argument("bmc", help="BMC address: https, or http when only port 80 answers, which needs --insecure")
    p.add_argument("image", help="image to write")
    pw = p.add_mutually_exclusive_group()
    pw.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                    help="BMC admin password (default $WALLABMC_PASSWORD, prompted for if neither)")
    pw.add_argument("--password-file", metavar="FILE",
                    help="file that holds the BMC admin password")
    p.add_argument("-k", "--insecure", action="store_true",
                   help="reach the BMC insecurely: over http, the password in the clear, or over https without "
                   "verifying the TLS certificate")
    p.add_argument("--cafile", help="CA certificate to verify the BMC against")
    p.add_argument("--offset", type=number, default=0, metavar="N",
                   help="where in the flash the image goes, in bytes: decimal, or "
                        "hexadecimal behind 0x (default: 0)")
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
        # Ask now, before any work is done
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
        print(f"{args.image}: {size} bytes, crc32 {crc:08x}, for 0x{args.offset:x}")

        flash = Flash(Bmc(url, args.password, args.insecure, args.cafile))

        # Ask for the flash's state first, so that a wrong password, a host
        # that is on or a busy flash is reported before any of the image is sent
        st = flash.status()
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
            code, _ = flash.request(
                "POST", f"/nor/write?offset={args.offset}", image,
                "application/octet-stream", CHUNK, 0,
                lambda sent, total, at=at: progress("Sending", at + sent, size), n,
                (f"Content-Range: bytes {at}-{at + n - 1}/{size}",))
            if code != 204:
                refused(code, flash.status(), size, args.offset, at)
            at += n

    if sys.stdout.isatty():
        print()
    print(f"Sent in {time.monotonic() - start:.0f} s")

    # The BMC has the image. Its job is over once the last sector is written.
    while True:
        st = flash.status()
        # Idle, or another job has the flash by now. The status names no
        # job: one of this image's size and offset is taken for this write,
        # and the CRC-32 below then says whether the flash holds this image
        if st["state"] == "idle" or (st["size"], st["offset"]) != (size, args.offset):
            break
        if st["stalled"]:
            fail(f"the BMC is still {st['state']} and has not moved for a while (stalled): "
                 "the flash driver does not return. Reset the BMC; until then it keeps "
                 "the flash and refuses host power on")
        time.sleep(1)

    if st["state"] == "idle" and st["result"] == "none":
        fail("the BMC knows of no write: it has reset since it took the image")
    if (st["size"], st["offset"]) != (size, args.offset):
        fail("another job has run on the flash since this write, and the BMC keeps the "
             "result of its last job only: write the image again to be sure")
    if st["result"] != "ok":
        fail(stopped(st))
    if st["crc32"] != f"{crc:08x}":
        fail(f"the BMC received an image with crc32 {st['crc32']}; "
             f"the file has crc32 {crc:08x}")
    print(f"ok, crc32 {crc:08x} ({st['sectors_written']} sectors written, "
          f"{st['sectors_unchanged']} unchanged)")


if __name__ == "__main__":
    try:
        main()
    except (OSError, HttpError, ValueError) as e:
        fail(str(e))
    except KeyboardInterrupt:
        fail("interrupted. The BMC gives up an upload whose sender has gone. The flash "
             "keeps the part of the image that was written: write the image again "
             "before the host is powered on. A write that has all of its data is "
             "finished: nor status in the BMC's shell says how it ended")
