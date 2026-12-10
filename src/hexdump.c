/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * The hexdump shell command: show up to 256 bytes of a device that the
 * BMC borrows from the host, in hex. The writer of the device reads
 * them, on the thread that takes the device for a write: sd_peek() for
 * the SD card.
 */
#include <zephyr/kernel.h>

#include <zephyr/shell/shell.h>
#include <zephyr/sys/util.h>
#include <ctype.h>
#include <errno.h>
#include <string.h>

#include "main.h"
#include "sd.h"

#define HEXDUMP_MAX	256	/* bytes in one dump */
#define HEXDUMP_LINE	16	/* bytes on a line of it */

/* How a device is read: sd_peek() */
typedef int (*hexdump_peek_t)(uint64_t offset, uint8_t *data, size_t len,
			      const char **error);

/* Decimal or 0x: a number with a leading 0 would be read as octal */
static bool number(const char *s)
{
	return isdigit((unsigned char)s[0]) &&
	       !(s[0] == '0' && isdigit((unsigned char)s[1]));
}

/*
 * 16 bytes to a line, laid out as shell_hexdump() does. Unlike there, a
 * line begins with the offset of its first byte as the command takes an
 * offset: all 64 bits of it, with 0x.
 */
static void hexdump_print(const struct shell *sh, uint64_t off, const uint8_t *data,
			  size_t len)
{
	static const char digits[] = "0123456789abcdef";

	for (size_t i = 0; i < len; i += HEXDUMP_LINE) {
		char hex[3 * HEXDUMP_LINE + 2];
		char text[HEXDUMP_LINE + 2];

		/* Blanks where a short last line has no bytes */
		memset(hex, ' ', sizeof(hex) - 1);
		memset(text, ' ', sizeof(text) - 1);
		hex[sizeof(hex) - 1] = '\0';
		text[sizeof(text) - 1] = '\0';

		for (size_t j = 0; j < MIN(len - i, HEXDUMP_LINE); j++) {
			/* One blank more in the middle of the line */
			size_t gap = j >= HEXDUMP_LINE / 2;
			uint8_t c = data[i + j];

			hex[3 * j + gap + 1] = digits[c >> 4];
			hex[3 * j + gap + 2] = digits[c & 0xf];
			text[j + gap] = isprint(c) ? c : '.';
		}

		shell_print(sh, "0x%08llx:%s |%s|", off + i, hex, text);
	}
}

/* "hexdump <device> <offset> [<bytes>]": argv[0] is the device */
static int hexdump_show(const struct shell *sh, size_t argc, char **argv,
			hexdump_peek_t peek)
{
	bool ok = number(argv[1]) && (argc < 3 || number(argv[2]));
	uint8_t data[HEXDUMP_MAX];
	const char *error;
	uint64_t off;
	size_t len;
	int err = 0;

	/* A device's lock is set up when the boot has finished */
	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	off = ok ? shell_strtoull(argv[1], 0, &err) : 0;
	len = ok && argc > 2 ? shell_strtoul(argv[2], 0, &err) : HEXDUMP_MAX;
	if (!ok || err < 0 || len == 0 || len > HEXDUMP_MAX) {
		shell_error(sh, "hexdump %s: offset and bytes are decimal with no leading 0, "
			    "or 0x hex; bytes 1 to %d", argv[0], HEXDUMP_MAX);
		return -EINVAL;
	}

	err = peek(off, data, len, &error);
	if (err < 0) {
		shell_error(sh, "hexdump %s failed: %s (err=%d)", argv[0], error, err);
		return err;
	}

	shell_print(sh, "%s: %u bytes at 0x%llx", argv[0], (unsigned int)len, off);
	hexdump_print(sh, off, data, len);

	return 0;
}

static int cmd_hexdump_sd(const struct shell *sh, size_t argc, char **argv)
{
	return hexdump_show(sh, argc, argv, sd_peek);
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_hexdump_cmds,
	SHELL_CMD_ARG(sd, NULL,
		      "Show up to " STRINGIFY(HEXDUMP_MAX) " bytes of the SD card in hex, "
		      STRINGIFY(HEXDUMP_MAX) " by default.\n"
		      "Usage: hexdump sd <byte offset> [<bytes>], decimal or 0x hex",
		      cmd_hexdump_sd, 2, 1),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(hexdump, &sub_hexdump_cmds,
		   "Show bytes of a host device in hex; the host must be off", NULL);
