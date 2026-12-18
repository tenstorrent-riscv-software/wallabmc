/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __CONSOLE_LOGGER_H__
#define __CONSOLE_LOGGER_H__

#include <zephyr/kernel.h>
#include <zephyr/devicetree.h>
#include <zephyr/spinlock.h>
#include <zephyr/sys/ring_buffer.h>
#include <zephyr/sys/slist.h>
#include <sys/types.h>

#ifdef CONFIG_APP_CONSOLE_LOGGER

#define NCONSOLE DT_NUM_INST_STATUS_OKAY(wallabmc_console_uart)

struct mux;

#define CONSOLE_TX_BUF_SIZE 64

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

	uint8_t tx_buf[CONSOLE_TX_BUF_SIZE];
	struct ring_buf tx_ring_buf;
	struct k_spinlock tx_lock;

	uint8_t *rx_buf;

	/* The console fds open on it, under fd_lock: see struct console_fd */
	sys_slist_t fds;
	struct k_spinlock fd_lock;

	struct k_work_delayable rx_work;
	struct k_work_delayable tx_work;
#ifdef CONFIG_CONSOLE_BRIDGE
	int tcp_in_eventfd;
	int tcp_out_eventfd;
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
	int ws_in_eventfd;
	int ws_out_eventfd;
#endif
};

extern struct console consoles[NCONSOLE];

/*
 * A poller's handle on a console: an fd, read, written, seeked and
 * polled, and nothing on it blocks. read() gives the console's output
 * from the fd's position, which moves on by what it gave, and EAGAIN
 * when there is none; the position is where the reader is in the log
 * the console keeps, and lseek() moves it: SEEK_SET from the oldest
 * byte kept, SEEK_END from the newest, SEEK_CUR from where it is, as a
 * sender that got only part of what it read out to its client seeks
 * back by the rest. write() puts input into the transmit buffer, as
 * much as it has room for, and EAGAIN when it has none.
 *
 * For poll(), POLLIN says the fd has output to read and POLLOUT that
 * the transmit buffer has room. The UART ISR raises the signal behind
 * the fd itself, so a wake is a wake: nothing runs in between. Both
 * are levels, so a poll with output unread or room unused returns at
 * once; a poller that is waiting for something else leaves them out of
 * its events, and the fd then takes no k_poll event. One poller per fd.
 */
struct console_fd {
	struct console *c;
	sys_snode_t node;		/* in the console's list */
	struct k_poll_signal sig;
	uint64_t pos;			/* the reader's position in the log, under the console's rx_lock */
	bool want_in;			/* polled for POLLIN: the RX ISR raises once for output */
	bool want_out;			/* polled for POLLOUT: the TX ISR raises once for room */
	bool room;			/* room came for a POLLOUT not yet reported */
};

/* Open an fd on the console, at its newest output: the fd, or -errno. cfd is the fd's for as long as it is open */
int console_fd_open(struct console_fd *cfd, struct console *c);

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
ssize_t console_read_async(struct console *c, uint8_t *data, size_t size, uint64_t *ppos);
void console_read_consume(struct console *c, size_t size, uint64_t *ppos);
int console_seek_end(struct console *c, uint64_t *ppos);
ssize_t console_write_async(struct console *c, const uint8_t *data, size_t size);

/* The path of the console's websocket, with APP_WEB_TERMINAL_HOST_SERIAL */
const char *console_ws_path(const struct console *c);

/* The console's raw TCP port, with CONSOLE_BRIDGE */
uint16_t console_bridge_port(const struct console *c);
#else
static inline int console_logger_init(void) { return 0; }
#endif

#endif
