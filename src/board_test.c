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

/* The pattern the console tests send, this long at most: byte i is 0x55 ^ (i * 29) */
#define PATTERN_MAX 256

static uint8_t pattern_byte(unsigned long i)
{
	return 0x55 ^ (uint8_t)(i * 29);
}

/*
 * The arguments every console test takes: 1200 to 15000000 baud, up to
 * PATTERN_MAX bytes, up to 1000 passes, and no more than 30 s of sending,
 * a pass being the bytes' time on the wire three times over and 20 ms.
 */
static bool console_test_args_ok(const struct shell *sh, unsigned long baud, unsigned long n,
				 unsigned long passes)
{
	if (baud < 1200 || baud > 15000000 || n == 0 || n > PATTERN_MAX || passes == 0 || passes > 1000 ||
	    passes * (20 + 3 * n * 10000 / baud) > 30000) {
		shell_error(sh, "1200 to 15000000 baud, up to %u bytes, up to 1000 passes, 30 s in all",
			    PATTERN_MAX);
		return false;
	}
	return true;
}

/* The receiving UART's error flags, as the totals line says them */
static void uart_errors(char *buf, size_t size, int err)
{
	if (err > 0)
		snprintf(buf, size, ", errors:%s%s%s%s%s", (err & UART_ERROR_OVERRUN) ? " overrun" : "",
			 (err & UART_ERROR_FRAMING) ? " framing" : "", (err & UART_ERROR_PARITY) ? " parity" : "",
			 (err & UART_ERROR_NOISE) ? " noise" : "", (err & UART_BREAK) ? " break" : "");
	else
		buf[0] = '\0';
}

/*
 * A console, or two, taken for a test at a baud rate: their muxes held on
 * the BMC's routes, the rates held so that nothing saves the test's, and
 * the UARTs at the rate, who naming the command that holds the muxes.
 * console_test_end() puts the rates back and lets go of it all.
 */
struct console_test {
	struct console *c;	/* the console that sends */
	struct console *to;	/* the one that receives: c itself in a loop */
	uint32_t saved;		/* their rates from before */
	uint32_t saved_to;
	bool to_mux;		/* to's mux is held too */
	bool to_baud;		/* to's rate was set */
};

static int console_test_end(const struct shell *sh, struct console_test *t);

static int console_test_begin(const struct shell *sh, struct console_test *t, struct console *c,
			      struct console *to, unsigned long baud, const char *who)
{
	int rc;

	*t = (struct console_test){ .c = c, .to = to };
	if (c->mux) {
		rc = mux_hold(c->mux, c->mux_route, who);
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
		rc = mux_hold(to->mux, to->mux_route, who);
		if (rc) {
			shell_error(sh, "%s: mux %s not routed to the BMC (err=%d)", to->name,
				    to->mux_label, rc);
			goto out;
		}
		t->to_mux = true;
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
	t->saved = c->baud;
	t->saved_to = to->baud;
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
			console_test_end(sh, t); /* c's rate back, and the holds let go */
			return rc;
		}
		t->to_baud = true;
	}

	return 0;
out:
	if (t->to_mux)
		mux_release(to->mux);
	if (c->mux)
		mux_release(c->mux);
	return rc;
}

/*
 * The rates back and the holds let go: -EIO when a rate would not go
 * back, which fails the test whatever the pattern did, since it leaves
 * the console wrong.
 */
static int console_test_end(const struct shell *sh, struct console_test *t)
{
	int rc = 0;

	if (console_uart_baud(t->c, t->saved)) {
		shell_error(sh, "%s: could not put %u baud back", t->c->name, t->saved);
		rc = -EIO;
	}
	if (t->to_baud && console_uart_baud(t->to, t->saved_to)) {
		shell_error(sh, "%s: could not put %u baud back", t->to->name, t->saved_to);
		rc = -EIO;
	}
	console_bauds_release();
	if (t->to_mux)
		mux_release(t->to->mux);
	if (t->c->mux)
		mux_release(t->c->mux);
	return rc;
}

/*
 * The pattern into the console, in the pieces its transmit buffer takes:
 * a write that took part is given that part's time on the wire before
 * the rest is offered, and one that took none, the buffer full, a
 * moment, up to the time the whole takes on the wire and 200 ms more,
 * then -ETIMEDOUT: a transmitter that never moves must not keep the
 * shell. The bytes taken, or the error.
 */
static ssize_t console_write_all(struct console *c, const uint8_t *buf, size_t n, unsigned long baud)
{
	k_timepoint_t end = sys_timepoint_calc(K_MSEC(200 + (n * 10 * 1000) / baud));
	size_t done = 0;

	while (done < n) {
		ssize_t rc = console_write_async(c, buf + done, n - done);

		if (rc == -EAGAIN || rc == 0) {
			if (sys_timepoint_expired(end))
				return -ETIMEDOUT;
			k_msleep(1);
			continue;
		}
		if (rc < 0)
			return rc;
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
	static uint8_t pattern[PATTERN_MAX], back[PATTERN_MAX];
	struct console *c = console_find(argv[1]);
	struct console *to = argc > 4 ? console_find(argv[4]) : c;
	unsigned long baud = strtoul(argv[2], NULL, 10);
	unsigned long n = argc > 3 ? strtoul(argv[3], NULL, 10) : 64;
	unsigned long passes = argc > 5 ? strtoul(argv[5], NULL, 10) : 1;
	unsigned long sent = 0, back_n = 0;
	struct console_test t;
	char errs[48];
	int err = 0;
	uint64_t pos;
	int rc, wrong = 0;

	if (!c || !c->ready) {
		shell_error(sh, "No console %s", argv[1]);
		return -ENOENT;
	}
	if (!to || !to->ready) {
		shell_error(sh, "No console %s", argv[4]);
		return -ENOENT;
	}
	if (!console_test_args_ok(sh, baud, n, passes))
		return -EINVAL;
	rc = console_test_begin(sh, &t, c, to, baud, "console loop");
	if (rc)
		return rc;

	for (unsigned long i = 0; i < n; i++)
		pattern[i] = pattern_byte(i);
	uart_err_check(to->uart); /* the flags from before, dropped */
	for (unsigned long pass = 0; pass < passes; pass++) {
		ssize_t got;
		int e;

		console_seek_end(to, &pos);
		rc = console_write_all(c, pattern, n, baud);
		if (rc < 0)
			break;
		sent += rc;
		/* The bytes' time on the wire and back into the ring, and some */
		k_msleep(20 + 2 * (n * 10 * 1000) / baud);
		got = console_read_async(to, back, n, &pos);
		if (got == -EAGAIN)
			got = 0; /* nothing back: the totals say */
		if (got < 0) {
			rc = got;
			break;
		}
		console_read_consume(to, got, &pos);
		back_n += got;
		for (ssize_t i = 0; i < got; i++) {
			if (back[i] != pattern[i])
				wrong++;
		}
		/* What follows the pattern is wrong too: count it, not skip it */
		while ((got = console_read_async(to, back, n, &pos)) > 0) {
			console_read_consume(to, got, &pos);
			back_n += got;
			wrong += got;
		}
		e = uart_err_check(to->uart);
		if (e > 0)
			err |= e;
	}
	uart_errors(errs, sizeof(errs), err);

	if (to != c)
		shell_print(sh, "%s to %s at %lu baud: %lu sent, %lu back, %d wrong%s", c->name, to->name,
			    baud, sent, back_n, wrong, errs);
	else
		shell_print(sh, "%s at %lu baud: %lu sent, %lu back, %d wrong%s", c->name, baud, sent,
			    back_n, wrong, errs);
	if (rc >= 0 && (back_n != sent || wrong || err > 0))
		rc = -EIO;
	if (console_test_end(sh, &t))
		rc = -EIO;
	return rc < 0 ? rc : 0;
}

/*
 * console send <console> <baud> [bytes] [passes]: the pattern out of the
 * console's UART at the baud rate, as console loop sends it, for whatever
 * is at the far end to read: a tty on the machine running the board test,
 * which checks it there. The bytes sent are printed, once the last are
 * off the wire, and the rate is put back.
 */
static int cmd_console_send(const struct shell *sh, size_t argc, char **argv)
{
	static uint8_t pattern[PATTERN_MAX];
	struct console *c = console_find(argv[1]);
	unsigned long baud = strtoul(argv[2], NULL, 10);
	unsigned long n = argc > 3 ? strtoul(argv[3], NULL, 10) : 64;
	unsigned long passes = argc > 4 ? strtoul(argv[4], NULL, 10) : 1;
	unsigned long sent = 0;
	struct console_test t;
	int rc;

	if (!c || !c->ready) {
		shell_error(sh, "No console %s", argv[1]);
		return -ENOENT;
	}
	if (!console_test_args_ok(sh, baud, n, passes))
		return -EINVAL;
	rc = console_test_begin(sh, &t, c, c, baud, "console send");
	if (rc)
		return rc;

	for (unsigned long i = 0; i < n; i++)
		pattern[i] = pattern_byte(i);
	for (unsigned long pass = 0; pass < passes; pass++) {
		rc = console_write_all(c, pattern, n, baud);
		if (rc < 0)
			break;
		sent += rc;
	}
	/* The transmit buffer's worth may still be going out: its time on the wire before the rate changes */
	k_msleep(20 + (CONSOLE_TX_BUF_SIZE * 10 * 1000) / baud);

	shell_print(sh, "%s at %lu baud: %lu sent", c->name, baud, sent);
	if (rc >= 0 && sent != n * passes)
		rc = -EIO;
	if (console_test_end(sh, &t))
		rc = -EIO;
	return rc < 0 ? rc : 0;
}

/*
 * console recv <console> <baud> [bytes] [passes] [timeout-ms]: the rate
 * set and the pattern, bytes long and passes times over, awaited from
 * whatever is at the far end, read from the console's ring as it comes
 * and checked against the pattern, until all of it has come or the
 * timeout has passed, 2 s and the pattern's time on the wire unless
 * said, from the line that says it is waiting. What comes after it, or
 * instead of it, is wrong. The totals are
 * printed, with the UART's error flags when it raised any, and the rate
 * is put back.
 */
static int cmd_console_recv(const struct shell *sh, size_t argc, char **argv)
{
	static uint8_t back[PATTERN_MAX];
	struct console *c = console_find(argv[1]);
	unsigned long baud = strtoul(argv[2], NULL, 10);
	unsigned long n = argc > 3 ? strtoul(argv[3], NULL, 10) : 64;
	unsigned long passes = argc > 4 ? strtoul(argv[4], NULL, 10) : 1;
	unsigned long want = n * passes, got = 0, timeout;
	struct console_test t;
	k_timepoint_t end;
	char errs[72];
	int err, rc;
	uint64_t pos, at, lost = 0;
	ssize_t r;
	int wrong = 0;

	if (!c || !c->ready) {
		shell_error(sh, "No console %s", argv[1]);
		return -ENOENT;
	}
	if (!console_test_args_ok(sh, baud, n, passes))
		return -EINVAL;
	timeout = argc > 5 ? strtoul(argv[5], NULL, 10) : 2000 + (want * 10 * 1000) / baud;
	if (timeout == 0 || timeout > 30000) {
		shell_error(sh, "Up to 30000 ms");
		return -EINVAL;
	}
	rc = console_test_begin(sh, &t, c, c, baud, "console recv");
	if (rc)
		return rc;

	console_seek_end(c, &pos);
	uart_err_check(c->uart); /* the flags from before, dropped */
	/* The far end may send from here: what came before is not read */
	shell_print(sh, "%s at %lu baud: waiting", c->name, baud);
	end = sys_timepoint_calc(K_MSEC(timeout));
	while (got < want) {
		/* A logger that overwrote bytes unread moves pos past them: count them lost */
		at = pos;
		r = console_read_async(c, back, MIN(sizeof(back), want - got), &pos);
		lost += pos - at;
		if (r == -EAGAIN || r == 0) {
			if (sys_timepoint_expired(end))
				break;
			k_msleep(1);
			continue;
		}
		if (r < 0) {
			rc = r;
			break;
		}
		console_read_consume(c, r, &pos);
		for (ssize_t i = 0; i < r; i++) {
			if (back[i] != pattern_byte((got + i) % n))
				wrong++;
		}
		got += r;
	}
	if (rc >= 0) {
		/*
		 * A moment for what follows the pattern, which is wrong too: count it, not skip it.
		 * Read for as long again at most, a peer that does not stop sending being ended there
		 */
		unsigned long more = 20 + 2 * (n * 10 * 1000) / baud;
		k_timepoint_t drained;

		k_msleep(more);
		drained = sys_timepoint_calc(K_MSEC(more));
		while (!sys_timepoint_expired(drained) &&
		       (at = pos, r = console_read_async(c, back, sizeof(back), &pos)) > 0) {
			lost += pos - at;
			console_read_consume(c, r, &pos);
			got += r;
			wrong += r;
		}
	}
	err = uart_err_check(c->uart);
	uart_errors(errs, sizeof(errs), err);
	if (lost) {
		size_t len = strlen(errs);

		snprintf(errs + len, sizeof(errs) - len, "%s %llu lost", len ? "" : ", errors:",
			 (unsigned long long)lost);
	}

	shell_print(sh, "%s at %lu baud: %lu expected, %lu back, %d wrong%s", c->name, baud, want, got,
		    wrong, errs);
	if (rc >= 0 && (got != want || wrong || err > 0 || lost))
		rc = -EIO;
	if (console_test_end(sh, &t))
		rc = -EIO;
	return rc < 0 ? rc : 0;
}

/* The test build's own console command: the image has none otherwise */
SHELL_STATIC_SUBCMD_SET_CREATE(sub_console_cmds,
	SHELL_CMD_ARG(loop, NULL,
		      "<console> <baud> [bytes] [to] [passes]: TX jumpered to RX at the far end, or "
		      "wired to the console to's RX, a pattern sent at the baud rate and read back there",
		      cmd_console_loop, 3, 3),
	SHELL_CMD_ARG(send, NULL,
		      "<console> <baud> [bytes] [passes]: the pattern sent at the baud rate, for the "
		      "far end to read",
		      cmd_console_send, 3, 2),
	SHELL_CMD_ARG(recv, NULL,
		      "<console> <baud> [bytes] [passes] [timeout-ms]: the pattern awaited from the "
		      "far end at the baud rate and checked",
		      cmd_console_recv, 3, 3),
	SHELL_SUBCMD_SET_END);
SHELL_CMD_REGISTER(console, &sub_console_cmds, "Host console tests", NULL);

#endif /* CONFIG_APP_CONSOLE_LOGGER */

#if defined(CONFIG_SOC_SERIES_STM32F7X) && DT_NODE_EXISTS(DT_NODELABEL(timers5))

#include <soc.h>
#include <stm32_ll_rcc.h>
#include <stm32_ll_tim.h>
#include <stm32_backup_domain.h>
#include <zephyr/drivers/clock_control.h>
#include <zephyr/drivers/clock_control/stm32_clock_control.h>

#define LSE_HZ 32768
#define LSE_EDGES 8 /* LSE rising edges a capture: TIM5's input prescaler */
#define LSE_TIM_NODE DT_NODELABEL(timers5)

static const char *const lse_drive_names[] = {"low", "mediumlow", "mediumhigh", "high"};
static const uint32_t lse_drive_ll[] = {LL_RCC_LSEDRIVE_LOW, LL_RCC_LSEDRIVE_MEDIUMLOW,
					LL_RCC_LSEDRIVE_MEDIUMHIGH, LL_RCC_LSEDRIVE_HIGH};

static const char *lse_drive_name(uint32_t ll)
{
	for (int i = 0; i < ARRAY_SIZE(lse_drive_ll); i++) {
		if (lse_drive_ll[i] == ll)
			return lse_drive_names[i];
	}
	return "?";
}

static const char *rtc_source_name(void)
{
	switch (LL_RCC_GetRTCClockSource()) {
	case LL_RCC_RTC_CLKSOURCE_LSE:
		return "LSE";
	case LL_RCC_RTC_CLKSOURCE_LSI:
		return "LSI";
	case LL_RCC_RTC_CLKSOURCE_HSE:
		return "HSE";
	default:
		return "none";
	}
}

/*
 * The next capture, spinning on the counter for up to limit ticks; the
 * read of the capture clears its flag. Called with interrupts locked, so
 * that no capture is missed between two that are counted.
 */
static int lse_capture(uint32_t limit, uint32_t *at)
{
	uint32_t start = LL_TIM_GetCounter(TIM5);

	while (!LL_TIM_IsActiveFlag_CC4(TIM5)) {
		if (LL_TIM_GetCounter(TIM5) - start > limit)
			return -ETIMEDOUT;
	}
	*at = LL_TIM_IC_GetCaptureCH4(TIM5);
	return 0;
}

/*
 * LSE against the timer clock, which is HSE's through the PLL: TIM5's
 * channel 4 taken from LSE inside the MCU and captured every LSE_EDGES
 * edges. Eight captures in a row with interrupts locked, 2 ms, give the
 * period roughly; one more a second later, the number of captures between
 * worked out from that period, gives it to a fraction of a ppm. Returns
 * the frequency in mHz, or a negative errno: -ETIMEDOUT when no edges
 * come.
 */
static int64_t lse_measure(uint32_t hz)
{
	uint32_t limit = hz / 100, c0 = 0, c = 0, c1 = 0;
	unsigned int key;
	uint64_t n, ticks, edges;
	int rc;

	key = irq_lock();
	LL_TIM_ClearFlag_CC4(TIM5);
	rc = lse_capture(limit, &c0);
	LL_TIM_ClearFlag_CC4OVR(TIM5);
	for (int i = 0; rc == 0 && i < 8; i++)
		rc = lse_capture(limit, &c);
	if (rc == 0 && LL_TIM_IsActiveFlag_CC4OVR(TIM5))
		rc = -EAGAIN; /* a capture missed after all */
	irq_unlock(key);
	if (rc)
		return rc;
	ticks = (uint32_t)(c - c0); /* eight captures' worth */

	k_msleep(1000);
	key = irq_lock();
	LL_TIM_ClearFlag_CC4(TIM5); /* the captures while asleep */
	rc = lse_capture(limit, &c1);
	irq_unlock(key);
	if (rc)
		return rc;

	/* Captures between c0 and c1, rounded: the rough period is good to a few ppm */
	n = ((uint64_t)(uint32_t)(c1 - c0) * 8 + ticks / 2) / ticks;
	edges = n * LSE_EDGES;
	return (int64_t)(edges * hz * 1000 / (uint32_t)(c1 - c0));
}

/*
 * clock lse [drive] [timeout-ms]: start the LSE crystal, if it is not
 * running already, and say how long it took, then measure it against HSE.
 * The RTC keeps the clock it has: its source is chosen once per backup
 * domain reset, and this does not choose it. LSE is stopped again after,
 * its drive put back, unless it was running before or the RTC's clock is
 * LSE. drive is low (the reset value), mediumlow, mediumhigh or high, the
 * oscillator's drive level. The rate printed is TIM5's, which HSE clocks.
 */
static int cmd_clock_lse(const struct shell *sh, size_t argc, char **argv)
{
	static const struct stm32_pclken tim_gate = STM32_CLOCK_INFO(0, LSE_TIM_NODE);
	static const struct stm32_pclken tim_src = STM32_CLOCK_INFO(1, LSE_TIM_NODE);
	const struct device *rcc = DEVICE_DT_GET(STM32_CLOCK_CONTROL_NODE);
	unsigned long timeout = argc > 2 ? strtoul(argv[2], NULL, 10) : 5000;
	uint32_t drive = LL_RCC_LSEDRIVE_LOW, was = LL_RCC_LSEDRIVE_LOW, hz;
	bool started = false;
	int64_t mhz, t0;
	int rc = 0;

	if (argc > 1) {
		int i;

		for (i = 0; i < ARRAY_SIZE(lse_drive_names); i++) {
			if (!strcmp(argv[1], lse_drive_names[i]))
				break;
		}
		if (i == ARRAY_SIZE(lse_drive_names)) {
			shell_error(sh, "The drive is low, mediumlow, mediumhigh or high");
			return -EINVAL;
		}
		drive = lse_drive_ll[i];
	}
	if (timeout == 0 || timeout > 30000) {
		shell_error(sh, "Up to 30000 ms");
		return -EINVAL;
	}

	shell_print(sh, "RTC clock: %s", rtc_source_name());

	if (LL_RCC_LSE_IsReady()) {
		shell_print(sh, "LSE: running already, drive %s",
			    lse_drive_name(LL_RCC_LSE_GetDriveCapability()));
	} else {
		stm32_backup_domain_enable_access();
		was = LL_RCC_LSE_GetDriveCapability();
		LL_RCC_LSE_Disable();
		LL_RCC_LSE_SetDriveCapability(drive);
		LL_RCC_LSE_Enable();
		started = true;
		t0 = k_uptime_get();
		while (!LL_RCC_LSE_IsReady() && k_uptime_get() - t0 < timeout)
			k_msleep(1);
		if (!LL_RCC_LSE_IsReady()) {
			shell_error(sh, "LSE: not started within %lu ms, drive %s", timeout,
				    lse_drive_name(drive));
			rc = -ETIMEDOUT;
			goto out;
		}
		shell_print(sh, "LSE: started in %ld ms, drive %s", (long)(k_uptime_get() - t0),
			    lse_drive_name(drive));
	}

	if (clock_control_on(rcc, (clock_control_subsys_t)&tim_gate)) {
		shell_error(sh, "TIM5 has no clock");
		rc = -EIO;
		goto out;
	}
	if (clock_control_get_rate(rcc, (clock_control_subsys_t)&tim_src, &hz)) {
		clock_control_off(rcc, (clock_control_subsys_t)&tim_gate);
		shell_error(sh, "TIM5 has no clock rate");
		rc = -EIO;
		goto out;
	}
	LL_TIM_DisableCounter(TIM5);
	LL_TIM_SetPrescaler(TIM5, 0);
	LL_TIM_SetAutoReload(TIM5, UINT32_MAX);
	LL_TIM_SetRemap(TIM5, LL_TIM_TIM5_TI4_RMP_LSE);
	LL_TIM_IC_Config(TIM5, LL_TIM_CHANNEL_CH4,
			 LL_TIM_ACTIVEINPUT_DIRECTTI | LL_TIM_ICPSC_DIV8 | LL_TIM_IC_FILTER_FDIV1 |
				 LL_TIM_IC_POLARITY_RISING);
	LL_TIM_CC_EnableChannel(TIM5, LL_TIM_CHANNEL_CH4);
	LL_TIM_GenerateEvent_UPDATE(TIM5);
	LL_TIM_EnableCounter(TIM5);

	mhz = lse_measure(hz);

	LL_TIM_DisableCounter(TIM5);
	LL_TIM_CC_DisableChannel(TIM5, LL_TIM_CHANNEL_CH4);
	LL_TIM_SetRemap(TIM5, LL_TIM_TIM5_TI4_RMP_GPIO);
	clock_control_off(rcc, (clock_control_subsys_t)&tim_gate);

	if (mhz == -ETIMEDOUT) {
		shell_error(sh, "LSE: no edges reach TIM5 though LSERDY is set");
		rc = -EIO;
	} else if (mhz < 0) {
		shell_error(sh, "LSE: a capture was missed: run it again");
		rc = -EIO;
	} else {
		/* Tenths of a ppm from nominal */
		int64_t tenths = (mhz - LSE_HZ * 1000LL) * 10000 / LSE_HZ;
		int64_t mag = tenths < 0 ? -tenths : tenths;

		shell_print(sh, "LSE: %ld.%03ld Hz, %c%ld.%ld ppm, against HSE, TIM5 at %u Hz",
			    (long)(mhz / 1000), (long)(mhz % 1000), tenths < 0 ? '-' : '+',
			    (long)(mag / 10), (long)(mag % 10), hz);
	}

out:
	if (started) {
		if (LL_RCC_GetRTCClockSource() != LL_RCC_RTC_CLKSOURCE_LSE) {
			/* Off, and as it was: the drive holds until a backup domain reset */
			LL_RCC_LSE_Disable();
			LL_RCC_LSE_SetDriveCapability(was);
		}
		stm32_backup_domain_disable_access();
	}
	return rc;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_clock_cmds,
	SHELL_CMD_ARG(lse, NULL,
		      "[low|mediumlow|mediumhigh|high] [timeout-ms]: start the LSE crystal at the "
		      "drive, say how long it took, and measure it against HSE; the RTC's clock "
		      "is left as it is",
		      cmd_clock_lse, 1, 2),
	SHELL_SUBCMD_SET_END);
SHELL_CMD_REGISTER(clock, &sub_clock_cmds, "Clock tests", NULL);

#endif /* CONFIG_SOC_SERIES_STM32F7X && timers5 */
