#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
Upload a firmware image to a WallaBMC with a Redfish HTTP push update.

    fw-upload.py -k 10.0.0.1 build/wallabmc/zephyr/zephyr.signed.bin

The BMC is reached over HTTPS; one that serves no HTTPS, such as the P550's,
is http, which needs --insecure as the password then crosses the
network in the clear. The image is POSTed over HTTP/1.1 to the
UpdateService's HttpPushUri, written to the socket in pieces of --chunk
bytes. Over TLS each piece becomes one TLS record, so --chunk bounds the
record size the BMC has to buffer, which is what MBEDTLS_SSL_IN_CONTENT_LEN
sizes. Only the standard library is used.
bmc_upload.py, beside this script, is the HTTP client.
"""
import argparse
import getpass
import json
import os
import struct
import sys
import time

# No __pycache__ beside the scripts for the module that this one imports
sys.dont_write_bytecode = True
from bmc_upload import CHUNK, TLS_MAX_RECORD, Bmc, HttpError, bmc_url  # noqa: E402

# MCUboot image_header: magic, load_addr, hdr_size, protect_tlv_size, img_size,
# flags, version (major, minor, revision, build), pad
IMAGE_HEADER = struct.Struct("<IIHHIIBBHII")
IMAGE_MAGIC = 0x96f3b83d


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
    p.add_argument("url", help="BMC address: https, or http when only port 80 answers, which needs --insecure")
    p.add_argument("image", help="firmware image, the build's zephyr.signed.bin")
    p.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                   help="BMC admin password (default $WALLABMC_PASSWORD, prompted for if neither)")
    p.add_argument("-k", "--insecure", action="store_true",
                   help="reach the BMC insecurely: over http, the password in the clear, or over https without "
                   "verifying the TLS certificate")
    p.add_argument("--cafile", help="CA certificate to verify the BMC against")
    p.add_argument("-c", "--chunk", type=int, default=CHUNK, metavar="BYTES",
                   help=f"bytes per socket write, and so per TLS record (default {CHUNK}, "
                        f"max {TLS_MAX_RECORD})")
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
        url = bmc_url(args.url, args.insecure, "; an upload path goes in --uri")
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
        if status != 204:
            # The upload stops where the BMC turns the image down
            text = body.decode("utf-8", "replace").strip()
            sys.exit(f"\nupload failed: HTTP {status}" + (f": {text}" if text else ""))
        if not args.quiet:
            print(f"\rUploaded {len(image)} bytes in {time.monotonic() - start:.1f}s" + " " * 20)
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
