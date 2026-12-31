/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Test data for sd fill and nor fill: see test_data.h.
 *
 * The random data is made a 4 KiB page at a time. A page is 1024 words,
 * little-endian: the states of an xorshift32 generator that starts from
 * the seed, each XORed with a constant of the page's own, its number
 * times an odd number. So no two pages, and no two 512-byte sectors or
 * 256-byte flash pages, hold the same bytes, and any page can be made
 * without the ones before it.
 */
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "test_data.h"

#define TD_PAGE		4096
#define TD_HEADER	512
#define TD_MAGIC	"WallaBMC fill image 1\n"

static uint32_t td_first(uint32_t seed)
{
	uint32_t x = seed * 0x2545f491u ^ 0xa5a5a5a5u;

	/* xorshift32 stays at 0 once there */
	return x != 0 ? x : 1;
}

static uint32_t td_next(uint32_t x)
{
	x ^= x << 13;
	x ^= x >> 17;
	x ^= x << 5;

	return x;
}

static void td_random(uint32_t seed, uint64_t off, uint8_t *dst, size_t len)
{
	while (len > 0) {
		uint32_t mask = (uint32_t)(off / TD_PAGE) * 0x9e3779b1u;
		size_t in = off % TD_PAGE;
		uint32_t x = td_first(seed);

		/* The state for the word that off is in: one step per word */
		for (size_t j = 0; j <= in / 4; j++) {
			x = td_next(x);
		}

		while (in < TD_PAGE && len > 0) {
			uint32_t w = x ^ mask;

			for (size_t b = in % 4; b < 4 && len > 0; b++) {
				*dst++ = (uint8_t)(w >> (8 * b));
				in++;
				off++;
				len--;
			}
			x = td_next(x);
		}
	}
}

int test_data_parse(struct test_data *td, uint64_t size, const char *pattern,
		    const char *seed, const char **error)
{
	char *end;

	memset(td, 0, sizeof(*td));
	td->size = size;

	if (strcmp(pattern, "walking") == 0) {
		td->kind = TEST_DATA_WALKING;
	} else if (strcmp(pattern, "random") == 0) {
		td->kind = TEST_DATA_RANDOM;
	} else if (strcmp(pattern, "named") == 0) {
		td->kind = TEST_DATA_NAMED;
	} else if (strlen(pattern) == 2 && isxdigit((unsigned char)pattern[0]) &&
		   isxdigit((unsigned char)pattern[1])) {
		td->kind = TEST_DATA_BYTE;
		td->byte = (uint8_t)strtoul(pattern, NULL, 16);
	} else {
		*error = "the pattern is two hex digits, walking, random or named";
		return -EINVAL;
	}

	if (td->kind == TEST_DATA_RANDOM || td->kind == TEST_DATA_NAMED) {
		unsigned long long n;

		if (seed == NULL) {
			*error = "random and named take a seed";
			return -EINVAL;
		}
		n = strtoull(seed, &end, 10);
		if (!isdigit((unsigned char)seed[0]) || *end != '\0' || n > UINT32_MAX) {
			*error = "the seed is a number from 0 to 4294967295";
			return -EINVAL;
		}
		td->seed = (uint32_t)n;
	} else if (seed != NULL) {
		*error = "only random and named take a seed";
		return -EINVAL;
	}

	if (td->kind == TEST_DATA_NAMED && size < TD_HEADER) {
		*error = "named takes 512 bytes or more";
		return -EINVAL;
	}

	return 0;
}

void test_data_make(const struct test_data *td, uint64_t off, uint8_t *dst, size_t len)
{
	switch (td->kind) {
	case TEST_DATA_BYTE:
		memset(dst, td->byte, len);
		break;
	case TEST_DATA_WALKING:
		for (size_t i = 0; i < len; i++) {
			dst[i] = 0x11 << ((off + i) % 4);
		}
		break;
	case TEST_DATA_NAMED:
		if (off < TD_HEADER) {
			char text[80];
			int n;

			/* What test-sd.py --check-card reads, then zeros to 512 bytes */
			n = snprintf(text, sizeof(text), TD_MAGIC "size=%llu seed=%u\n",
				     (unsigned long long)td->size, td->seed);
			for (; len > 0 && off < TD_HEADER; off++, len--) {
				*dst++ = off < (uint64_t)n ? text[off] : 0;
			}
		}
		td_random(td->seed, off, dst, len);
		break;
	case TEST_DATA_RANDOM:
		td_random(td->seed, off, dst, len);
		break;
	default:
		break;
	}
}
