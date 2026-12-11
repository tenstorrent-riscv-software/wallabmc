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
 * back; and a read of a SPI NOR at a clock rate of the caller's
 * choosing. Not for a production image.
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

#if DT_HAS_COMPAT_STATUS_OKAY(jedec_spi_nor) && defined(CONFIG_SPI_NOR) && defined(CONFIG_DEVICE_DT_METADATA)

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

SHELL_STATIC_SUBCMD_SET_CREATE(sub_nor_cmds,
	SHELL_CMD_ARG(read, NULL,
		      "<device> <hz> <offset> <bytes> [passes]: a fast read at the clock rate, "
		      "passes over, and the CRC-32 of what came", cmd_nor_read, 5, 1),
	SHELL_SUBCMD_SET_END);
SHELL_CMD_REGISTER(nor, &sub_nor_cmds, "SPI NOR tests", NULL);

#endif /* jedec,spi-nor */
