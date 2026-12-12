/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Shell commands for the board validation build (snippets/board-test),
 * which scripts/bringup/board-test.py drives: loops through the links to
 * the host that nothing on the board answers while the socket is empty,
 * or two consoles wired to each other, each taking the link as a client
 * would, the chain and its mux or the console's mux, and giving it
 * back; a NOR flash's identity, a read of it at a clock rate of the
 * caller's choosing, and the whole of it erased, written and read back.
 * Not for a production image.
 */

#include <zephyr/kernel.h>
#include <zephyr/shell/shell.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/spi.h>
#include <zephyr/drivers/uart.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "jtag.h"
#include "console_logger.h"
#include "muxes.h"

#ifdef CONFIG_JTAG

static struct jtag *jtag_by_name(const char *name)
{
	for (unsigned int n = 0; n < NJTAG; n++) {
		struct jtag *jtag = jtag_get_node(n);

		if (jtag && jtag->enabled && !strcmp(jtag->name, name))
			return jtag;
	}

	return NULL;
}

/*
 * jtag loop <chain> <tck|tms|tdi|trst> [bits] [delay-us]: with the line
 * jumpered to TDO at the far end, drive a pattern out as the bit-bang
 * does, as fast as the GPIOs go, or a delay apart, and read each bit
 * back on TDO.
 */
static int cmd_jtag_loop(const struct shell *sh, size_t argc, char **argv)
{
	struct jtag *jtag = jtag_by_name(argv[1]);
	const struct gpio_dt_spec *line;
	unsigned long bits = argc > 3 ? strtoul(argv[3], NULL, 10) : 1000;
	unsigned long delay = argc > 4 ? strtoul(argv[4], NULL, 10) : 0;
	unsigned long wrong = 0, first = 0;
	uint32_t lfsr = 0xACE1, start, cycles;
	uint64_t us;
	int invert;

	if (!jtag) {
		shell_error(sh, "No chain %s", argv[1]);
		return -ENOENT;
	}
	if (!strcmp(argv[2], "tck")) {
		line = &jtag->tck;
	} else if (!strcmp(argv[2], "tms")) {
		line = &jtag->tms;
	} else if (!strcmp(argv[2], "tdi")) {
		line = &jtag->tdi;
	} else if (!strcmp(argv[2], "trst")) {
		if (!jtag->trst.port) {
			shell_error(sh, "%s has no TRST", jtag->name);
			return -ENOENT;
		}
		line = &jtag->trst;
	} else {
		shell_error(sh, "The line is tck, tms, tdi or trst");
		return -EINVAL;
	}
	if (bits == 0 || bits > 100000 || delay > 1000 || bits * delay > 2000000) {
		shell_error(sh, "Up to 100000 bits, up to 1000 us apart, 2 s in all");
		return -EINVAL;
	}

	if (!jtag_port_claim(jtag)) {
		shell_error(sh, "%s has a client", jtag->name);
		return -EBUSY;
	}
	if (!jtag_mux_claim(jtag)) {
		jtag_port_release(jtag);
		shell_error(sh, "%s: mux %s could not be held", jtag->name,
			    jtag->mux_label);
		return -EBUSY;
	}
	jtag_pins_enable(jtag);

	/* TDO reads the level; a line that is active low drives the opposite of its value */
	invert = (line->dt_flags & GPIO_ACTIVE_LOW) ? 1 : 0;
	start = k_cycle_get_32();
	for (unsigned long i = 0; i < bits; i++) {
		int bit = lfsr & 1;

		lfsr = (lfsr >> 1) ^ (-(lfsr & 1) & 0xB400);
		gpio_pin_set_dt(line, bit);
		if (delay)
			k_busy_wait(delay);
		if (gpio_pin_get_dt(&jtag->tdo) != (bit ^ invert)) {
			if (wrong++ == 0)
				first = i;
		}
	}
	cycles = k_cycle_get_32() - start;

	jtag_pins_disable(jtag);
	jtag_mux_release(jtag);
	jtag_port_release(jtag);

	us = (uint64_t)cycles * 1000000 / sys_clock_hw_cycles_per_sec();
	if (wrong)
		shell_print(sh, "%s %s: %lu bits, %lu wrong, first at bit %lu, %u us", jtag->name,
			    argv[2], bits, wrong, first, (unsigned int)us);
	else
		shell_print(sh, "%s %s: %lu bits, 0 wrong, %u us", jtag->name, argv[2], bits,
			    (unsigned int)us);
	return wrong ? -EIO : 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_jtag_cmds,
	SHELL_CMD_ARG(loop, NULL,
		      "<chain> <tck|tms|tdi|trst> [bits] [delay-us]: the line jumpered to TDO, "
		      "a pattern driven out and read back", cmd_jtag_loop, 3, 2),
	SHELL_SUBCMD_SET_END);
SHELL_CMD_REGISTER(jtag, &sub_jtag_cmds, "JTAG chain tests", NULL);

#endif /* CONFIG_JTAG */

#ifdef CONFIG_APP_CONSOLE_LOGGER

/*
 * console loop <console> <baud> [bytes] [to] [passes]: with the UART's TX
 * jumpered to its RX at the far end, or wired to the RX of the console
 * "to", send a pattern at the baud rate through the console's own path,
 * the ISR's TX and RX and the logger's ring, and read it back from the
 * receiving console's ring, as many times as passes says; the totals
 * are printed, with the receiving UART's error flags, overrun and the
 * rest, when it raised any. The baud rates are put back afterwards.
 */
static int cmd_console_loop(const struct shell *sh, size_t argc, char **argv)
{
	static uint8_t pattern[256], back[256];
	struct console *c = console_find(argv[1]);
	struct console *to = argc > 4 ? console_find(argv[4]) : c;
	unsigned long baud = strtoul(argv[2], NULL, 10);
	unsigned long n = argc > 3 ? strtoul(argv[3], NULL, 10) : 64;
	unsigned long passes = argc > 5 ? strtoul(argv[5], NULL, 10) : 1;
	unsigned long sent = 0, back_n = 0;
	bool to_mux = false, to_baud = false;
	char errs[48] = "";
	int err = 0;
	uint64_t pos;
	uint32_t saved, saved_to;
	int rc, wrong = 0;

	if (!c || !c->ready) {
		shell_error(sh, "No console %s", argv[1]);
		return -ENOENT;
	}
	if (!to || !to->ready) {
		shell_error(sh, "No console %s", argv[4]);
		return -ENOENT;
	}
	if (baud < 1200 || baud > 15000000 || n == 0 || n > sizeof(pattern) || passes == 0 || passes > 1000) {
		shell_error(sh, "1200 to 15000000 baud, up to %u bytes, up to 1000 passes",
			    (unsigned int)sizeof(pattern));
		return -EINVAL;
	}
	if (c->mux) {
		rc = mux_claim(c->mux, c->mux_route, "console loop");
		if (rc) {
			shell_error(sh, "%s: mux %s not routed to the BMC (err=%d)", c->name,
				    c->mux_label, rc);
			return rc;
		}
	}
	/* The receiving console's mux too, unless it is behind the same one */
	if (to != c && to->mux && to->mux != c->mux) {
		rc = mux_claim(to->mux, to->mux_route, "console loop");
		if (rc) {
			shell_error(sh, "%s: mux %s not routed to the BMC (err=%d)", to->name,
				    to->mux_label, rc);
			goto out;
		}
		to_mux = true;
	}

	/*
	 * As console_baud_set() does, but the rates are not kept, and no
	 * other change of rate saves the rates meanwhile, with these in them
	 */
	console_bauds_hold();
	saved = c->baud;
	saved_to = to->baud;
	rc = console_uart_baud(c, baud);
	if (rc) {
		shell_error(sh, "%s: %lu baud refused (err=%d)", c->name, baud, rc);
		console_bauds_release();
		goto out;
	}
	if (to != c) {
		rc = console_uart_baud(to, baud);
		if (rc) {
			shell_error(sh, "%s: %lu baud refused (err=%d)", to->name, baud, rc);
			goto back;
		}
		to_baud = true;
	}

	for (unsigned long i = 0; i < n; i++)
		pattern[i] = 0x55 ^ (uint8_t)(i * 29);
	uart_err_check(to->uart); /* the flags from before, dropped */
	for (unsigned long pass = 0; pass < passes; pass++) {
		ssize_t got;
		int e;

		console_seek_end(to, &pos);
		rc = console_write(c, pattern, n);
		if (rc < 0)
			break;
		sent += n;
		/* The bytes' time on the wire and back into the ring, and some */
		k_msleep(20 + 2 * (n * 10 * 1000) / baud);
		got = console_read(to, back, n, &pos);
		if (got < 0) {
			rc = got;
			break;
		}
		back_n += got;
		for (ssize_t i = 0; i < got; i++) {
			if (back[i] != pattern[i])
				wrong++;
		}
		e = uart_err_check(to->uart);
		if (e > 0)
			err |= e;
	}
	if (err > 0) {
		snprintf(errs, sizeof(errs), ", errors:%s%s%s%s%s", (err & UART_ERROR_OVERRUN) ? " overrun" : "",
			 (err & UART_ERROR_FRAMING) ? " framing" : "", (err & UART_ERROR_PARITY) ? " parity" : "",
			 (err & UART_ERROR_NOISE) ? " noise" : "", (err & UART_BREAK) ? " break" : "");
	}

	if (to != c)
		shell_print(sh, "%s to %s at %lu baud: %lu sent, %lu back, %d wrong%s", c->name, to->name,
			    baud, sent, back_n, wrong, errs);
	else
		shell_print(sh, "%s at %lu baud: %lu sent, %lu back, %d wrong%s", c->name, baud, sent,
			    back_n, wrong, errs);
	if (rc >= 0 && (back_n != sent || wrong))
		rc = -EIO;
back:
	/* A rate not put back is a failure of the test, whatever the pattern did */
	if (console_uart_baud(c, saved)) {
		shell_error(sh, "%s: could not put %u baud back", c->name, saved);
		rc = -EIO;
	}
	if (to_baud && console_uart_baud(to, saved_to)) {
		shell_error(sh, "%s: could not put %u baud back", to->name, saved_to);
		rc = -EIO;
	}
	console_bauds_release();
out:
	if (to_mux)
		mux_release(to->mux, "console loop");
	if (c->mux)
		mux_release(c->mux, "console loop");
	return rc < 0 ? rc : 0;
}

/* Into the console command's set, beside baud */
SHELL_SUBCMD_ADD((console), loop, NULL,
		 "<console> <baud> [bytes] [to] [passes]: TX jumpered to RX at the far end, or "
		 "wired to the console to's RX, a pattern sent at the baud rate and read back there",
		 cmd_console_loop, 3, 3);

#endif /* CONFIG_APP_CONSOLE_LOGGER */

#if defined(CONFIG_FLASH) && defined(CONFIG_FLASH_PAGE_LAYOUT) && defined(CONFIG_DEVICE_DT_METADATA)
#define NOR_FLASH_API 1
#include <zephyr/drivers/flash.h>

/*
 * nor id <device>: the JEDEC ID of a flash chip, given by its node label,
 * with its size and its sector, the erase unit its driver's page layout
 * gives. nor fill <device> <offset> <bytes> <seed>: erase that much of
 * it, a block at a time, then write a pattern made of each word's
 * address and the seed, and list the sectors an erase or a write failed
 * in. nor verify <device> <offset> <bytes> <seed>: read it back against
 * the same pattern and list the sectors that differ, with the first
 * wrong byte. The two are apart so that a power cycle, or time, can come
 * between them. A line of progress a MiB keeps the shell's link alive.
 */
#define NOR_CHUNK 4096			/* read and written this much at a time */
#define NOR_ERASE_BLOCK (64 * 1024)	/* erased this much at a time: a block erase, within its driver's wait */
#define NOR_BAD_MAX 16			/* sectors listed; the rest are counted */

struct nor_bad {
	unsigned int count;
	uint32_t at[NOR_BAD_MAX];	/* the first sectors' offsets */
};

struct nor_geom {
	uint64_t size;
	uint32_t sector;
};

static uint32_t nor_word(uint32_t addr, uint32_t seed)
{
	return (addr * 0x9e3779b1u) ^ seed;
}

static void nor_pattern(uint8_t *buf, uint32_t addr, size_t len, uint32_t seed)
{
	for (size_t i = 0; i < len; i += 4) {
		uint32_t w = nor_word(addr + i, seed);

		buf[i] = w;
		buf[i + 1] = w >> 8;
		buf[i + 2] = w >> 16;
		buf[i + 3] = w >> 24;
	}
}

static void nor_bad_sectors(struct nor_bad *bad, uint32_t from, uint32_t len, uint32_t sector)
{
	for (uint32_t s = from - from % sector; s < from + len; s += sector) {
		if (bad->count < NOR_BAD_MAX)
			bad->at[bad->count] = s;
		bad->count++;
	}
}

static const char *nor_bad_list(const struct nor_bad *bad)
{
	static char list[NOR_BAD_MAX * 11 + 24];
	size_t n = 0;

	for (unsigned int i = 0; i < bad->count && i < NOR_BAD_MAX; i++)
		n += snprintf(list + n, sizeof(list) - n, "%s0x%x", i ? " " : "", bad->at[i]);
	if (bad->count > NOR_BAD_MAX)
		snprintf(list + n, sizeof(list) - n, " and %u more", bad->count - NOR_BAD_MAX);

	return list;
}

static int nor_geom(const struct shell *sh, const char *name, const struct device **devp,
		    struct nor_geom *g)
{
	const struct device *dev = device_get_by_dt_nodelabel(name);
	struct flash_pages_info page;
	int rc;

	if (!dev || !device_is_ready(dev) || !DEVICE_API_IS(flash, dev)) {
		shell_error(sh, "No flash %s", name);
		return -ENODEV;
	}
	rc = flash_get_size(dev, &g->size);
	if (rc) {
		shell_error(sh, "%s: its size is not known (err=%d)", name, rc);
		return rc;
	}
	rc = flash_get_page_info_by_offs(dev, 0, &page);
	if (rc) {
		shell_error(sh, "%s: its sectors are not known (err=%d)", name, rc);
		return rc;
	}
	g->sector = page.size;
	*devp = dev;

	return 0;
}

static int nor_span(const struct shell *sh, char **argv, const struct device **dev,
		    struct nor_geom *g, uint32_t *off, uint32_t *len, uint32_t *seed)
{
	int rc = nor_geom(sh, argv[1], dev, g);

	if (rc)
		return rc;
	*off = strtoul(argv[2], NULL, 0);
	*len = strtoul(argv[3], NULL, 0);
	*seed = strtoul(argv[4], NULL, 0);
	if (*len == 0 || *off % g->sector || *len % g->sector || (uint64_t)*off + *len > g->size) {
		shell_error(sh, "%s: offset and bytes must be whole sectors of %u within its %lu bytes",
			    argv[1], g->sector, (unsigned long)g->size);
		return -EINVAL;
	}

	return 0;
}

static int cmd_nor_id(const struct shell *sh, size_t argc, char **argv)
{
	const struct device *dev;
	struct nor_geom g;
	int rc = nor_geom(sh, argv[1], &dev, &g);

	ARG_UNUSED(argc);
	if (rc)
		return rc;
#ifdef CONFIG_FLASH_JESD216_API
	uint8_t id[3];

	rc = flash_read_jedec_id(dev, id);
	if (rc) {
		shell_error(sh, "%s: no JEDEC ID (err=%d)", argv[1], rc);
		return rc;
	}
	shell_print(sh, "%s: JEDEC ID %02x %02x %02x, %lu bytes in sectors of %u", argv[1], id[0], id[1],
		    id[2], (unsigned long)g.size, g.sector);
#else
	shell_print(sh, "%s: JEDEC ID not read in this build, %lu bytes in sectors of %u", argv[1],
		    (unsigned long)g.size, g.sector);
#endif

	return 0;
}

static void nor_progress(const struct shell *sh, const char *name, uint32_t done, uint32_t len,
			 const char *what, uint32_t *next)
{
	if (done < *next && done < len)
		return;
	shell_print(sh, "%s: %u of %u KiB %s", name, done / 1024, len / 1024, what);
	*next += 1024 * 1024;
}

static int cmd_nor_fill(const struct shell *sh, size_t argc, char **argv)
{
	static uint8_t buf[NOR_CHUNK];
	const struct device *dev;
	struct nor_geom g;
	struct nor_bad erased = { 0 }, written = { 0 };
	uint32_t off, len, seed, next;
	int64_t t0 = k_uptime_get();
	int rc = nor_span(sh, argv, &dev, &g, &off, &len, &seed);

	ARG_UNUSED(argc);
	if (rc)
		return rc;
	/* Blocks of the chip's own: the driver takes the largest erase that fits each */
	next = 0;
	for (uint32_t a = off; a < off + len;) {
		uint32_t n = MIN(NOR_ERASE_BLOCK - a % NOR_ERASE_BLOCK, off + len - a);

		rc = flash_erase(dev, a, n);
		if (rc)
			nor_bad_sectors(&erased, a, n, g.sector);
		a += n;
		nor_progress(sh, argv[1], a - off, len, "erased", &next);
	}
	next = 0;
	for (uint32_t a = off; a < off + len;) {
		uint32_t n = MIN(NOR_CHUNK, off + len - a);

		nor_pattern(buf, a, n, seed);
		rc = flash_write(dev, a, buf, n);
		if (rc)
			nor_bad_sectors(&written, a, n, g.sector);
		a += n;
		nor_progress(sh, argv[1], a - off, len, "written", &next);
	}
	shell_print(sh, "%s: %u bytes at 0x%x erased and written with seed 0x%x in %ld ms: %u sectors failed "
		    "to erase, %u to write", argv[1], len, off, seed, (long)(k_uptime_get() - t0),
		    erased.count, written.count);
	if (erased.count)
		shell_print(sh, "%s: erase failed in sectors %s", argv[1], nor_bad_list(&erased));
	if (written.count)
		shell_print(sh, "%s: write failed in sectors %s", argv[1], nor_bad_list(&written));

	return erased.count || written.count ? -EIO : 0;
}

static int cmd_nor_verify(const struct shell *sh, size_t argc, char **argv)
{
	static uint8_t buf[NOR_CHUNK], want[NOR_CHUNK];
	const struct device *dev;
	struct nor_geom g;
	struct nor_bad wrong = { 0 };
	uint32_t off, len, seed, next = 0, first = 0;
	uint8_t first_read = 0, first_want = 0;
	int64_t t0 = k_uptime_get();
	int rc = nor_span(sh, argv, &dev, &g, &off, &len, &seed);

	ARG_UNUSED(argc);
	if (rc)
		return rc;
	for (uint32_t a = off; a < off + len;) {
		uint32_t n = MIN(NOR_CHUNK, off + len - a);

		rc = flash_read(dev, a, buf, n);
		if (rc) {
			nor_bad_sectors(&wrong, a, n, g.sector);
		} else {
			nor_pattern(want, a, n, seed);
			/* A sector at a time, whichever of it and the chunk is the smaller */
			for (uint32_t s = 0; s < n; s += MIN(g.sector, n)) {
				uint32_t m = MIN(g.sector, n - s);

				if (memcmp(buf + s, want + s, m) == 0)
					continue;
				nor_bad_sectors(&wrong, a + s, 1, g.sector);
				if (wrong.count == 1) {
					uint32_t i = 0;

					while (buf[s + i] == want[s + i])
						i++;
					first = a + s + i;
					first_read = buf[s + i];
					first_want = want[s + i];
				}
			}
		}
		a += n;
		nor_progress(sh, argv[1], a - off, len, "read", &next);
	}
	shell_print(sh, "%s: %u bytes at 0x%x read back against seed 0x%x in %ld ms: %u sectors wrong",
		    argv[1], len, off, seed, (long)(k_uptime_get() - t0), wrong.count);
	if (wrong.count) {
		shell_print(sh, "%s: wrong sectors %s", argv[1], nor_bad_list(&wrong));
		shell_print(sh, "%s: first wrong byte at 0x%x reads %02x, not %02x", argv[1], first,
			    first_read, first_want);
	}

	return wrong.count ? -EIO : 0;
}

#endif /* the flash API */

#if DT_HAS_COMPAT_STATUS_OKAY(jedec_spi_nor) && defined(CONFIG_SPI_NOR) && defined(CONFIG_DEVICE_DT_METADATA)
#define NOR_READ 1

/*
 * nor read <device> <hz> <offset> <bytes> [passes]: read a jedec,spi-nor
 * chip, given by its node label, with the fast-read command at the clock
 * rate asked for, as many times as passes says, and print a CRC-32 of
 * what came back, to compare with a read at a rate the bus is known to
 * hold; a pass that differs from the first is said. The chip's driver reads at
 * its devicetree rate alone; this is the bus at the rates it never
 * tries. Fast read, 0Bh with a dummy byte, is the command the chips
 * rate for their fastest clock, where plain read, 03h, is often good
 * to 50 MHz alone.
 */
#define NOR_READ_MAX 4096

struct nor {
	const struct device *dev;	/* the flash device, which the shell names */
	struct spi_dt_spec spi;		/* its bus, chip select and the driver's rate */
};

#define NOR_DEFINE(node) {							\
	.dev = DEVICE_DT_GET(node),						\
	.spi = SPI_DT_SPEC_GET(node, SPI_WORD_SET(8) | SPI_TRANSFER_MSB),	\
},

static const struct nor nors[] = {
	DT_FOREACH_STATUS_OKAY(jedec_spi_nor, NOR_DEFINE)
};

/* CRC-32 as zlib and Python's binascii have it: reflected, 0xEDB88320 */
static uint32_t crc32(const uint8_t *buf, size_t len)
{
	uint32_t crc = 0xffffffff;

	for (size_t i = 0; i < len; i++) {
		crc ^= buf[i];
		for (int b = 0; b < 8; b++)
			crc = (crc >> 1) ^ (0xedb88320 & -(crc & 1));
	}

	return ~crc;
}

static int cmd_nor_read(const struct shell *sh, size_t argc, char **argv)
{
	static uint8_t buf[NOR_READ_MAX];
	const struct device *dev = device_get_by_dt_nodelabel(argv[1]);
	unsigned long hz = strtoul(argv[2], NULL, 10);
	unsigned long off = strtoul(argv[3], NULL, 0);
	unsigned long len = strtoul(argv[4], NULL, 0);
	unsigned long passes = argc > 5 ? strtoul(argv[5], NULL, 10) : 1;
	uint32_t crc = 0;
	const struct nor *nor = NULL;
	uint8_t cmd[5] = { 0x0b, off >> 16, off >> 8, off, 0 };
	const struct spi_buf tx[] = { { .buf = cmd, .len = sizeof(cmd) } };
	const struct spi_buf rx[] = { { .buf = NULL, .len = sizeof(cmd) }, { .buf = buf, .len = len } };
	const struct spi_buf_set tx_set = { .buffers = tx, .count = ARRAY_SIZE(tx) };
	const struct spi_buf_set rx_set = { .buffers = rx, .count = ARRAY_SIZE(rx) };
	/*
	 * The STM32 driver takes the configuration it was given last time as
	 * unchanged, by its address alone: two are used in turn, so that a new
	 * rate is seen whatever the last call asked for.
	 */
	static struct spi_config cfgs[2];
	static unsigned int turn;
	struct spi_config *cfg = &cfgs[turn++ % ARRAY_SIZE(cfgs)];
	int rc;

	for (size_t i = 0; i < ARRAY_SIZE(nors); i++) {
		if (dev && nors[i].dev == dev)
			nor = &nors[i];
	}
	if (!nor) {
		shell_error(sh, "No SPI NOR %s", argv[1]);
		return -ENOENT;
	}
	if (hz == 0 || len == 0 || len > sizeof(buf) || off > 0xffffff || passes == 0 || passes > 1000) {
		shell_error(sh, "1 to %u bytes, below 16 MiB, at a rate in Hz, up to 1000 passes",
			    (unsigned int)sizeof(buf));
		return -EINVAL;
	}
	if (!spi_is_ready_dt(&nor->spi)) {
		shell_error(sh, "%s: its bus is not ready", argv[1]);
		return -ENODEV;
	}

	*cfg = nor->spi.config;
	cfg->frequency = hz;
	for (unsigned long pass = 1; pass <= passes; pass++) {
		uint32_t now;

		rc = spi_transceive(nor->spi.bus, cfg, &tx_set, &rx_set);
		if (rc) {
			shell_error(sh, "%s: read failed at %lu Hz (err=%d)", argv[1], hz, rc);
			return rc;
		}
		now = crc32(buf, len);
		if (pass == 1) {
			crc = now;
		} else if (now != crc) {
			shell_print(sh, "%s: %lu bytes at 0x%lx at %lu Hz, pass %lu of %lu differs: crc32 %08x, was %08x",
				    argv[1], len, off, hz, pass, passes, (unsigned int)now, (unsigned int)crc);
			return -EIO;
		}
	}
	shell_print(sh, "%s: %lu bytes at 0x%lx at %lu Hz, %lu passes: crc32 %08x", argv[1], len, off,
		    hz, passes, (unsigned int)crc);

	return 0;
}

#endif /* jedec,spi-nor */

#if defined(NOR_FLASH_API) || defined(NOR_READ)
SHELL_STATIC_SUBCMD_SET_CREATE(sub_nor_cmds,
#ifdef NOR_FLASH_API
	SHELL_CMD_ARG(id, NULL, "<device>: its JEDEC ID, size and sector", cmd_nor_id, 2, 0),
	SHELL_CMD_ARG(fill, NULL,
		      "<device> <offset> <bytes> <seed>: erase, and write a pattern of the seed; "
		      "the sectors that failed", cmd_nor_fill, 5, 0),
	SHELL_CMD_ARG(verify, NULL,
		      "<device> <offset> <bytes> <seed>: read back against the pattern; "
		      "the sectors that differ", cmd_nor_verify, 5, 0),
#endif
#ifdef NOR_READ
	SHELL_CMD_ARG(read, NULL,
		      "<device> <hz> <offset> <bytes> [passes]: a fast read at the clock rate, "
		      "passes over, and the CRC-32 of what came", cmd_nor_read, 5, 1),
#endif
	SHELL_SUBCMD_SET_END);
SHELL_CMD_REGISTER(nor, &sub_nor_cmds, "NOR flash tests", NULL);
#endif
