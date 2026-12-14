/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(console_logger, LOG_LEVEL_INF);

#include <zephyr/zvfs/eventfd.h>
#include <zephyr/drivers/uart.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "config.h"
#include "console_logger.h"
#include "muxes.h"

#define CONSOLE_MUX_LABEL(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (DT_PROP(DT_PHANDLE(node, mux), label)), (NULL))

#define CONSOLE_DEFINE(node) {							\
	.name = DT_PROP(node, label),						\
	.uart = DEVICE_DT_GET(DT_PHANDLE(node, uart)),				\
	.baud = DT_PROP_OR(DT_PHANDLE(node, uart), current_speed, 115200),	\
	.default_baud = DT_PROP_OR(DT_PHANDLE(node, uart), current_speed, 115200), \
	.mux_label = CONSOLE_MUX_LABEL(node),					\
	.mux_route = DT_PROP_OR(node, mux_route, NULL),				\
},

#define CONSOLE_CHECK(node)							\
	BUILD_ASSERT(DT_NODE_HAS_PROP(node, mux) ==				\
		     DT_NODE_HAS_PROP(node, mux_route),				\
		     DT_NODE_PATH(node) ": mux and mux-route go together");	\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (BUILD_ASSERT(DT_NODE_HAS_COMPAT(DT_PHANDLE(node, mux),	\
						     wallabmc_mux),		\
				  DT_NODE_PATH(node) ": mux is not a wallabmc,mux");), \
		    ())

DT_FOREACH_STATUS_OKAY(wallabmc_console_uart, CONSOLE_CHECK)

struct console consoles[NCONSOLE] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_console_uart, CONSOLE_DEFINE)
};

struct console *console_find(const char *name)
{
	for (int i = 0; i < NCONSOLE; i++) {
		if (!strcmp(consoles[i].name, name))
			return &consoles[i];
	}

	return NULL;
}

/* What a UART can be asked for; the driver refuses what it cannot make */
static bool console_baud_ok(unsigned long baud)
{
	return baud >= 1200 && baud <= 15000000;
}

/*
 * The rates set, kept as "<console>=<baud>\n" lines for the consoles off
 * their devicetree rate, so a console left alone follows a change of it.
 */
static int config_consoles_save(void)
{
	char buf[CONSOLE_BAUDS_SAVED_MAX];
	size_t len = 0;

	for (int i = 0; i < NCONSOLE; i++) {
		const struct console *c = &consoles[i];
		int n;

		if (c->baud == c->default_baud)
			continue;
		n = snprintf(buf + len, sizeof(buf) - len, "%s=%u\n", c->name,
			     (unsigned int)c->baud);
		if (n < 0 || len + n >= sizeof(buf))
			return -ENOSPC;
		len += n;
	}
	if (len == 0)
		return config_blob_delete(CONFIG_BLOB_BMC_UART_BAUDS);

	return config_blob_write(CONFIG_BLOB_BMC_UART_BAUDS, buf, len);
}

/* The saved rates into the consoles' baud, before their UARTs are configured */
static void config_consoles_load(void)
{
	char buf[CONSOLE_BAUDS_SAVED_MAX + 1];
	char *line, *next;
	ssize_t len;

	len = config_blob_read(CONFIG_BLOB_BMC_UART_BAUDS, buf, CONSOLE_BAUDS_SAVED_MAX);
	if (len < 0) {
		if (len != -ENOENT && len != -ENODEV)
			LOG_WRN("Saved baud rates not read: %zd", len);
		return;
	}
	buf[len] = '\0';

	for (line = buf; line && *line; line = next) {
		struct console *c;
		char *rate, *end;
		unsigned long baud;

		next = strchr(line, '\n');
		if (next)
			*next++ = '\0';
		rate = strchr(line, '=');
		if (!rate)
			continue;
		*rate++ = '\0';
		c = console_find(line);
		baud = strtoul(rate, &end, 10);
		if (!c || *end || !console_baud_ok(baud)) {
			LOG_WRN("Saved baud rate %s for console %s ignored", rate, line);
			continue;
		}
		c->baud = baud;
	}
}

/*
 * Set UART baud. This is unsynchronised vs RX and TX, by design. If a
 * sync is required it would have to serialise with RX/TX stream at a
 * different level.
 */
static int uart_baud_set(const struct device *uart, uint32_t baud)
{
	struct uart_config cfg;
	int rc;

	rc = uart_config_get(uart, &cfg);
	if (rc)
		return rc;

	cfg.baudrate = baud;
	return uart_configure(uart, &cfg);
}

/* The rates: console_baud_set() saves them all under it, see console_bauds_hold() */
static K_MUTEX_DEFINE(bauds_lock);

#ifdef CONFIG_APP_BOARD_TEST
int console_uart_baud(struct console *c, uint32_t baud)
{
	int rc = uart_baud_set(c->uart, baud);

	if (!rc)
		c->baud = baud;

	return rc;
}

int console_bauds_hold(void)
{
	return k_mutex_lock(&bauds_lock, K_MSEC(100)) ? -EBUSY : 0;
}

void console_bauds_release(void)
{
	k_mutex_unlock(&bauds_lock);
}
#endif /* CONFIG_APP_BOARD_TEST */

int console_baud_set(struct console *c, uint32_t baud)
{
	uint32_t was;
	int rc, saved;

	if (!console_baud_ok(baud))
		return -EINVAL;
	if (!c->ready)
		return -ENODEV;

	k_mutex_lock(&bauds_lock, K_FOREVER);
	was = c->baud;
	rc = uart_baud_set(c->uart, baud);
	if (rc == -ENOSYS) {
		LOG_ERR("%s console: the UART's driver cannot change its rate", c->name);
		rc = -ENOTSUP;
	} else if (rc) {
		/* -ENOTSUP among them: the STM32 driver's answer to a rate it cannot make */
		LOG_ERR("%s console: %u baud refused: %d", c->name, (unsigned int)baud, rc);
		rc = -EINVAL;
	} else {
		c->baud = baud;
		saved = config_consoles_save();
		if (saved && saved != -ENODEV) {
			/*
			 * Not kept, so not set: back to the rate that is kept.
			 * A driver that refuses keeps the rate it had, the new
			 * one, so the console's follows the put back.
			 */
			LOG_ERR("%s console: %u baud not saved: %d", c->name,
				(unsigned int)baud, saved);
			if (uart_baud_set(c->uart, was))
				LOG_ERR("%s console: not put back at %u baud", c->name,
					(unsigned int)was);
			else
				c->baud = was;
			rc = saved;
		} else if (baud != was) {
			LOG_INF("%s console: %u baud", c->name, (unsigned int)baud);
		}
	}
	k_mutex_unlock(&bauds_lock);

	return rc;
}

bool console_connected(const struct console *c)
{
	const char *route;

	if (!c->mux)
		return true;
	route = mux_active_route(c->mux);

	return route && !strcmp(route, c->mux_route);
}

static uint8_t log_buffers[NCONSOLE][CONFIG_APP_CONSOLE_LOG_SIZE];

static void rx_eventfd_notify(struct console *c)
{
#ifdef CONFIG_CONSOLE_BRIDGE
	zvfs_eventfd_write(c->tcp_out_eventfd, 1);
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
	zvfs_eventfd_write(c->ws_out_eventfd, 1);
#endif
}

static void tx_eventfd_notify(struct console *c)
{
#ifdef CONFIG_CONSOLE_BRIDGE
	zvfs_eventfd_write(c->tcp_in_eventfd, 1);
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
	zvfs_eventfd_write(c->ws_in_eventfd, 1);
#endif
}

/* Delay notifying console readers of new data, to coalesce operations */
#define RX_DELAY_TIME_MS 5

/* Delay notifying console writers of new space, to coalesce operations */
#define TX_DELAY_TIME_MS 1

static void rx_data_work_fn(struct k_work *work)
{
	struct k_work_delayable *dwork = k_work_delayable_from_work(work);
	struct console *c = CONTAINER_OF(dwork, struct console, rx_work);

	rx_eventfd_notify(c);
}

static void tx_data_work_fn(struct k_work *work)
{
	struct k_work_delayable *dwork = k_work_delayable_from_work(work);
	struct console *c = CONTAINER_OF(dwork, struct console, tx_work);

	tx_eventfd_notify(c);
}

static void uart_isr_cb(const struct device *dev, void *user_data)
{
	struct console *c = user_data;

	for(;;) {
		uart_irq_update(dev);
		if (!uart_irq_is_pending(dev))
			break;

		if (uart_irq_rx_ready(dev) > 0) {
			/*
			 * uart_fifo_read() must read all data from FIFO after
			 * uart_irq_rx_ready() returns true.
			 */
			for (;;) {
				k_spinlock_key_t key = k_spin_lock(&c->rx_lock);
				size_t off = c->received % c->size;
				size_t size = c->size - off;
				int nr = uart_fifo_read(dev, c->rx_buf + off, size);
				if (nr > 0)
					c->received += (size_t)nr;
				k_spin_unlock(&c->rx_lock, key);
				if (nr < 0 || (size_t)nr < size) /* short/zero reads and -ve errors */
					break;
			}
			if (RX_DELAY_TIME_MS)
				k_work_schedule(&c->rx_work, K_MSEC(RX_DELAY_TIME_MS));
			else
				k_work_schedule(&c->rx_work, K_NO_WAIT);
		}

		if (uart_irq_tx_ready(dev) > 0) {
			uint8_t *data;
			uint32_t len;

			len = ring_buf_get_ptr(&c->tx_ring_buf, &data, 0);
			if (len == 0) {
				uart_irq_tx_disable(dev);
				k_sem_give(&c->tx_done);
			} else {
				int nr = uart_fifo_fill(dev, data, len);
				if (nr < 0) {
					/* Driver error, clear the ring buffer */
					uart_irq_tx_disable(dev);
					nr = len;
				}
				ring_buf_consume(&c->tx_ring_buf, nr);
			}
			if (TX_DELAY_TIME_MS)
				k_work_schedule(&c->tx_work, K_MSEC(TX_DELAY_TIME_MS));
			else
				k_work_schedule(&c->tx_work, K_NO_WAIT);
		}
	}
}

/*
 * Non-blocking read from *ppos (or later, if the log has scrolled beyond it).
 *
 * Wait for more data by polling the eventfd. Eventfds are only armed after
 * more data comes in, not if there is data remaining, so a reader/poller must
 * not poll expecting a notification due to data available. Polling will work as
 * expected after a short or -EAGAIN read.
 */
ssize_t console_read_async(struct console *c, uint8_t *data, size_t size, uint64_t *ppos)
{
	uint64_t pos = *ppos;
	uint64_t start;
	int off, len;
	k_spinlock_key_t key;
	ssize_t ret = 0;
	size_t copied = 0;

	if (!c->ready)
		return -ENODEV;

	key = k_spin_lock(&c->rx_lock);
	if (pos > c->received) {
		ret = -EINVAL;
		goto out;
	}
	if (pos == c->received) {
		ret = -EAGAIN;
		goto out;
	}

	if (c->received < c->size) {
		start = 0;
	} else {
		start = c->received - c->size;
	}

	if (start > pos) {
		/* lost characters, advance pos */
		pos = start;
		*ppos = pos;
	}

	while (copied < size) {
		off = pos % c->size;
		len = MIN(c->received - pos, c->size - off);
		len = MIN(len, size - copied);
		if (len == 0)
			break;
		memcpy(data + copied, c->rx_buf + off, len);
		pos += len;
		copied += len;
	}

out:
	k_spin_unlock(&c->rx_lock, key);

	return copied ? copied : ret;
}

void console_read_consume(struct console *c, size_t size, uint64_t *ppos)
{
	*ppos += size;
}

/*
 * Non-blocking write. No atomicity, if the ring buffer fills it can be
 * interleaved with characters from other writers.
 *
 * Returns -EAGAIN if no data could be written (or < nr if fewer bytes than
 * intended were written).
 *
 * Wait for more data by polling the eventfd. Eventfds are only armed after
 * more data is sent, not if there is room remaining, so a writer/poller must
 * not poll expecting a notification due to room available. Poll will work as
 * expected after a short or -EAGAIN write.
 */
ssize_t console_write_async(struct console *c, const uint8_t *data, size_t size)
{
	k_spinlock_key_t key;
	uint32_t ret;

	if (!c->ready)
		return -ENODEV;

	key = k_spin_lock(&c->tx_lock);
	ret = ring_buf_put(&c->tx_ring_buf, data, size);
	k_spin_unlock(&c->tx_lock, key);

	if (ret == 0)
		return -EAGAIN;

	uart_irq_tx_enable(c->uart);

	return ret;
}

ssize_t console_write(struct console *c, const uint8_t *data, size_t size)
{
	size_t written = 0;

	k_mutex_lock(&c->tx_mutex, K_FOREVER);
	k_sem_reset(&c->tx_done);

	while (written < size) {
		ssize_t ret;

		ret = console_write_async(c, data + written, size - written);
		if (ret < 0) {
			if (ret != -EAGAIN) {
				k_mutex_unlock(&c->tx_mutex);
				return written ? written : ret;
			}

			if (k_sem_take(&c->tx_done, K_MSEC(200 + size * 10 * 1000 / c->baud)) < 0) {
				LOG_WRN("%s console: TX timed out after %u of %u bytes", c->name,
					(unsigned int)written, (unsigned int)size);
				k_mutex_unlock(&c->tx_mutex);
				return written ? written : -ETIMEDOUT;
			}

			continue;
		}

		written += ret;
	}

	k_mutex_unlock(&c->tx_mutex);

	return written;
}

int console_seek_end(struct console *c, uint64_t *ppos)
{
	k_spinlock_key_t key;

	if (!c->ready)
		return -ENODEV;

	key = k_spin_lock(&c->rx_lock);
	*ppos = c->received;
	k_spin_unlock(&c->rx_lock, key);

	return 0;
}

/* A console that fails to start is logged and skipped; the others carry on */
int console_logger_init(void)
{
	int i;

	config_consoles_load();

	for (i = 0; i < NCONSOLE; i++) {
		struct console *c = &consoles[i];
		struct uart_config cfg = {
			.baudrate = c->baud,
			.parity = UART_CFG_PARITY_NONE,
			.stop_bits = UART_CFG_STOP_BITS_1,
			.data_bits = UART_CFG_DATA_BITS_8,
			.flow_ctrl = UART_CFG_FLOW_CTRL_NONE,
		};
		int ret;

		c->size = CONFIG_APP_CONSOLE_LOG_SIZE;
		k_work_init_delayable(&c->rx_work, rx_data_work_fn);
		k_work_init_delayable(&c->tx_work, tx_data_work_fn);
#ifdef CONFIG_CONSOLE_BRIDGE
		c->tcp_in_eventfd = zvfs_eventfd(0, 0);
		c->tcp_out_eventfd = zvfs_eventfd(0, 0);
		if (c->tcp_in_eventfd < 0 || c->tcp_out_eventfd < 0)
			LOG_ERR("%s console: no eventfd for the TCP bridge (%d), see ZVFS_EVENTFD_MAX",
				c->name, errno);
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
		c->ws_in_eventfd = zvfs_eventfd(0, 0);
		c->ws_out_eventfd = zvfs_eventfd(0, 0);
		if (c->ws_in_eventfd < 0 || c->ws_out_eventfd < 0)
			LOG_ERR("%s console: no eventfd for the websocket (%d), see ZVFS_EVENTFD_MAX",
				c->name, errno);
#endif
		ring_buf_init(&c->tx_ring_buf, sizeof(c->tx_buf), c->tx_buf);
		c->rx_buf = log_buffers[i];

		/*
		 * The mux is the mux subsystem's, which routed it before this;
		 * the console only reports whether the UART reaches it, and
		 * works the same without the mux being known.
		 */
		if (c->mux_label && !IS_ENABLED(CONFIG_APP_MUXES)) {
			LOG_WRN("%s console: behind mux %s, and APP_MUXES is not built: its routing is not reported",
				c->name, c->mux_label);
		} else if (c->mux_label) {
			c->mux = mux_find(c->mux_label);
			if (!c->mux || !mux_has_route(c->mux, c->mux_route)) {
				LOG_ERR("%s console: no mux %s with route %s", c->name,
					c->mux_label, c->mux_route);
				c->mux = NULL;
			}
		}

		if (!device_is_ready(c->uart)) {
			LOG_ERR("%s console: UART not ready", c->name);
			continue;
		}

		/* A driver without runtime configuration already runs at the devicetree's speed */
		ret = uart_configure(c->uart, &cfg);
		if (ret < 0 && ret != -ENOSYS && c->baud != c->default_baud) {
			/*
			 * A saved rate the driver took when it was set, and refuses
			 * now, -ENOTSUP from the STM32 driver for a rate it cannot
			 * make: the devicetree's instead, so that the console
			 * starts and the shell or Redfish can set a rate again.
			 */
			LOG_WRN("%s console: saved %u baud refused: %d, the devicetree's %u instead",
				c->name, c->baud, ret, c->default_baud);
			c->baud = c->default_baud;
			cfg.baudrate = c->baud;
			ret = uart_configure(c->uart, &cfg);
		}
		if (ret < 0 && ret != -ENOSYS && ret != -ENOTSUP) {
			LOG_ERR("%s console: UART configure failed: %d", c->name, ret);
			continue;
		}
		if (ret < 0 && c->baud != c->default_baud) {
			LOG_WRN("%s console: the UART's driver cannot change its rate, saved %u baud ignored",
				c->name, c->baud);
			c->baud = c->default_baud;
		}

		ret = uart_irq_callback_user_data_set(c->uart, uart_isr_cb, c);
		if (ret < 0) {
			LOG_ERR("%s console: UART IRQ callback failed: %d", c->name, ret);
			continue;
		}

		uart_irq_rx_enable(c->uart);

		c->ready = true;

		if (c->baud != c->default_baud)
			LOG_INF("%s console on %s at %u baud, saved; the devicetree's is %u",
				c->name, c->uart->name, c->baud, c->default_baud);
		else
			LOG_INF("%s console on %s at %u baud", c->name, c->uart->name, c->baud);
	}

	return 0;
}
