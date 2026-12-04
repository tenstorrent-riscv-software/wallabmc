#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Write a raw image to the SD card slot of a WallaBMC board. Everything
# on the card is overwritten. README.md, "Writing an SD card", has the
# command, and docs/sd-card.md the rest.
#
# The image is the body of a POST to /sd/write, which the BMC writes to
# the card as it arrives: of one request or, with --pieces, of several
# that each have a Content-Range, as a browser has to send it. The
# answer says that the card has the image, and GET /sd then how the
# read-back of the card ends. The host must be off. bmc_upload.py,
# beside this script, does the sending, as it does for fw-upload.py.

import argparse
import getpass
import json
import sys
import time
import urllib.parse
import zlib

# No __pycache__ beside the scripts for the module that this one imports
sys.dont_write_bytecode = True
from bmc_upload import CHUNK, Bmc, HttpError  # noqa: E402

# What a request to the BMC can die of
NETERR = (OSError, HttpError, ValueError)


class Slot(Bmc):
    """The BMC, and one connection to it that is kept for GET /sd: no TLS
    handshake, which stops the BMC for a moment, for every look at a job."""
    keep = None

    def status(self):
        for attempt in (0, 1):
            try:
                if self.keep is None:
                    self.keep = self.connect()
                code, _, body, _ = self.send(self.keep, "GET", "/sd", close=False)
            except NETERR:
                # The BMC closes a connection that was idle for too long
                if self.keep is not None:
                    self.keep.close()
                self.keep = None
                if attempt:
                    raise
                continue
            if code == 401:
                fail("wrong password")
            if code != 200:
                fail("GET /sd: HTTP %d: has this BMC the SD card writer?"
                     % code)
            return json.loads(body)


# A line of progress stands unfinished on the terminal; when the last
# line went to something that is no terminal
OPEN = [False]
QUIET = [0.0]


def fail(msg):
    if OPEN[0]:
        print()
    print("sd-write: " + msg, file=sys.stderr)
    sys.exit(1)


def progress(what, done, size, start, last=False):
    rate = done / 1024 / max(time.monotonic() - start, 0.001)
    line = "%s %d of %d bytes, %d%%, %d KB/s" % (
        what, done, size, done * 100 // size, rate)
    if sys.stdout.isatty():
        print("\r" + line + "   ", end="\n" if last else "", flush=True)
        OPEN[0] = not last
    elif last or time.monotonic() - QUIET[0] >= 30:
        # A log gets a line every 30 s, not one a second
        QUIET[0] = time.monotonic()
        print(line, flush=True)


def upload(bmc, image, size, verify, pieces):
    """POST the image. Returns the HTTP status and the BMC's status of the
    slot, or (None, None) where the connection died without an answer."""
    start = time.monotonic()
    shown = [start]

    def sent(done, total):
        if time.monotonic() - shown[0] >= 1 or done == total:
            shown[0] = time.monotonic()
            progress("sent", done, total, start, done == total)

    try:
        code, _, body = bmc.upload("/sd/write" if verify else "/sd/write?verify=0",
                                   image, size, CHUNK, pieces, 0, sent)
    except (OSError, HttpError):
        code, body = None, b""
    if OPEN[0]:
        print()
        OPEN[0] = False
    if code is None:
        return None, None
    try:
        return code, json.loads(body)
    except ValueError:
        return code, None


def main():
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Write a raw image to the SD card slot of a WallaBMC "
                    "board. The host must be off. EVERYTHING ON THE CARD "
                    "IS OVERWRITTEN.",
        epilog="Example: sd-write.py -k --password-file pw.txt 192.0.2.10 "
               "os.img. README.md, \"Writing an SD card\", says more, and "
               "docs/sd-card.md the rest.")
    ap.add_argument("-k", "--insecure", action="store_true",
                    help="do not check the BMC's TLS certificate")
    ap.add_argument("--cafile", metavar="F",
                    help="CA certificate to check the BMC's against")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the read-back of the card")
    ap.add_argument("--pieces", type=int, default=0, metavar="BYTES",
                    help="send the image in requests of at most BYTES, each "
                         "with a Content-Range (default: in one request)")
    ap.add_argument("--password-file", metavar="F",
                    help="file with the admin password (default: ask)")
    ap.add_argument("bmc", metavar="BMC",
                    help="host name or address; https unless it starts "
                         "with http://")
    ap.add_argument("image", metavar="IMAGE")
    args = ap.parse_args()

    # Anything else would be spoken to in the clear, the password with it
    u = urllib.parse.urlsplit(args.bmc if "://" in args.bmc
                              else "https://" + args.bmc)
    if u.scheme not in ("http", "https") or not u.hostname:
        ap.error("%s: BMC is a host name or address, or http[s]://host[:port]"
                 % args.bmc)

    if args.password_file:
        with open(args.password_file) as f:
            password = f.read().rstrip("\r\n")
    else:
        password = getpass.getpass("admin password: ")
    if args.pieces < 0:
        ap.error("--pieces is a number of bytes")
    bmc = Slot(u.geturl(), password, args.insecure, args.cafile)

    crc = 0
    size = 0
    with open(args.image, "rb") as image:
        while True:
            piece = image.read(1024 * 1024)
            if not piece:
                break
            crc = zlib.crc32(piece, crc)
            size += len(piece)
        if size == 0:
            fail("%s is empty" % args.image)
        print("%s: %d bytes, crc32 %08x" % (args.image, size, crc))

        # Before the image goes: the BMC turns a write down only once its
        # body is on the way
        st = bmc.status()
        if not st["host_off"]:
            fail("the host is not off")
        if st["state"] != "idle":
            fail("another job has the slot: it is %s%s" % (
                st["state"], " (stalled)" if st["stalled"] else ""))
        print("%s: sending to %s" % (st["slot"], bmc.host))

        image.seek(0)
        code, st = upload(bmc, image, size, not args.no_verify, args.pieces)

    if code is None:
        # No answer: what the BMC made of the job is all there is to know
        st = bmc.status()
        if st["state"] == "idle" and st["result"] == "failed" and \
                st["size"] == size:
            fail(st["error"])
        fail("the connection was lost while the image was sent; the BMC's "
             "slot is now %s" % st["state"])
    if code == 401:
        fail("wrong password")
    if st is None:
        # An answer without the status of the slot: the web server's own
        # 409 while another upload has this resource, or one cut short
        st = bmc.status()
    if code == 409:
        if not st["host_off"]:
            fail("the host is not off")
        if st["state"] != "idle":
            fail("another job has the slot: it is %s%s" % (
                st["state"], " (stalled)" if st["stalled"] else ""))
        fail("the BMC turned the write down with the host off and the slot "
             "idle: a host power off that did not complete leaves it so "
             "(see the BMC's log)")
    if code in (413, 500) and st["result"] == "failed":
        # The job this request started, and what it ended with
        fail(st["error"])
    if code == 503 and st["state"] != "idle":
        fail("the card took no data for 5 s and the BMC gave the upload "
             "up; its job was %s then" % st["state"])
    if code == 503:
        fail("a host power operation is in progress (try again), or the SD "
             "slot failed to start (see the BMC's log)")
    if code not in (200, 202):
        fail("POST /sd/write: HTTP %d" % code)

    # The card has the image; a read-back goes on in the BMC
    start = time.monotonic()
    misses = 0
    while st["state"] != "idle":
        if st["stalled"]:
            fail("the BMC is still %s (stalled)" % st["state"])
        if st["state"] == "verifying":
            progress("verified", st["done"], size, start)
        time.sleep(1)
        try:
            st = bmc.status()
            misses = 0
        except NETERR:
            # One lost poll is not a lost write
            misses += 1
            if misses > 5:
                raise
    if OPEN[0]:
        print()
        OPEN[0] = False

    if st["result"] == "none":
        fail("the BMC knows of no write: it has reset since it took the image")
    if st["result"] != "ok":
        fail(st["error"])
    if st["size"] != size or st["crc32"] != "%08x" % crc:
        fail("the BMC wrote %d bytes, crc32 %s; the image has %d, crc32 %08x"
             % (st["size"], st["crc32"], size, crc))

    print("ok, crc32 %08x%s" % (crc, "" if not args.no_verify
                                else " (not read back)"))


if __name__ == "__main__":
    try:
        main()
    except NETERR as e:
        fail(str(e))
    except KeyboardInterrupt:
        fail("interrupted; the BMC drops an upload whose sender has gone, "
             "but finishes a read-back: sd abort stops it")
