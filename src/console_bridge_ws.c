/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(host_console_ws, LOG_LEVEL_INF);

#include <zephyr/zvfs/eventfd.h>
#include <zephyr/posix/fcntl.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/net/socket.h>
#include <zephyr/net/socket_service.h>
#include <zephyr/net/http/service.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/websocket.h>
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>
#include <sys/socket.h>
#include <string.h>

#include "console_logger.h"
#include "http.h"
#include "websocket.h"

#define CONSOLE_NR_POLLFD 3

/* Size for send and recv buffers. */
#define CONSOLE_WS_BUF_SIZE 64

/*
 * One websocket endpoint per console, one client at a time. The socket
 * service thread owns the connection: it both sends console output and
 * receives client input, so nothing is concurrent and there is no lock.
 * fds[0] is the client socket, or -1; fds[1] is the console fd: polled
 * for POLLIN, console output, while the socket takes it, and not while
 * output waits for the socket, and for POLLOUT, room in the console,
 * while input waits for it; fds[2] is the websocket's own eventfd,
 * polled for as long as the client lives, which the keepalive's work
 * item and a turn asked for wake it with. The console fd's position is
 * how far the sender has read through the console's log, and what a
 * short send left is seeked back to.
 */
struct host_websocket {
	char *path;
	struct console *c;
	const struct net_socket_service_desc *svc;
	struct ws_keepalive keepalive;
	atomic_t connected;       /* a client is connected */
	int ws_socket;
	struct console_fd cfd;
	int console_fd;
	int eventfd;			/* for the wakes: the keepalive's, and the turns it asks for itself */
	struct zsock_pollfd fds[CONSOLE_NR_POLLFD];
	uint8_t ws_recv_buf[CONSOLE_WS_BUF_SIZE];
	uint8_t ws_recv_buf_nr;
	uint8_t ws_recv_buf_pos;
};

/*
 * websocket_unregister() closes the websocket, and Zephyr then sends its
 * CLOSE frame with no time limit, so this blocks for as long as a client
 * that has stopped reading takes to go, its window being shut, so that
 * nothing times out while it lives. That is the client the keepalive
 * ends, and this is the one thread serving every console and chain. The
 * socket cannot be shut down first to make that send fail at once, since
 * the websocket fd has no shutdown; it takes a Zephyr change, there or
 * to bound the wait.
 */
static void ws_end_client_connection(struct host_websocket *ws)
{
	LOG_INF("%s console: closing websocket #%d", ws->c->name, ws->fds[0].fd);

	ws_keepalive_stop(&ws->keepalive);
	(void)net_socket_service_unregister(ws->svc);
	(void)websocket_unregister(ws->fds[0].fd);

	ws->fds[0].fd = -1;
	ws->fds[1].fd = -1;
	ws->fds[2].fd = -1;

	/*
	 * Atomics order previous stores, so this is a release that pairs
	 * with the acquire to connect the client, and after this a new
	 * client may be connected concurrently.
	 */
	atomic_clear(&ws->connected);
}

static ssize_t write_console_to_ws(struct host_websocket *ws)
{
	uint8_t buf[CONSOLE_WS_BUF_SIZE];
	ssize_t ret, got;

	/*
	 * Poll for output, which is a level: a full buffer sent leaves
	 * the rest for the next poll to return at once, after the other
	 * consoles and chains have had their turn.
	 */
	ws->fds[0].events &= ~ZSOCK_POLLOUT;
	ws->fds[1].events |= ZSOCK_POLLIN;

	got = read(ws->console_fd, buf, sizeof(buf));
	if (got < 0)
		return -errno;

	ret = ws_send(ws->fds[0].fd, buf, got, false);
	if (ret < 0) {
		/* Back to what was read, for the next send */
		(void)lseek(ws->console_fd, -got, SEEK_CUR);
		if (ret == -EAGAIN) {
			/* Poll for ws room, and not for output until it has some */
			ws->fds[0].events |= ZSOCK_POLLOUT;
			ws->fds[1].events &= ~ZSOCK_POLLIN;
		}
		return ret;
	}

	if (ret < got) {
		/* Back to what was not sent, and poll for ws room, not for output until it has some */
		(void)lseek(ws->console_fd, ret - got, SEEK_CUR);
		ws->fds[0].events |= ZSOCK_POLLOUT;
		ws->fds[1].events &= ~ZSOCK_POLLIN;
	}

	return ret;
}

/*
 * Come back for what may be behind the frame just read. Zephyr has an
 * issue with polling websockets: they have a framing buffer which can
 * hold readable data, read out of the socket already, that poll() does
 * not signal POLLIN for. Until that is fixed, the eventfd is written
 * for one more read, which finds the next frame or -EAGAIN.
 */
static void ws_read_again(struct host_websocket *ws)
{
	zvfs_eventfd_write(ws->eventfd, 1);
}

static ssize_t write_ws_to_console(struct host_websocket *ws)
{
	const uint8_t *buf;
	ssize_t ret;

	ws->fds[0].events &= ~ZSOCK_POLLIN;
	ws->fds[1].events &= ~ZSOCK_POLLOUT;

	if (ws->ws_recv_buf_nr == 0) {
		ret = ws_recv(ws->fds[0].fd, ws->ws_recv_buf, sizeof(ws->ws_recv_buf), false, &ws->keepalive);
		if (ret < 0) {
			if (ret == -EAGAIN) {
				/* Poll for ws data */
				ws->fds[0].events |= ZSOCK_POLLIN;
			}
			return ret;
		}
		if (ret == 0) {
			/* Poll for ws data */
			ws->fds[0].events |= ZSOCK_POLLIN;
			ws_read_again(ws);
			return ret;
		}
		ws->ws_recv_buf_pos = 0;
		ws->ws_recv_buf_nr = ret;
	}

	buf = &ws->ws_recv_buf[ws->ws_recv_buf_pos];
	ret = write(ws->console_fd, buf, ws->ws_recv_buf_nr);
	if (ret < 0) {
		ret = -errno;
		if (ret == -EAGAIN) {
			/* Poll for console room */
			ws->fds[1].events |= ZSOCK_POLLOUT;
		}
		return ret;
	}
	if (ret < ws->ws_recv_buf_nr) {
		/* Poll for console room, a level: what there is, the next poll returns at once */
		ws->fds[1].events |= ZSOCK_POLLOUT;
	} else {
		/* Poll for ws data */
		ws->fds[0].events |= ZSOCK_POLLIN;
		ws_read_again(ws);
	}

	ws->ws_recv_buf_pos += ret;
	ws->ws_recv_buf_nr -= ret;

	return ret;
}

static int ws_socket_event(struct net_socket_service_event *evt)
{
	struct host_websocket *ws = (struct host_websocket *)evt->user_data;
	ssize_t ret = 0;

	if (evt->event.revents & ZSOCK_POLLIN) {
		ret = write_ws_to_console(ws);
		if (ret < 0 && ret != -EAGAIN) {
			ws_end_client_connection(ws);
			return ret;
		}
	}

	if (evt->event.revents & ZSOCK_POLLOUT) {
		ret = write_console_to_ws(ws);
		if (ret < 0 && ret != -EAGAIN) {
			ws_end_client_connection(ws);
			return ret;
		}
	}

	return ret;
}

/* The console fd: POLLOUT for room for input that waits; POLLIN for output */
static int console_fd_event(struct net_socket_service_event *evt)
{
	struct host_websocket *ws = (struct host_websocket *)evt->user_data;
	ssize_t ret = 0;

	if (evt->event.revents & ZSOCK_POLLOUT) {
		ret = write_ws_to_console(ws);
		if (ret < 0 && ret != -EAGAIN) {
			ws_end_client_connection(ws);
			return ret;
		}
	}

	if (evt->event.revents & ZSOCK_POLLIN) {
		ret = write_console_to_ws(ws);
		if (ret < 0 && ret != -EAGAIN) {
			ws_end_client_connection(ws);
			return ret;
		}
	}

	return ret;
}

/*
 * The eventfd: a wake from the keepalive's work item, or a turn asked
 * for, which is a turn for input, what came with the auth or the frame
 * behind the one read.
 */
static int eventfd_event(struct net_socket_service_event *evt)
{
	struct host_websocket *ws = (struct host_websocket *)evt->user_data;
	struct console *c = ws->c;
	zvfs_eventfd_t data;
	ssize_t ret;

	zvfs_eventfd_read(ws->eventfd, &data);

	if (ws_keepalive_check(&ws->keepalive, ws->ws_socket) < 0) {
		LOG_WRN("%s console: client not answering pings, ending it", c->name);
		ws_end_client_connection(ws);
		return -EPIPE;
	}

	ret = write_ws_to_console(ws);
	if (ret < 0 && ret != -EAGAIN) {
		ws_end_client_connection(ws);
		return ret;
	}

	return ret;
}

static void ws_server_cb(struct net_socket_service_event *evt)
{
	struct host_websocket *ws = (struct host_websocket *)evt->user_data;
	struct console *c = ws->c;
	int err;

	if (evt->event.revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		/* The websocket has no getsockopt() for SO_ERROR: the flags are what there is */
		LOG_ERR("Websocket socket %d error, revents %x", evt->event.fd, evt->event.revents);
		ws_end_client_connection(ws);
		return;
	}

	if (evt->event.fd == ws->ws_socket) /* Websocket event */
		err = ws_socket_event(evt);
	else if (evt->event.fd == ws->console_fd) /* Console output or room */
		err = console_fd_event(evt);
	else if (evt->event.fd == ws->eventfd) /* A wake of the websocket's own */
		err = eventfd_event(evt);
	else
		return;

	/* Re-arm poll events, unless the client's connection was ended */
	if (err >= 0 || err == -EAGAIN) {
		int ret;
		ret = net_socket_service_register(ws->svc, ws->fds,
						  ARRAY_SIZE(ws->fds), ws);
		if (ret < 0) {
			/* Nothing would wake it again: end it so that a client can come back */
			LOG_ERR("%s console: socket service not re-registered: %d, ending the client",
				c->name, ret);
			ws_end_client_connection(ws);
		}
	}
}

/*
 * The URL's query string, if any, is the request data of a websocket
 * callback. "history=1" asks for the console history the BMC has kept
 * ahead of live output, which the web UI uses so that a person sees what
 * the host printed before they connected. A tool driving the console
 * gets live output only, as the telnet bridge sends.
 */
static bool ws_wants_history(const struct http_request_ctx *request_ctx)
{
	static const char history[] = "history=1";
	const char *p, *end;

	if (request_ctx->data_len == 0 || request_ctx->data[0] != '?')
		return false;

	p = (const char *)request_ctx->data + 1;
	end = (const char *)request_ctx->data + request_ctx->data_len;
	while (p < end) {
		const char *next = memchr(p, '&', end - p);

		if (next == NULL)
			next = end;
		if (next - p == sizeof(history) - 1 &&
		    memcmp(p, history, sizeof(history) - 1) == 0)
			return true;
		p = next + 1;
	}

	return false;
}

static int console_ws_http_cb(int ws_socket, struct http_request_ctx *request_ctx, void *user_data)
{
	struct host_websocket *ctx = user_data;
	struct console *c = ctx->c;
	bool history;
	int ret;

	if (ws_socket < 0) {
		LOG_ERR("Invalid socket %d", ws_socket);
		return -EBADF;
	}

	if (!c->ready) {
		LOG_ERR("%s console: not running", c->name);
		return -ENODEV;
	}

	/* Without the console fd nothing would wake the service for output, without the eventfd for its turns */
	if (ctx->console_fd < 0 || ctx->eventfd < 0) {
		LOG_ERR("%s console: no console fd or eventfd, refusing the websocket client", c->name);
		return -EIO;
	}

	/*
	 * Acquire the connected mutual exclusion. Pairs with clearing
	 * when the client disconnects.
	 */
	if (!atomic_cas(&ctx->connected, 0, 1)) {
		/*
		 * This console already has a client, and the socket service
		 * thread owns that connection: refuse the new one rather than
		 * tear the old one down from here and touch the TLS session
		 * from two threads. The HTTP server closes ws_socket on error.
		 *
		 * Refused before reading anything from it: the HTTP server
		 * gives every connection on this resource the one receive
		 * buffer, which the socket service thread is parsing the
		 * first client's frames out of, so the auth read of a second
		 * client would land on top of the first one's input.
		 */
		LOG_INF("%s console: busy, refusing a second websocket client", c->name);
		return -EBUSY;
	}

	ret = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (ret < 0)
		goto error;

	/* The history it asked for is from the oldest byte the log keeps; without it, from the newest */
	history = ws_wants_history(request_ctx);
	(void)lseek(ctx->console_fd, 0, history ? SEEK_SET : SEEK_END);

	/* Before the service can run the callback, which checks it */
	ws_keepalive_start(&ctx->keepalive);

	/*
	 * Immediately wake the client to read what it had sent along with
	 * its auth, which the auth read done above may have left in the
	 * websocket framing buffer where poll() does not see it. The
	 * history it asked for is output the console fd reports as it is.
	 */
	zvfs_eventfd_write(ctx->eventfd, 1);

	ctx->ws_socket = ws_socket;
	ctx->ws_recv_buf_nr = 0;  /* a client that went with input waiting for the UART left it here */
	ctx->ws_recv_buf_pos = 0;
	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN |
			     ZSOCK_POLLPRI | ZSOCK_POLLERR | ZSOCK_POLLHUP;
	ctx->fds[1].fd = ctx->console_fd;
	ctx->fds[1].events = ZSOCK_POLLIN;
	ctx->fds[2].fd = ctx->eventfd;
	ctx->fds[2].events = ZSOCK_POLLIN;

	ret = net_socket_service_register(ctx->svc, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		LOG_ERR("Failed to register socket service, %d", ret);
		ws_keepalive_stop(&ctx->keepalive);
		goto error;
	}

	LOG_INF("%s console: websocket client connected%s", c->name, history ? " with history" : "");

	return 0;

error:
	/* The HTTP server closes the websocket and the socket under it */
	ctx->fds[0].fd = -1;
	ctx->fds[1].fd = -1;
	ctx->fds[2].fd = -1;
	atomic_clear(&ctx->connected); /* Release client */

	return ret;
}

/*
 * The socket service and the HTTP resource need a static definition per
 * console, so they are generated from the devicetree: the node's
 * dependency ordinal makes the names unique. The label ends the path,
 * and console_bridge_ws_init() puts it in lower case.
 */
#define WS_ID(what, id) UTIL_CAT(console_ws_##what##_, id)

#define CONSOLE_WS_DEFINE(id, path_)						\
	NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(WS_ID(svc, id), ws_server_cb, CONSOLE_NR_POLLFD);	\
	static struct host_websocket WS_ID(ctx, id) = {				\
		.path = path_,							\
		.svc = &WS_ID(svc, id),						\
		.console_fd = -1,						\
		.eventfd = -1,							\
		.fds = { { .fd = -1 }, { .fd = -1 }, { .fd = -1 }, },		\
	};									\
	static uint8_t WS_ID(buf, id)[WS_FRAMING_BUF_SIZE];			\
	static struct http_resource_detail_websocket WS_ID(detail, id) = {	\
		.common = {							\
			.type = HTTP_RESOURCE_TYPE_WEBSOCKET,			\
										\
			/* We need HTTP/1.1 GET method for upgrading */		\
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),	\
		},								\
		.cb = console_ws_http_cb,					\
		.data_buffer = WS_ID(buf, id),					\
		.data_buffer_len = sizeof(WS_ID(buf, id)),			\
		.user_data = &WS_ID(ctx, id),					\
	};									\
	ALL_HTTP_RESOURCE_DEFINE(WS_ID(res, id), path_, &WS_ID(detail, id))

#define CONSOLE_WS_PATH "/console/"

#define CONSOLE_WS_NODE(node)							\
	static char WS_ID(path, DT_DEP_ORD(node))[] =				\
		CONSOLE_WS_PATH DT_PROP(node, label);				\
	CONSOLE_WS_DEFINE(DT_DEP_ORD(node), WS_ID(path, DT_DEP_ORD(node)));

DT_FOREACH_STATUS_OKAY(wallabmc_console_uart, CONSOLE_WS_NODE)

#define CONSOLE_WS_PTR(node) &WS_ID(ctx, DT_DEP_ORD(node)),

/* In the order of consoles[] */
static struct host_websocket *const wss[NCONSOLE] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_console_uart, CONSOLE_WS_PTR)
};

const char *console_ws_path(const struct console *c)
{
	return wss[c - consoles]->path;
}

int console_bridge_ws_init(void)
{
	for (int i = 0; i < NCONSOLE; i++) {
		struct host_websocket *ws = wss[i];
		char *p;

		/* Whatever the case of the label, the path is lower case */
		for (p = ws->path + strlen(CONSOLE_WS_PATH); *p; p++)
			*p = tolower((unsigned char)*p);

		ws->c = &consoles[i];
		ws->console_fd = console_fd_open(&ws->cfd, ws->c);
		if (ws->console_fd < 0)
			LOG_ERR("%s console: no console fd for the websocket: %d, see ZVFS_OPEN_MAX",
				ws->c->name, ws->console_fd);
		ws->eventfd = zvfs_eventfd(0, 0);
		if (ws->eventfd < 0)
			LOG_ERR("%s console: no eventfd for the websocket (%d), see ZVFS_EVENTFD_MAX",
				ws->c->name, errno);
		ws_keepalive_init(&ws->keepalive, ws->eventfd);

		LOG_INF("%s console: websocket at %s", ws->c->name, ws->path);
	}

	return 0;
}
