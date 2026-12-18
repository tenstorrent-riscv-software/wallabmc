/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Shell commands for the board validation build, the test board variants:
 * not for a production image.
 */

#include <zephyr/kernel.h>
#include <zephyr/shell/shell.h>
#include <zephyr/shell/shell_string_conv.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/uart.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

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
	unsigned long wrong = 0, first = 0, i;
	uint32_t lfsr = 0xACE1, start, cycles;
	const char *op = "";
	uint64_t us;
	int invert, rc = 0;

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
	/* The pins driven before the mux is held and let go after it is released, as the servers do */
	jtag_pins_enable(jtag);
	if (!jtag_mux_hold(jtag)) {
		jtag_pins_disable(jtag);
		jtag_port_release(jtag);
		shell_error(sh, "%s: mux %s could not be held", jtag->name,
			    jtag->mux_label);
		return -EBUSY;
	}

	/* A line that is active low drives the opposite of its value; a TDO that is active low reads the opposite */
	invert = !!(line->dt_flags & GPIO_ACTIVE_LOW) ^ !!(jtag->tdo.dt_flags & GPIO_ACTIVE_LOW);
	start = k_cycle_get_32();
	for (i = 0; i < bits; i++) {
		int bit = lfsr & 1;
		int tdo;

		lfsr = (lfsr >> 1) ^ (-(lfsr & 1) & 0xB400);
		rc = gpio_pin_set_dt(line, bit);
		if (rc < 0) {
			op = "set";
			break;
		}
		if (delay)
			k_busy_wait(delay);
		tdo = gpio_pin_get_dt(&jtag->tdo);
		if (tdo < 0) {
			rc = tdo;
			op = "get";
			break;
		}
		if (tdo != (bit ^ invert)) {
			if (wrong++ == 0)
				first = i;
		}
	}
	cycles = k_cycle_get_32() - start;

	jtag_mux_release(jtag);
	jtag_pins_disable(jtag);
	jtag_port_release(jtag);

	if (rc < 0) {
		shell_error(sh, "%s %s: gpio %s failed at bit %lu (err=%d)", jtag->name, argv[2], op,
			    i, rc);
		return rc;
	}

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
 * The pattern into the console's fd, in the pieces its transmit buffer
 * takes: a write that took part is given that part's time on the wire
 * before the rest is offered, and one that took none, the buffer full,
 * a moment, up to the time the whole takes on the wire and 200 ms more,
 * then -ETIMEDOUT: a transmitter that never moves must not keep the
 * shell. The bytes taken, or -errno.
 */
static ssize_t console_write_all(int fd, const uint8_t *buf, size_t n, unsigned long baud)
{
	k_timepoint_t end = sys_timepoint_calc(K_MSEC(200 + (n * 10 * 1000) / baud));
	size_t done = 0;

	while (done < n) {
		ssize_t rc = write(fd, buf + done, n - done);

		if (rc < 0 && errno == EAGAIN) {
			if (sys_timepoint_expired(end))
				return -ETIMEDOUT;
			k_msleep(1);
			continue;
		}
		if (rc < 0)
			return -errno;
		done += rc;
		if (done < n)
			k_msleep(1 + (rc * 10 * 1000) / baud);
	}

	return done;
}

/*
 * console loop <console> <baud> [bytes] [to] [passes]: with the UART's TX
 * jumpered to its RX at the far end, or wired to the RX of the console
 * "to", send a pattern at the baud rate through the console's own path,
 * the ISR's TX and RX and the logger's ring, and read it back from the
 * receiving console's ring, as many times as passes says. The totals are
 * printed, with the receiving UART's error flags when it raised any, and
 * the baud rates are put back.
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
	struct console_fd cfd, cfd_to;
	int fd = -1, fd_to = -1;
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
	if (baud < 1200 || baud > 15000000 || n == 0 || n > sizeof(pattern) || passes == 0 || passes > 1000 ||
	    passes * (20 + 3 * n * 10000 / baud) > 30000) {
		shell_error(sh, "1200 to 15000000 baud, up to %u bytes, up to 1000 passes, 30 s in all",
			    (unsigned int)sizeof(pattern));
		return -EINVAL;
	}
	if (c->mux) {
		rc = mux_hold(c->mux, c->mux_route, "console loop");
		if (rc) {
			shell_error(sh, "%s: mux %s not routed to the BMC (err=%d)", c->name,
				    c->mux_label, rc);
			return rc;
		}
	}
	/* The receiving console's mux too, unless it is behind the same one, which cannot be held on two routes */
	if (to != c && to->mux && to->mux == c->mux && strcmp(to->mux_route, c->mux_route)) {
		shell_error(sh, "%s and %s need %s on different routes", c->name, to->name, c->mux_label);
		rc = -EINVAL;
		goto out;
	}
	if (to != c && to->mux && to->mux != c->mux) {
		rc = mux_hold(to->mux, to->mux_route, "console loop");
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
	rc = console_bauds_hold();
	if (rc) {
		shell_error(sh, "the rates are being changed: try again");
		goto out;
	}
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

	/* The pattern goes in by the sending console's fd and comes back out of the receiving one's */
	fd = console_fd_open(&cfd, c);
	if (fd < 0) {
		shell_error(sh, "%s: no console fd (err=%d), see ZVFS_OPEN_MAX", c->name, fd);
		rc = fd;
		goto back;
	}
	fd_to = to == c ? fd : console_fd_open(&cfd_to, to);
	if (fd_to < 0) {
		shell_error(sh, "%s: no console fd (err=%d), see ZVFS_OPEN_MAX", to->name, fd_to);
		rc = fd_to;
		goto back;
	}

	for (unsigned long i = 0; i < n; i++)
		pattern[i] = 0x55 ^ (uint8_t)(i * 29);
	uart_err_check(to->uart); /* the flags from before, dropped */
	for (unsigned long pass = 0; pass < passes; pass++) {
		ssize_t got;
		int e;

		(void)lseek(fd_to, 0, SEEK_END); /* what comes back is what follows the newest output */
		rc = console_write_all(fd, pattern, n, baud);
		if (rc < 0)
			break;
		sent += rc;
		/* The bytes' time on the wire and back into the ring, and some */
		k_msleep(20 + 2 * (n * 10 * 1000) / baud);
		got = read(fd_to, back, n);
		if (got < 0 && errno == EAGAIN)
			got = 0; /* nothing back: the totals say */
		if (got < 0) {
			rc = -errno;
			break;
		}
		back_n += got;
		for (ssize_t i = 0; i < got; i++) {
			if (back[i] != pattern[i])
				wrong++;
		}
		/* What follows the pattern is wrong too: count it, not skip it */
		while ((got = read(fd_to, back, n)) > 0) {
			back_n += got;
			wrong += got;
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
	if (rc >= 0 && (back_n != sent || wrong || err > 0))
		rc = -EIO;
back:
	if (fd_to >= 0 && fd_to != fd)
		close(fd_to);
	if (fd >= 0)
		close(fd);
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
		mux_release(to->mux);
	if (c->mux)
		mux_release(c->mux);
	return rc < 0 ? rc : 0;
}

/* The test build's own console command: the image has none otherwise */
SHELL_STATIC_SUBCMD_SET_CREATE(sub_console_cmds,
	SHELL_CMD_ARG(loop, NULL,
		      "<console> <baud> [bytes] [to] [passes]: TX jumpered to RX at the far end, or "
		      "wired to the console to's RX, a pattern sent at the baud rate and read back there",
		      cmd_console_loop, 3, 3),
	SHELL_SUBCMD_SET_END);
SHELL_CMD_REGISTER(console, &sub_console_cmds, "Host console tests", NULL);

#endif /* CONFIG_APP_CONSOLE_LOGGER */
