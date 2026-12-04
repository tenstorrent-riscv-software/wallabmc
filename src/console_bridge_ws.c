/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(host_console_ws, LOG_LEVEL_INF);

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

/*
 * Receive buffer size. There may not be much benefit to being larger than
 * UART_TX_BUF_SIZE for console input, but it is also the largest control
 * frame payload, so a ping is received whole and echoed as a single pong.
 */
#define WS_RX_BUF_SIZE 125

/*
 * How long a send to a client may take: as long as a send() on the raw TCP
 * port waits. The sender holds the console's lock meanwhile.
 */
#define WS_SEND_TIMEOUT_MS CONFIG_NET_SOCKET_MAX_SEND_WAIT

/* One websocket endpoint per console, one client at a time */
struct host_websocket {
	char *path;
	struct console *c;
	const struct net_socket_service_desc *svc;
	/*
	 * The client: its socket in fds[0].fd, or -1, and whether the
	 * sender has yet to start on it. Whoever uses the socket or ends
	 * the client holds the lock: the sender from its look at the
	 * client to the end of its send, the socket service for a receive,
	 * the HTTP server to put a new client in the place of the old. A
	 * descriptor is reused as soon as it is closed: this way none is
	 * closed under a send, and nobody has an old client's.
	 */
	struct k_mutex lock;
        /** Array for sockets used by the websocket service. */
        struct zsock_pollfd fds[1];
	bool new_client;
	struct k_thread sender;
	/** Replay the console history to the new client before live output */
	bool history;
};

/*
 * Call with ws->lock held. websocket_unregister() closes the websocket,
 * and Zephyr then sends its CLOSE frame with no time limit: the lock is
 * held for as long as a client that has stopped reading takes to go.
 */
static void ws_end_client_connection(struct host_websocket *ws)
{
	LOG_INF("%s console: closing websocket #%d", ws->c->name, ws->fds[0].fd);

	(void)net_socket_service_unregister(ws->svc);
	(void)websocket_unregister(ws->fds[0].fd);

	ws->fds[0].fd = -1;
}

/* Call with ws->lock held. Ends a client it cannot send to. */
static ssize_t ws_send(struct host_websocket *ws, const void *buf, size_t size, bool block)
{
	size_t copied = 0;
	ssize_t ret;

	if (ws->fds[0].fd < 0) {
		return -ENOTCONN;
	}

	while (copied < size) {
		/*
		 * Binary format should be used because we can't control what the host
		 * sends, and text requires valid UTF-8 or the websocket connection gets
		 * closed.
		 */
		ret = websocket_send_msg(ws->fds[0].fd, (uint8_t *)buf + copied, size - copied,
					 WEBSOCKET_OPCODE_DATA_BINARY, false, true,
					 block ? WS_SEND_TIMEOUT_MS : 0);
		if (ret < 0) {
			if (errno == EAGAIN && !block)
				return copied;
			if (copied)
				ret = copied;
			else
				ret = -errno;
			LOG_ERR("Failed to send (err %zd), shutting down", ret);
			ws_end_client_connection(ws);
			return ret;
		}

		copied += ret;
	}

	return copied;
}

/* Call with ws->lock held, so do not block */
static ssize_t ws_recv(struct host_websocket *ws, void *buf, size_t size, bool block)
{
	ssize_t ret;
	uint32_t message_type = 0;
	uint64_t remaining;
	bool drain_partial = false;

again:
	ret = websocket_recv_msg(ws->fds[0].fd, buf, size,
				&message_type, &remaining, block ? SYS_FOREVER_MS : 0);
	if (ret < 0) {
		if ((ret == -EAGAIN || ret == -EWOULDBLOCK) && !block)
			return -EAGAIN;  /* nothing more is ready: the drain below stops here */
		LOG_DBG("Websocket client error %d", ret);
		ws_end_client_connection(ws);
		return ret;
	} else if (message_type & WEBSOCKET_FLAG_CLOSE) {
		/* The status code in a CLOSE frame is not for the host */
		LOG_DBG("Websocket client closed connection");
		ws_end_client_connection(ws);
		return 0;
	} else if (drain_partial) {
		if (!remaining)
			drain_partial = false;
		goto again;
	} else if (message_type & WEBSOCKET_FLAG_PING) {
		/*
		 * Echo the received payload back as a PONG. The lock keeps it
		 * out from between the sender's frames, and the short wait is
		 * for a client that has stopped reading, which holds the
		 * sender up the same way.
		 */
		websocket_send_msg(ws->fds[0].fd, ret > 0 ? buf : NULL, ret,
				   WEBSOCKET_OPCODE_PONG, false, true, 1000);
		if (remaining)
			drain_partial = true;
		goto again;
	} else if (message_type & WEBSOCKET_FLAG_PONG) {
		/* An unsolicited pong is allowed, and is not console input */
		if (remaining)
			drain_partial = true;
		goto again;
	}

	return ret;
}

static void socket_send_thread(void *a, void *unused1, void *unused2)
{
	struct host_websocket *ws = a;
	struct console *c = ws->c;
	uint64_t pos = 0;
	uint8_t buf[64];

	while (1) {
		ssize_t nr, ret;

		k_mutex_lock(&ws->lock, K_FOREVER);
		if (ws->fds[0].fd == -1) {
			k_mutex_unlock(&ws->lock);
			k_event_wait_safe(&c->events, CONSOLE_EVENT_CLIENT_WS, false, K_FOREVER);
			continue;
		}

		if (ws->new_client) {
			ws->new_client = false;
			if (ws->history)
				pos = 0;
			else
				console_seek_end(c, &pos);
		}

		ret = console_read(c, buf, sizeof(buf), &pos);
		if (ret < 0) {
			k_mutex_unlock(&ws->lock);
			continue;
		}
		if (ret == 0) {
			k_mutex_unlock(&ws->lock);
			k_event_wait_safe(&c->events, CONSOLE_EVENT_CLIENT_WS, false, K_FOREVER);
			continue;
		}

		nr = ret;
		ret = ws_send(ws, buf, nr, true);
		k_mutex_unlock(&ws->lock);
		if (ret < nr) {
			LOG_WRN("Socket send error: %d ret: %zd", errno, ret);
		}
	}
}

static uint8_t ws_recv_buf[WS_RX_BUF_SIZE];

static void ws_server_cb(struct net_socket_service_event *evt)
{
	net_socklen_t optlen = sizeof(int);
	struct host_websocket *ws;
	ssize_t ret = 0;
	int sock_error;

	ws = (struct host_websocket *)evt->user_data;

	if ((evt->event.revents & ZSOCK_POLLERR) ||
	    (evt->event.revents & ZSOCK_POLLNVAL)) {
		(void)zsock_getsockopt(evt->event.fd, ZSOCK_SOL_SOCKET,
				       ZSOCK_SO_ERROR, &sock_error, &optlen);
		LOG_ERR("Websocket socket %d error (%d)", evt->event.fd, sock_error);

		k_mutex_lock(&ws->lock, K_FOREVER);
		if (evt->event.fd == ws->fds[0].fd) {
			ws_end_client_connection(ws);
		}
		k_mutex_unlock(&ws->lock);

		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN)) {
		return;
	}

	/*
	 * Drain all that is ready, not one read's worth: the websocket code
	 * holds a frame the TLS layer has already taken off the socket, so
	 * POLLIN does not fire again for the rest of it. A frame bigger than
	 * the read buffer -- a YMODEM block sent to the host, say -- would
	 * otherwise reach the UART only as far as its first read until the
	 * next frame arrived to trigger another callback, which stop-and-wait
	 * YMODEM, with nothing following a block until it is acked, never
	 * sends. ws_recv returns -EAGAIN once nothing is left.
	 */
	do {
		k_mutex_lock(&ws->lock, K_FOREVER);
		if (evt->event.fd == ws->fds[0].fd) {
			ret = ws_recv(ws, ws_recv_buf, sizeof(ws_recv_buf), false);
		} else {
			ret = 0;
		}
		k_mutex_unlock(&ws->lock);

		/* Not under the lock: the write waits for the UART */
		if (ret > 0) {
			ssize_t wrote = console_write(ws->c, ws_recv_buf, ret);
			if (wrote < ret) {
				/*
				 * The UART timed out mid-write. Writing on would
				 * put the next bytes where the dropped ones should
				 * be and silently desync the stream, so end the
				 * client instead and let it reconnect and retry.
				 */
				LOG_WRN("%s console: UART wrote %d of %d, ending the client",
					ws->c->name, (int)(wrote < 0 ? 0 : wrote), (int)ret);
				k_mutex_lock(&ws->lock, K_FOREVER);
				if (evt->event.fd == ws->fds[0].fd) {
					ws_end_client_connection(ws);
				}
				k_mutex_unlock(&ws->lock);
				return;
			}
		}
	} while (ret > 0);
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
	int ret;

	if (ws_socket < 0) {
		LOG_ERR("Invalid socket %d", ws_socket);
		return -EBADF;
	}

	ret = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (ret < 0)
		return ret;

	if (!ctx->c->ready) {
		LOG_ERR("%s console: not running", ctx->c->name);
		return -ENODEV;
	}

	k_mutex_lock(&ctx->lock, K_FOREVER);

	if (ctx->fds[0].fd >= 0) {
		/* There is already a websocket connection to this console,
		 * kick the previous connection out.
		 */
		ws_end_client_connection(ctx);
	}

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN;
	ctx->history = ws_wants_history(request_ctx);
	ctx->new_client = true;

	ret = net_socket_service_register(ctx->svc, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		LOG_ERR("Failed to register socket service, %d", ret);
		goto error;
	}

	k_mutex_unlock(&ctx->lock);

	LOG_INF("%s console: websocket client connected%s", ctx->c->name, ctx->history ? " with history" : "");
	k_event_post(&ctx->c->events, CONSOLE_EVENT_CLIENT_WS);

	return 0;

error:
	if (ctx->fds[0].fd >= 0) {
		(void)zsock_close(ctx->fds[0].fd);
		ctx->fds[0].fd = -1;
	}
	k_mutex_unlock(&ctx->lock);

	return ret;
}

/*
 * Not sure how to size this, the http server docs example has 1024
 * bytes, but 256 seems to be okay. Could it be possible that large
 * ws packets fail? Would need to test a bulk send from the client
 * end (paste into terminal or use wscat perhaps).
 */
#define WS_UPGRADE_BUF_SIZE 256

/*
 * The socket service and the HTTP resource need a static definition per
 * console, so they are generated from the devicetree: the node's
 * dependency ordinal makes the names unique. The label ends the path,
 * and console_bridge_ws_init() puts it in lower case.
 */
#define WS_ID(what, id) UTIL_CAT(console_ws_##what##_, id)

#define CONSOLE_WS_DEFINE(id, path_)						\
	NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(WS_ID(svc, id), ws_server_cb, 1);	\
	static struct host_websocket WS_ID(ctx, id) = {				\
		.path = path_,							\
		.svc = &WS_ID(svc, id),						\
		.fds = { { .fd = -1 } },					\
	};									\
	static uint8_t WS_ID(buf, id)[WS_UPGRADE_BUF_SIZE];			\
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

static K_THREAD_STACK_ARRAY_DEFINE(ws_stacks, NCONSOLE, CONFIG_CONSOLE_BRIDGE_WS_STACK_SIZE);

const char *console_ws_path(const struct console *c)
{
	return wss[c - consoles]->path;
}

int console_bridge_ws_init(void)
{
	int i;

	for (i = 0; i < NCONSOLE; i++) {
		struct host_websocket *ws = wss[i];
		char name[24];
		char *p;

		/* Whatever the case of the label, the path is lower case */
		for (p = ws->path + strlen(CONSOLE_WS_PATH); *p; p++)
			*p = tolower((unsigned char)*p);

		ws->c = &consoles[i];
		k_mutex_init(&ws->lock);
		if (!ws->c->ready)
			continue;

		k_thread_create(&ws->sender, ws_stacks[i],
				K_THREAD_STACK_SIZEOF(ws_stacks[i]),
				socket_send_thread,
				ws, NULL, NULL,
				CONFIG_CONSOLE_BRIDGE_WS_PRIORITY, 0, K_NO_WAIT);

		snprintf(name, sizeof(name), "%s ws", ws->c->name);
		k_thread_name_set(&ws->sender, name);
		LOG_INF("%s console: websocket at %s", ws->c->name, ws->path);
	}

	return 0;
}
