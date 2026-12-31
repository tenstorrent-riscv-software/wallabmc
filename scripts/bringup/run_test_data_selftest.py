#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""run_test_data_selftest.py [--cc CC]

Check that src/test_data.c, which makes the test data of sd fill and nor
fill on the BMC, makes the bytes that test_data() of test-sd.py makes:
the bytes that board-test.py, test-sd.py --check-card and the simulated
boards take a card or a flash to hold. The simulated boards make their
data with test_data() too, so their self-tests cannot see the two
differ.

The C file is built for this computer with a small driver around it,
which reads cases on its stdin and answers each with what
test_data_parse() says and the bytes that test_data_make() makes, those
made in pieces of a given size, as a writer asks for them. The cases are
every pattern, seeds at both ends, offsets on both sides of the named
header's end and of the 4 KiB pages, an offset past 2^44 where the page
number wraps, and the shell's patterns and seeds that are refused.

It needs a C compiler, cc or --cc. It tests the generator, not the
writers.
"""
import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "..", "src")

DRIVER = r"""
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "test_data.h"

/* A case a line: size, pattern, 1 and a seed or 0 and -, offset, length, piece */
int main(void)
{
	char pattern[64], seed[64];
	unsigned long long size, off, len, piece;
	int has;

	while (scanf("%llu %63s %d %63s %llu %llu %llu", &size, pattern, &has, seed, &off, &len,
		     &piece) == 7) {
		struct test_data td;
		const char *error = NULL;
		uint8_t *buf;

		if (test_data_parse(&td, size, pattern, has ? seed : NULL, &error) != 0) {
			printf("E %s\n", error);
			continue;
		}
		buf = malloc(len ? len : 1);
		for (unsigned long long at = 0; at < len; at += piece) {
			test_data_make(&td, off + at, buf + at, len - at < piece ? len - at : piece);
		}
		printf("D ");
		for (unsigned long long i = 0; i < len; i++) {
			printf("%02x", buf[i]);
		}
		printf("\n");
		free(buf);
	}
	return 0;
}
"""


def kit():
    spec = importlib.util.spec_from_file_location("test_sd", os.path.join(HERE, "test-sd.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cases():
    """(size, pattern, seed or None, offset, length, piece)"""
    out = []
    # What the shell may type that is refused, and the edges of what is taken
    for size, pattern, seed in [(1 << 20, "zz", None), (1 << 20, "a", None), (1 << 20, "fff", None),
                                (1 << 20, "FF", None), (1 << 20, "ff", "1"), (1 << 20, "walking", "1"),
                                (1 << 20, "random", None), (1 << 20, "random", "4294967296"),
                                (1 << 20, "random", "-1"), (1 << 20, "random", "+1"), (1 << 20, "random", "1x"),
                                (1 << 20, "random", "0x10"), (1 << 20, "named", None),
                                (511, "named", "1"), (512, "named", "1"), (511, "random", "1")]:
        out.append((size, pattern, seed, 0, 16, 16))
    offsets = [0, 1, 2, 3, 4, 5, 509, 510, 511, 512, 513, 514, 515, 4092, 4093, 4095, 4096, 4097, 8191, 8192,
               12290]
    kinds = [("00", None), ("ff", None), ("5A", None), ("walking", None), ("random", "0"), ("random", "1"),
             ("random", "4294967295"), ("random", "12345"), ("named", "0"), ("named", "4294967295")]
    for pattern, seed in kinds:
        for off in offsets:
            for n in (1, 7, 600, 4100):
                for piece in sorted({n, 3, 511, 4096}):
                    out.append((1 << 20, pattern, seed, off, n, piece))
        # A size of more than 32 bits in the header, and pages past 2^32 of them
        for off in (0, (1 << 44) - 3, (1 << 44) + 4094):
            out.append(((1 << 45) + 512, pattern, seed, off, 4200, 1000))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1].replace("\n", " "))
    parser.add_argument("--cc", default=os.environ.get("CC", "cc"), help="the C compiler (default: $CC or cc)")
    args = parser.parse_args()
    if not shutil.which(args.cc):
        print(f"{args.cc}: no such C compiler: give one with --cc", file=sys.stderr)
        return 2
    sd = kit()
    tmp = tempfile.mkdtemp(prefix="test-data-selftest-")
    try:
        driver = os.path.join(tmp, "driver.c")
        exe = os.path.join(tmp, "driver")
        with open(driver, "w") as f:
            f.write(DRIVER)
        subprocess.run([args.cc, "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-I", SRC, "-o", exe,
                        driver, os.path.join(SRC, "test_data.c")], check=True)
        todo = cases()
        lines = "".join(f"{size} {pattern} {int(seed is not None)} {seed or '-'} {off} {n} {piece}\n"
                        for size, pattern, seed, off, n, piece in todo)
        answers = subprocess.run([exe], input=lines, capture_output=True, text=True, check=True).stdout.splitlines()
    finally:
        shutil.rmtree(tmp)
    if len(answers) != len(todo):
        print(f"the driver answered {len(answers)} of {len(todo)} cases", file=sys.stderr)
        return 1
    bad = 0
    for (size, pattern, seed, off, n, piece), got in zip(todo, answers):
        error = sd.test_data_parse(size, pattern, seed)
        want = f"E {error}" if error else "D " + sd.test_data(pattern, size, int(seed or 0), off, n).hex()
        if got != want:
            bad += 1
            if bad <= 5:
                at = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
                print(f"FAIL size {size} {pattern} seed {seed} off {off} len {n} in pieces of {piece}: C says "
                      f"{got[max(0, at - 8):at + 24]!r}..., test-sd.py {want[max(0, at - 8):at + 24]!r}...")
    print(f"=== {len(todo) - bad} of {len(todo)} cases the same in C and in test-sd.py")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
