/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(console_logger, LOG_LEVEL_INF);

#include <zephyr/zvfs/eventfd.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/shell/shell.h>
#include <errno.h>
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
#define BAUDS_SAVED_MAX (NCONSOLE * 32)

/* Over a change of rate and its saving: two at once must not save a stale snapshot */
static K_MUTEX_DEFINE(bauds_lock);

static int consoles_save(void)
{
	char buf[BAUDS_SAVED_MAX];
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
		return config_blob_delete(CONFIG_BLOB_CONSOLE_BAUDS);

	return config_blob_write(CONFIG_BLOB_CONSOLE_BAUDS, buf, len);
}

/* The saved rates into the consoles' baud, before their UARTs are configured */
static void consoles_load(void)
{
	char buf[BAUDS_SAVED_MAX + 1];
	char *line, *next;
	ssize_t len;

	len = config_blob_read(CONFIG_BLOB_CONSOLE_BAUDS, buf, BAUDS_SAVED_MAX);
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
 * Put the UART at a rate, under tx_mutex, and not before the last byte of
 * a transmission has left it: console_write() returns once the ISR has
 * filled the FIFO, and a driver turns the UART off to reconfigure it,
 * which would clip the byte still in the shift register. The wait is
 * the ISR's, where a driver's TX-complete query is defined, and bounded,
 * for a driver without one: two bytes at the slowest rate, and some. The
 * console's baud follows the UART's, for console_write()'s timeout; the
 * rate is not saved.
 */
int console_uart_baud(struct console *c, uint32_t baud)
{
	struct uart_config cfg;
	int rc;

	k_mutex_lock(&c->tx_mutex, K_FOREVER);

	c->tx_drain = true;
	k_sem_reset(&c->tx_done);
	uart_irq_tx_enable(c->uart);
	if (k_sem_take(&c->tx_done, K_MSEC(50)) < 0)
		uart_irq_tx_disable(c->uart);
	c->tx_drain = false;

	rc = uart_config_get(c->uart, &cfg);
	if (rc == 0) {
		cfg.baudrate = baud;
		rc = uart_configure(c->uart, &cfg);
	}
	if (rc == 0)
		c->baud = baud;
	k_mutex_unlock(&c->tx_mutex);

	return rc;
}

void console_bauds_hold(void)
{
	k_mutex_lock(&bauds_lock, K_FOREVER);
}

void console_bauds_release(void)
{
	k_mutex_unlock(&bauds_lock);
}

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
	rc = console_uart_baud(c, baud);
	if (rc == -ENOSYS || rc == -ENOTSUP) {
		LOG_ERR("%s console: the UART's driver cannot change its rate", c->name);
		rc = -ENOTSUP;
	} else if (rc) {
		LOG_ERR("%s console: %u baud refused: %d", c->name, (unsigned int)baud, rc);
		rc = -EINVAL;
	} else {
		if (baud != was)
			LOG_INF("%s console: %u baud", c->name, (unsigned int)baud);
		saved = consoles_save();
		if (saved && saved != -ENODEV)
			LOG_WRN("%s console: %u baud set but not saved: %d", c->name,
				(unsigned int)baud, saved);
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
	zvfs_eventfd_write(c->tcp_eventfd, 1);
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
	zvfs_eventfd_write(c->ws_eventfd, 1);
#endif
}

/* Delay notifying console readers of new data to coalesce data */
#define RX_DELAY_TIME_MS 5

static void rx_data_work_fn(struct k_work *work)
{
	struct k_work_delayable *dwork = k_work_delayable_from_work(work);
	struct console *c = CONTAINER_OF(dwork, struct console, rx_work);

	rx_eventfd_notify(c);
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
				int nr = uart_fifo_read(dev, c->buf + off, size);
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
			if (c->tx_pos < c->tx_len) {
				int nr = uart_fifo_fill(dev, c->tx_buf + c->tx_pos,
							c->tx_len - c->tx_pos);
				if (nr > 0)
					c->tx_pos += nr;
			}
			if (c->tx_pos >= c->tx_len) {
				/*
				 * A drain is done once the last byte has left,
				 * not just the FIFO: the interrupt stays on
				 * until then
				 */
				if (c->tx_drain) {
					int done = uart_irq_tx_complete(dev);

					if (done == 0)
						return;
					if (done < 0) {
						/* No such query: the bounded wait stands in */
						uart_irq_tx_disable(dev);
						return;
					}
				}
				uart_irq_tx_disable(dev);
				k_sem_give(&c->tx_done);
			}
		}
	}
}

ssize_t console_read(struct console *c, uint8_t *buf, size_t size, uint64_t *ppos)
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

	if (c->received < c->size) {
		start = 0;
	} else {
		start = c->received - c->size;
	}

	if (start > pos)
		pos = start; /* lost characters, advance pos */

	while (copied < size) {
		off = pos % c->size;
		len = MIN(c->received - pos, c->size - off);
		len = MIN(len, size - copied);
		if (len == 0)
			break;
		memcpy(buf + copied, c->buf + off, len);
		pos += len;
		copied += len;
	}

out:
	k_spin_unlock(&c->rx_lock, key);

	*ppos = pos;

	return copied ? copied : ret;
}

/*
 * Blocks until the ISR has pushed the whole buffer to the FIFO, but not
 * forever: a UART whose TX interrupt never fires must not wedge the
 * bridge that writes to it.
 */
ssize_t console_write(struct console *c, const uint8_t *buf, size_t size)
{
	ssize_t ret = size;

	if (!c->ready)
		return -ENODEV;

	k_mutex_lock(&c->tx_mutex, K_FOREVER);

	c->tx_buf = buf;
	c->tx_len = size;
	c->tx_pos = 0;
	k_sem_reset(&c->tx_done);

	uart_irq_tx_enable(c->uart);
	if (k_sem_take(&c->tx_done, K_MSEC(200 + size * 10 * 1000 / c->baud)) < 0) {
		uart_irq_tx_disable(c->uart);
		LOG_WRN("%s console: TX timed out after %u of %u bytes", c->name,
			(unsigned int)c->tx_pos, (unsigned int)size);
		ret = -ETIMEDOUT;
	}

	c->tx_buf = NULL;
	c->tx_len = 0;
	c->tx_pos = 0;

	k_mutex_unlock(&c->tx_mutex);
	return ret;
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

	consoles_load();

	for (i = 0; i < NCONSOLE; i++) {
		struct console *c = &consoles[i];
		const struct uart_config cfg = {
			.baudrate = c->baud,
			.parity = UART_CFG_PARITY_NONE,
			.stop_bits = UART_CFG_STOP_BITS_1,
			.data_bits = UART_CFG_DATA_BITS_8,
			.flow_ctrl = UART_CFG_FLOW_CTRL_NONE,
		};
		int ret;

		c->size = CONFIG_APP_CONSOLE_LOG_SIZE;
		k_mutex_init(&c->tx_mutex);
		k_sem_init(&c->tx_done, 0, 1);
		k_work_init_delayable(&c->rx_work, rx_data_work_fn);
#ifdef CONFIG_CONSOLE_BRIDGE
		c->tcp_eventfd = zvfs_eventfd(0, 0);
		if (c->tcp_eventfd < 0)
			LOG_ERR("%s console: no eventfd for the TCP bridge (%d), see ZVFS_EVENTFD_MAX",
				c->name, errno);
#endif
#ifdef CONFIG_APP_WEB_TERMINAL_HOST_SERIAL
		c->ws_eventfd = zvfs_eventfd(0, 0);
		if (c->ws_eventfd < 0)
			LOG_ERR("%s console: no eventfd for the websocket (%d), see ZVFS_EVENTFD_MAX",
				c->name, errno);
#endif
		c->buf = log_buffers[i];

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

/* The shell: console lists the consoles, console baud <console> [rate] shows or sets a rate */

static void console_show(const struct shell *sh, const struct console *c)
{
	shell_fprintf(sh, SHELL_NORMAL, "%-8s %s, %u baud", c->name, c->uart->name, c->baud);
	if (c->baud != c->default_baud)
		shell_fprintf(sh, SHELL_NORMAL, " (the devicetree's is %u)", c->default_baud);
	if (!c->ready)
		shell_fprintf(sh, SHELL_NORMAL, ", not started");
	if (c->mux)
		shell_fprintf(sh, SHELL_NORMAL, ", behind mux %s%s", c->mux_label,
			      console_connected(c) ? "" : ", routed away from the BMC");
	shell_fprintf(sh, SHELL_NORMAL, "\n");
}

static int cmd_console(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	for (int i = 0; i < NCONSOLE; i++)
		console_show(sh, &consoles[i]);

	return 0;
}

static int cmd_console_baud(const struct shell *sh, size_t argc, char **argv)
{
	struct console *c = console_find(argv[1]);
	unsigned long baud;
	char *end;
	int rc;

	if (!c) {
		shell_error(sh, "No console %s", argv[1]);
		return -ENOENT;
	}
	if (argc == 2) {
		console_show(sh, c);
		return 0;
	}
	baud = strtoul(argv[2], &end, 10);
	if (*end || !console_baud_ok(baud)) {
		shell_error(sh, "A baud rate is 1200 to 15000000");
		return -EINVAL;
	}
	rc = console_baud_set(c, baud);
	if (rc == -ENOTSUP)
		shell_error(sh, "%s: the UART's driver cannot change its rate", c->name);
	else if (rc == -ENODEV)
		shell_error(sh, "%s: not started", c->name);
	else if (rc)
		shell_error(sh, "%s: %lu baud refused", c->name, baud);
	else
		shell_print(sh, "%s: %lu baud", c->name, baud);

	return rc;
}

/* A set other files can add to */
SHELL_SUBCMD_SET_CREATE(sub_console_cmds, (console));
SHELL_SUBCMD_ADD((console), baud, NULL,
		 "<console> [rate]: show, or set and keep, the UART's baud rate",
		 cmd_console_baud, 2, 1);
SHELL_CMD_REGISTER(console, &sub_console_cmds,
		   "Host consoles: console lists them, console baud <console> <rate> sets a rate",
		   cmd_console);
