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

#define CONSOLE_NR_POLLFD 2

/*
 * One websocket endpoint per console, one client at a time. The socket
 * service thread owns the connection: it both sends console output and
 * receives client input, so nothing is concurrent and there is no lock.
 * fds[0] is the client socket, or -1; fds[1] is the console's eventfd,
 * which wakes the poll when there is output to send. pos is how far the
 * sender has read through the console's history.
 */
struct host_websocket {
	char *path;
	struct console *c;
	const struct net_socket_service_desc *svc;
	uint64_t pos;
	struct ws_keepalive keepalive;
	atomic_t connected;       /* a client is connected */
	struct zsock_pollfd fds[CONSOLE_NR_POLLFD];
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

	/*
	 * Atomics order previous stores, so this is a release that pairs
	 * with the acquire to connect the client, and after this a new
	 * client may be connected concurrently.
	 */
	atomic_clear(&ws->connected);
}

static void ws_server_cb(struct net_socket_service_event *evt)
{
	uint8_t buf[WS_BUF_SIZE];
	struct host_websocket *ws = (struct host_websocket *)evt->user_data;
	struct console *c = ws->c;
	ssize_t ret = 0;

	if (evt->event.revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		/* The websocket has no getsockopt() for SO_ERROR: the flags are what there is */
		LOG_ERR("Websocket socket %d error, revents %x", evt->event.fd, evt->event.revents);
		ws_end_client_connection(ws);
		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN))
		return;

	if (evt->event.fd == ws->fds[0].fd) { /* Client send data on WS */
		ssize_t wrote;

do_ws_recv:
		ret = ws_recv(ws->fds[0].fd, buf, sizeof(buf), false, &ws->keepalive);
		if (ret < 0) {
			if (ret != -EAGAIN)
				ws_end_client_connection(ws);
			return;
		}
		/*
		 * Zephyr has an issue with polling websockets, they have a framing
		 * buffer internally which can have readable data in it, but it does
		 * not signal poll() POLLIN if data had been read out of the socket.
		 * Until that issue is fixed, use an eventfd to signal the poll()
		 * to wake us up here any time we read the websocket and don't find
		 * it -EAGAIN.
		 */
		zvfs_eventfd_write(c->ws_out_eventfd, 1);

		if (ret == 0)
			return;

		wrote = console_write(c, buf, ret);
		if (wrote < ret) {
			/*
			 * The UART timed out mid-write. Writing on would put
			 * the next bytes where the dropped ones should be and
			 * silently desync the stream, so end the client instead
			 * and let it reconnect and retry.
			 */
			LOG_WRN("%s console: UART wrote %d of %d, ending the client",
				c->name, (int)(wrote < 0 ? 0 : wrote), (int)ret);
			ws_end_client_connection(ws);
		}

	} else if (evt->event.fd == ws->fds[1].fd) { /* Console has data */
		zvfs_eventfd_t data;
		ssize_t wrote;

		zvfs_eventfd_read(c->ws_out_eventfd, &data);

		if (ws_keepalive_check(&ws->keepalive, ws->fds[0].fd) < 0) {
			LOG_WRN("%s console: client not answering pings, ending it", c->name);
			ws_end_client_connection(ws);
			return;
		}

		/*
		 * One buffer a wake: ws_send() waits for the client to take
		 * it, so a client slower than the host's output would keep
		 * this going, and the socket service thread with it, which
		 * serves every console and JTAG chain, for as long as the
		 * output lasted. A full buffer means there may be more: poke
		 * the eventfd for another turn once the others have had theirs.
		 */
		ret = console_read_async(c, buf, sizeof(buf), &ws->pos);
		if (ret <= 0)
			goto do_ws_recv;

		wrote = ws_send(ws->fds[0].fd, buf, ret, true);
		if (wrote < ret) {
			LOG_WRN("%s console: websocket wrote %d of %d, ending the client",
				c->name, (int)(wrote < 0 ? 0 : wrote), (int)ret);
			ws_end_client_connection(ws);
			return;
		}
		console_read_consume(c, wrote, &ws->pos);
		if (ret == sizeof(buf))
			zvfs_eventfd_write(c->ws_out_eventfd, 1);
		goto do_ws_recv;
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

	/* Without the eventfd nothing would wake the service for output */
	if (c->ws_out_eventfd < 0) {
		LOG_ERR("%s console: no eventfd, refusing the websocket client", c->name);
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
		return ret;

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN | ZSOCK_POLLPRI |
			     ZSOCK_POLLERR | ZSOCK_POLLHUP;
	ctx->fds[1].fd = c->ws_out_eventfd;
	ctx->fds[1].events = ZSOCK_POLLIN;

	history = ws_wants_history(request_ctx);
	if (history)
		ctx->pos = 0;
	else
		console_seek_end(c, &ctx->pos);

	/* Before the service can run the callback, which checks it */
	ws_keepalive_start(&ctx->keepalive);

	ret = net_socket_service_register(ctx->svc, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		LOG_ERR("Failed to register socket service, %d", ret);
		ws_keepalive_stop(&ctx->keepalive);
		goto error;
	}

	/*
	 * A first turn for every client: to send the history it asked for,
	 * and to read what it sent along with its auth, which the auth read
	 * left in the framing buffer where poll() does not see it.
	 */
	zvfs_eventfd_write(c->ws_out_eventfd, 1);

	LOG_INF("%s console: websocket client connected%s", c->name, history ? " with history" : "");

	return 0;

error:
	/* The HTTP server closes the websocket and the socket under it */
	ctx->fds[0].fd = -1;
	ctx->fds[1].fd = -1;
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
		.fds = { { .fd = -1 }, { .fd = -1 } },				\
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
		ws_keepalive_init(&ws->keepalive, ws->c->ws_out_eventfd);

		LOG_INF("%s console: websocket at %s", ws->c->name, ws->path);
	}

	return 0;
}
