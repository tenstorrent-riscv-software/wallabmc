/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __CONSOLE_LOGGER_H__
#define __CONSOLE_LOGGER_H__

#include <zephyr/kernel.h>
#include <zephyr/devicetree.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/spinlock.h>
#include <sys/types.h>

#ifdef CONFIG_APP_CONSOLE_LOGGER

#define NCONSOLE DT_NUM_INST_STATUS_OKAY(wallabmc_console_uart)

/*
 * One bit per client of the console logger. The logger posts them all
 * when the host has sent something; a client posts its own when it has a
 * new connection to serve.
 */
#define CONSOLE_EVENT_CLIENT_TCP	BIT(0)
#define CONSOLE_EVENT_CLIENT_WS		BIT(1)
#define CONSOLE_EVENT_CLIENT_ALL	(CONSOLE_EVENT_CLIENT_TCP | CONSOLE_EVENT_CLIENT_WS)

#define CONSOLE_MAX_CLIENTS		2

/* One wallabmc,console-uart devicetree node */
struct console {
	const char *name;
	const struct device *uart;
	uint32_t baud;
	struct gpio_dt_spec mux;	/* .port NULL without mux-select */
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

int console_logger_init(void);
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
