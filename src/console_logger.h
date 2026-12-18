/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __CONSOLE_LOGGER_H__
#define __CONSOLE_LOGGER_H__

#include <zephyr/kernel.h>
#include <zephyr/devicetree.h>
#include <zephyr/spinlock.h>
#include <sys/types.h>

#ifdef CONFIG_APP_CONSOLE_LOGGER

#define NCONSOLE DT_NUM_INST_STATUS_OKAY(wallabmc_console_uart)

struct mux;

/* One wallabmc,console-uart devicetree node */
struct console {
	const char *name;
	const struct device *uart;
	uint32_t baud;			/* the rate it runs at: saved, or the devicetree's */
	uint32_t default_baud;		/* the devicetree's */
	const char *mux_label;		/* the board mux the UART is behind, NULL without one */
	const char *mux_route;		/* its route to the BMC */
	struct mux *mux;		/* the mux, found at init; NULL when it was not */
	bool ready;
	uint64_t received;
	int size;
	struct k_spinlock rx_lock;

	/* TX is serialized by tx_mutex; tx_done is given by the IRQ when
	 * the pending buffer has been fully pushed to the FIFO.
	 */
	struct k_mutex tx_mutex;
	struct k_sem tx_done;
	const uint8_t *tx_buf;
	size_t tx_len;
	size_t tx_pos;

	uint8_t *buf;

	struct k_work_delayable rx_work;
#ifdef CONFIG_CONSOLE_BRIDGE
	int tcp_eventfd;
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
	int ws_eventfd;
#endif
};

extern struct console consoles[NCONSOLE];

/* The saved baud rates, "<console>=<baud>\n" lines, at most this long */
#define CONSOLE_BAUDS_SAVED_MAX	(NCONSOLE * 32)

int console_logger_init(void);
/* The console with the label, or NULL */
struct console *console_find(const char *name);
/*
 * Set the UART's baud rate and keep it across reboots: -EINVAL for a rate
 * the UART does not take, -ENOTSUP when its driver cannot change rate,
 * -ENODEV before the console has started. When the rate cannot be saved
 * the UART is put back at its old rate and the save's error is returned;
 * a BMC without persistent storage (-ENODEV from the save) keeps the
 * rate until it reboots.
 */
int console_baud_set(struct console *c, uint32_t baud);
#ifdef CONFIG_APP_BOARD_TEST
/*
 * For the test build's console loop (src/board_test.c) alone. Set the
 * UART's rate alone, as console_baud_set() does before it saves, and
 * the console's with it: the driver's error, if any.
 */
int console_uart_baud(struct console *c, uint32_t baud);
/*
 * Hold the rates: no console_baud_set() runs, and so none saves the rates,
 * until the release. For a test that sets rates it does not keep: -EBUSY,
 * rather than a wait, when another has them.
 */
int console_bauds_hold(void);
void console_bauds_release(void);
#endif
/* Whether the UART reaches the BMC: true without a mux, else when the mux is on its route */
bool console_connected(const struct console *c);
ssize_t console_read(struct console *c, uint8_t *buf, size_t size, uint64_t *ppos);
int console_seek_end(struct console *c, uint64_t *ppos);
ssize_t console_write(struct console *c, const uint8_t *buf, size_t size);

/* The path of the console's websocket, with APP_WEB_TERMINAL_HOST_SERIAL */
const char *console_ws_path(const struct console *c);

/* The console's raw TCP port, with CONSOLE_BRIDGE */
uint16_t console_bridge_port(const struct console *c);
#else
static inline int console_logger_init(void) { return 0; }
#endif

#endif
