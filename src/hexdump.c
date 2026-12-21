/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * The hexdump shell command: show up to 256 bytes of a device that the
 * BMC takes with the host off, in hex. The writer of the device reads
 * them, on the thread that takes the device for a write: sd_peek() for
 * the SD card, nor_peek() for the boot flash. "hexdump write" has up to
 * 128 bytes written there the same way, with sd_poke() or nor_poke(),
 * and shows them. A device whose writer is not built has no subcommand.
 */
#include <zephyr/kernel.h>

#include <zephyr/shell/shell.h>
#include <zephyr/sys/util.h>
#include <ctype.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>

#include "main.h"
#include "nor.h"
#include "sd.h"

#define HEXDUMP_MAX	256	/* bytes in one dump */
#define HEXDUMP_LINE	16	/* bytes on a line of it */
#define HEXDUMP_WRITE_MAX 128	/* bytes in one write */

/* A full write at a 64-bit offset, typed like this, must fit the shell's line */
BUILD_ASSERT(CONFIG_SHELL_CMD_BUFF_SIZE >=
	     sizeof("hexdump write nor 18446744073709551615 128 ") + 2 * HEXDUMP_WRITE_MAX,
	     "SHELL_CMD_BUFF_SIZE too small for a hexdump write");

/* How a device is read: sd_peek(), nor_peek() */
typedef int (*hexdump_peek_t)(uint64_t offset, uint8_t *data, size_t len,
			      const char **error);
/* How it is written: sd_poke(), nor_poke() */
typedef int (*hexdump_poke_t)(uint64_t offset, const uint8_t *data, size_t len,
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

/*
 * "hexdump write <device> <offset> <count> [<hex digits>]": argv[0] is
 * the device, and argv[3] the rest of the line as it was typed
 * (SHELL_OPT_ARG_RAW).
 */
static int hexdump_write(const struct shell *sh, size_t argc, char **argv,
			 hexdump_poke_t poke)
{
	const char *hex = argc > 3 ? argv[3] : "";
	bool ok = number(argv[1]) && number(argv[2]);
	uint8_t data[HEXDUMP_WRITE_MAX];
	const char *error;
	size_t len, n = 0;
	uint64_t off;
	int err = 0;

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	off = ok ? shell_strtoull(argv[1], 0, &err) : 0;
	len = ok ? shell_strtoul(argv[2], 0, &err) : 0;
	if (!ok || err < 0 || len > HEXDUMP_WRITE_MAX) {
		shell_error(sh, "hexdump write %s: offset and count are decimal with no "
			    "leading 0, or 0x hex; count 0 to %d", argv[0], HEXDUMP_WRITE_MAX);
		return -EINVAL;
	}

	/* Pairs of hex digits, with or without blanks between the pairs */
	while (n < len) {
		while (isspace((unsigned char)*hex)) {
			hex++;
		}
		/* A line that the shell cut, or that lost characters, ends early */
		if (*hex == '\0') {
			shell_error(sh, "hexdump write %s: bytes announced %u, given %u; "
				    "a line holds %d characters", argv[0], (unsigned int)len,
				    (unsigned int)n, CONFIG_SHELL_CMD_BUFF_SIZE - 1);
			return -EINVAL;
		}
		/* Two hex digits, checked here: strtoul() takes a sign or a lone digit too */
		if (!isxdigit((unsigned char)hex[0]) || !isxdigit((unsigned char)hex[1])) {
			shell_error(sh, "hexdump write %s: byte %u of %u is not two hex "
				    "digits: '%.8s'", argv[0], (unsigned int)n + 1,
				    (unsigned int)len, hex);
			return -EINVAL;
		}
		data[n] = strtoul((char[]){ hex[0], hex[1], '\0' }, NULL, 16);
		hex += 2;
		n++;
	}

	while (isspace((unsigned char)*hex)) {
		hex++;
	}
	if (*hex != '\0') {
		shell_error(sh, "hexdump write %s: more than the %u bytes announced",
			    argv[0], (unsigned int)len);
		return -EINVAL;
	}

	if (len == 0) {
		shell_print(sh, "hexdump write %s: 0 bytes, nothing written", argv[0]);
		return 0;
	}

	err = poke(off, data, len, &error);
	if (err < 0) {
		shell_error(sh, "hexdump write %s failed: %s (err=%d)", argv[0], error, err);
		return err;
	}

	/* They have been read back and compared */
	shell_print(sh, "%s: wrote %u bytes at 0x%llx", argv[0], (unsigned int)len, off);
	hexdump_print(sh, off, data, len);

	return 0;
}

static int cmd_hexdump_sd(const struct shell *sh, size_t argc, char **argv)
{
	return hexdump_show(sh, argc, argv, sd_peek);
}

static int cmd_hexdump_write_sd(const struct shell *sh, size_t argc, char **argv)
{
	return hexdump_write(sh, argc, argv, sd_poke);
}

static int cmd_hexdump_nor(const struct shell *sh, size_t argc, char **argv)
{
	return hexdump_show(sh, argc, argv, nor_peek);
}

static int cmd_hexdump_write_nor(const struct shell *sh, size_t argc, char **argv)
{
	return hexdump_write(sh, argc, argv, nor_poke);
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_hexdump_write_cmds,
	SHELL_COND_CMD_ARG(CONFIG_APP_SD, sd, NULL,
		      "Write up to " STRINGIFY(HEXDUMP_WRITE_MAX) " bytes to the SD card, "
		      "read them back and show them.\n"
		      "Usage: hexdump write sd <byte offset> <count> [<hex digits>]\n"
		      "Offset and count are decimal or 0x hex.\n"
		      "As many pairs of digits as <count> says: a1b2c3d4 or a1 b2 c3 d4",
		      cmd_hexdump_write_sd, 3, SHELL_OPT_ARG_RAW),
	SHELL_COND_CMD_ARG(CONFIG_APP_NOR, nor, NULL,
		      "Write up to " STRINGIFY(HEXDUMP_WRITE_MAX) " bytes to the boot flash, "
		      "read them back and show them.\n"
		      "Usage: hexdump write nor <byte offset> <count> [<hex digits>]\n"
		      "Offset and count are decimal or 0x hex.\n"
		      "As many pairs of digits as <count> says: a1b2c3d4 or a1 b2 c3 d4\n"
		      "A sector in which a bit must go back to 1 is erased and written again.",
		      cmd_hexdump_write_nor, 3, SHELL_OPT_ARG_RAW),
	SHELL_SUBCMD_SET_END
);

SHELL_STATIC_SUBCMD_SET_CREATE(sub_hexdump_cmds,
	SHELL_COND_CMD_ARG(CONFIG_APP_SD, sd, NULL,
		      "Show up to " STRINGIFY(HEXDUMP_MAX) " bytes of the SD card in hex, "
		      STRINGIFY(HEXDUMP_MAX) " by default.\n"
		      "Usage: hexdump sd <byte offset> [<bytes>], decimal or 0x hex",
		      cmd_hexdump_sd, 2, 1),
	SHELL_COND_CMD_ARG(CONFIG_APP_NOR, nor, NULL,
		      "Show up to " STRINGIFY(HEXDUMP_MAX) " bytes of the boot flash in hex, "
		      STRINGIFY(HEXDUMP_MAX) " by default.\n"
		      "Usage: hexdump nor <byte offset> [<bytes>], decimal or 0x hex",
		      cmd_hexdump_nor, 2, 1),
	SHELL_CMD(write, &sub_hexdump_write_cmds,
		  "Write up to " STRINGIFY(HEXDUMP_WRITE_MAX) " bytes to a host device",
		  NULL),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(hexdump, &sub_hexdump_cmds,
		   "Show or write bytes of a host device in hex; the host must be off", NULL);
