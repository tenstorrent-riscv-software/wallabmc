/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(console_logger, LOG_LEVEL_INF);

#include <zephyr/zvfs/eventfd.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/net/socket.h>
#include <zephyr/sys/fdtable.h>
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

/*
 * The console fd. The ISR raises the fd's k_poll signal, which is what
 * poll() sleeps on for the fd, so a poller is readied from the interrupt
 * with nothing in between; raising a signal nobody is pended on sets a
 * bit. A raise is made once per poll, for the first byte or the room
 * that came: the poller finds the rest when it runs. The ISR raises only
 * what the poller asked for, so that every wake has an event to report:
 * the socket service thread ends itself on a poll that returns nothing.
 */
static const struct fd_op_vtable console_fd_vtable;

/* From the ISR: input data or output room has come for the fds polling for it */
static void console_fd_wake(struct console *c, bool wake_in, bool wake_out)
{
	struct console_fd *cfd;
	k_spinlock_key_t key;

	if (!wake_in && !wake_out)
		return;

	key = k_spin_lock(&c->fd_lock);
	SYS_SLIST_FOR_EACH_CONTAINER(&c->fds, cfd, node) {
		if (wake_in && cfd->want_in) {
			cfd->want_in = false;
			k_poll_signal_raise(&cfd->sig, 0);
		}
		if (wake_out && cfd->want_out) {
			cfd->want_out = false;
			cfd->room = true;
			k_poll_signal_raise(&cfd->sig, 0);
		}
	}
	k_spin_unlock(&c->fd_lock, key);
}

/*
 * The levels, under fd_lock alone: with one core a spinlock holds off
 * the ISR, which moves the received count and consumes the ring, and
 * the threads that fill it.
 */
static bool console_fd_output(struct console_fd *cfd, struct console *c)
{
	return cfd->pos < c->received;
}

static bool console_fd_room(struct console *c)
{
	return ring_buf_space_get(&c->tx_ring_buf) > 0;
}

/*
 * poll() takes the fd's k_poll event, and -EALREADY when there is
 * something already, so that it does not wait. The reset of the
 * signal, the asks and the checks are under fd_lock together: a raise
 * before them was for the last poll's asks and is wiped, and one after
 * is for this poll's, kept for k_poll() to see. Room the checks find
 * is latched as room the ISR raised for is: another writer can take
 * it before POLL_UPDATE, which must still have an event to report. An
 * fd polled for neither direction takes no k_poll event: ZVFS_POLL_MAX
 * counts those, and a socket polled for both directions takes two.
 */
static int console_fd_poll_prepare(struct console_fd *cfd, struct zsock_pollfd *pfd,
				   struct k_poll_event **pev, struct k_poll_event *pev_end)
{
	struct console *c = cfd->c;
	k_spinlock_key_t key;
	bool polled = (pfd->events & (ZSOCK_POLLIN | ZSOCK_POLLOUT)) != 0;
	bool ready;

	if (polled && *pev == pev_end)
		return -ENOMEM;

	key = k_spin_lock(&c->fd_lock);
	k_poll_signal_reset(&cfd->sig);
	cfd->want_in = (pfd->events & ZSOCK_POLLIN) != 0;
	cfd->want_out = (pfd->events & ZSOCK_POLLOUT) != 0;
	if (!cfd->want_out)
		cfd->room = false; /* room for a POLLOUT no longer asked for */
	ready = cfd->room;

	if (!ready && (pfd->events & ZSOCK_POLLIN))
		ready = console_fd_output(cfd, c);
	if (!ready && (pfd->events & ZSOCK_POLLOUT)) {
		cfd->room = console_fd_room(c);
		ready = cfd->room;
	}
	k_spin_unlock(&c->fd_lock, key);

	if (!polled)
		return 0; /* nothing to wait on, and no k_poll event taken */

	(*pev)->obj = &cfd->sig;
	(*pev)->type = K_POLL_TYPE_SIGNAL;
	(*pev)->mode = K_POLL_MODE_NOTIFY_ONLY;
	(*pev)->state = K_POLL_STATE_NOT_READY;
	(*pev)++;

	return ready ? -EALREADY : 0;
}

/*
 * What there is, into revents. Room that the TX ISR raised for, or
 * that POLL_PREPARE found, is reported even if a writer has since taken
 * it, so that the poll has its event: the writer's next write says
 * -EAGAIN and it polls again.
 */
static int console_fd_poll_update(struct console_fd *cfd, struct zsock_pollfd *pfd,
				  struct k_poll_event **pev)
{
	struct console *c = cfd->c;
	k_spinlock_key_t key;
	bool room = false;

	if (!(pfd->events & (ZSOCK_POLLIN | ZSOCK_POLLOUT)))
		return 0; /* no k_poll event was taken for it */

	(*pev)++;

	key = k_spin_lock(&c->fd_lock);
	if (pfd->events & ZSOCK_POLLOUT) {
		room = cfd->room;
		cfd->room = false;
	}

	if ((pfd->events & ZSOCK_POLLIN) && console_fd_output(cfd, c))
		pfd->revents |= ZSOCK_POLLIN;
	if ((pfd->events & ZSOCK_POLLOUT) && (room || console_fd_room(c)))
		pfd->revents |= ZSOCK_POLLOUT;
	k_spin_unlock(&c->fd_lock, key);

	return 0;
}

/* read(): output from the fd's position, which moves on by what was read; EAGAIN when there is none */
static ssize_t console_fd_read_op(void *obj, void *buf, size_t sz)
{
	struct console_fd *cfd = obj;
	ssize_t ret;

	ret = console_read_async(cfd->c, buf, sz, &cfd->pos);
	if (ret < 0) {
		errno = -ret;
		return -1;
	}
	console_read_consume(cfd->c, ret, &cfd->pos);

	return ret;
}

/* write(): input into the transmit buffer, as much as it has room for; EAGAIN when it has none */
static ssize_t console_fd_write_op(void *obj, const void *buf, size_t sz)
{
	struct console_fd *cfd = obj;
	ssize_t ret;

	ret = console_write_async(cfd->c, buf, sz);
	if (ret < 0) {
		errno = -ret;
		return -1;
	}

	return ret;
}

/*
 * lseek(): the fd's position in the log, given and returned as an offset
 * into what the log holds, from its oldest byte at 0 (SEEK_SET), from
 * the position now (SEEK_CUR), or from its newest (SEEK_END). A seek
 * before the oldest byte is to it, as a read that has fallen behind
 * starts there: the bytes are gone either way; a seek past the newest
 * is to the newest. The offsets are what fit off_t, which the count of
 * all the console ever received may not.
 */
static off_t console_fd_seek(struct console_fd *cfd, off_t offset, int whence)
{
	struct console *c = cfd->c;
	k_spinlock_key_t key;
	uint64_t start, from;
	int64_t to;

	if (!c->ready) {
		errno = ENODEV;
		return -1;
	}

	key = k_spin_lock(&c->rx_lock);
	start = c->received < c->size ? 0 : c->received - c->size;
	switch (whence) {
	case SEEK_SET:
		from = start;
		break;
	case SEEK_CUR:
		from = MAX(cfd->pos, start);
		break;
	case SEEK_END:
		from = c->received;
		break;
	default:
		k_spin_unlock(&c->rx_lock, key);
		errno = EINVAL;
		return -1;
	}
	to = (int64_t)from + offset;
	if (to < (int64_t)start)
		to = start;
	else if (to > (int64_t)c->received)
		to = c->received;
	cfd->pos = to;
	k_spin_unlock(&c->rx_lock, key);

	return to - start;
}

static int console_fd_close_op(void *obj)
{
	struct console_fd *cfd = obj;
	struct console *c = cfd->c;
	k_spinlock_key_t key;

	key = k_spin_lock(&c->fd_lock);
	sys_slist_find_and_remove(&c->fds, &cfd->node);
	k_spin_unlock(&c->fd_lock, key);

	return 0;
}

static int console_fd_ioctl_op(void *obj, unsigned int request, va_list args)
{
	struct console_fd *cfd = obj;

	switch (request) {
	case ZVFS_F_GETFL:
		return ZVFS_O_NONBLOCK;	/* nothing on it blocks */
	case ZVFS_F_SETFL:
		return 0;
	case ZFD_IOCTL_LSEEK: {
		off_t offset = va_arg(args, off_t);
		int whence = va_arg(args, int);

		return console_fd_seek(cfd, offset, whence);
	}
	case ZFD_IOCTL_POLL_PREPARE: {
		struct zsock_pollfd *pfd = va_arg(args, struct zsock_pollfd *);
		struct k_poll_event **pev = va_arg(args, struct k_poll_event **);
		struct k_poll_event *pev_end = va_arg(args, struct k_poll_event *);

		return console_fd_poll_prepare(cfd, pfd, pev, pev_end);
	}
	case ZFD_IOCTL_POLL_UPDATE: {
		struct zsock_pollfd *pfd = va_arg(args, struct zsock_pollfd *);
		struct k_poll_event **pev = va_arg(args, struct k_poll_event **);

		return console_fd_poll_update(cfd, pfd, pev);
	}
	default:
		errno = EOPNOTSUPP;
		return -1;
	}
}

static const struct fd_op_vtable console_fd_vtable = {
	.read = console_fd_read_op,
	.write = console_fd_write_op,
	.close = console_fd_close_op,
	.ioctl = console_fd_ioctl_op,
};

int console_fd_open(struct console_fd *cfd, struct console *c)
{
	k_spinlock_key_t key;
	int fd;

	fd = zvfs_reserve_fd();
	if (fd < 0)
		return -errno;

	memset(cfd, 0, sizeof(*cfd));
	cfd->c = c;
	k_poll_signal_init(&cfd->sig);

	key = k_spin_lock(&c->rx_lock);
	cfd->pos = c->received;
	k_spin_unlock(&c->rx_lock, key);
	key = k_spin_lock(&c->fd_lock);
	sys_slist_append(&c->fds, &cfd->node);
	k_spin_unlock(&c->fd_lock, key);

	zvfs_finalize_fd(fd, cfd, &console_fd_vtable);

	return fd;
}

static void uart_isr_cb(const struct device *dev, void *user_data)
{
	struct console *c = user_data;
	bool wake_in = false;
	bool wake_out = false;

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
				if (nr > 0) {
					wake_in = true;
					c->received += (size_t)nr;
				}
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
			} else {
				int nr = uart_fifo_fill(dev, data, len);
				if (nr < 0) {
					/* Driver error, clear the ring buffer */
					uart_irq_tx_disable(dev);
					nr = len;
				}
				if (nr > 0) {
					wake_out = true;
					ring_buf_consume(&c->tx_ring_buf, nr);
				}
			}
			if (TX_DELAY_TIME_MS)
				k_work_schedule(&c->tx_work, K_MSEC(TX_DELAY_TIME_MS));
			else
				k_work_schedule(&c->tx_work, K_NO_WAIT);
		}
	}

	console_fd_wake(c, wake_in, wake_out);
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
		sys_slist_init(&c->fds);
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
