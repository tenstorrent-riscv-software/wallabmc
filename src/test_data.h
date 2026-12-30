/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Test data that the BMC makes itself, for the sd fill and nor fill
 * jobs of the board validation build: the same bytes for the same
 * pattern, seed and offset every time, so that a script can know what a
 * card or a flash holds without sending it. test_data() in
 * scripts/bringup/test-sd.py makes the same bytes, which
 * scripts/bringup/run_test_data_selftest.py checks.
 */
#ifndef __TEST_DATA_H__
#define __TEST_DATA_H__

#include <stddef.h>
#include <stdint.h>

enum test_data_kind {
	TEST_DATA_NONE,		/* no test data: the job's image comes from its caller */
	TEST_DATA_BYTE,		/* one byte throughout */
	TEST_DATA_WALKING,	/* 11 22 44 88 over and over */
	TEST_DATA_RANDOM,	/* pseudo-random, from a seed */
	TEST_DATA_NAMED,	/* the same, with a header in its first 512 bytes */
};

struct test_data {
	uint8_t kind;		/* enum test_data_kind */
	uint8_t byte;		/* TEST_DATA_BYTE's */
	uint32_t seed;		/* TEST_DATA_RANDOM's and TEST_DATA_NAMED's */
	uint64_t size;		/* image bytes, which TEST_DATA_NAMED's header gives */
};

/*
 * Read a pattern as the shell gives it: two hex digits, walking, or
 * random or named with a decimal seed. Returns 0, or -EINVAL with
 * *error set.
 */
int test_data_parse(struct test_data *td, uint64_t size, const char *pattern,
		    const char *seed, const char **error);

/* Make the len bytes of the image at offset off */
void test_data_make(const struct test_data *td, uint64_t off, uint8_t *dst, size_t len);

#endif /* __TEST_DATA_H__ */
