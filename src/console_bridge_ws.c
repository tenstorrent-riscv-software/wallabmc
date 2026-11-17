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
#include <errno.h>
#include <unistd.h>
#include <sys/socket.h>
#include <string.h>

#include "console_logger.h"
#include "http.h"

/* The console this bridge serves */
static struct console *const host = &consoles[0];

/*
 * Receive buffer size.
 * May not be much benefit to being larger than UART_TX_BUF_SIZE
 */
#define WS_RX_BUF_SIZE 32

/*
 * How long a send to a client may take: as long as a send() on the raw TCP
 * port waits. The sender holds the console's lock meanwhile.
 */
#define WS_SEND_TIMEOUT_MS CONFIG_NET_SOCKET_MAX_SEND_WAIT

struct host_websocket {
	/*
	 * The client: its socket in fds[0].fd, or -1, and whether the
	 * sender has yet to start on it. Whoever uses the socket or ends
	 * the client holds ws_lock: the sender from its look at the client
	 * to the end of its send, the socket service for a receive, the
	 * HTTP server to put a new client in the place of the old. A
	 * descriptor is reused as soon as it is closed: this way none is
	 * closed under a send, and nobody has an old client's.
	 */
        /** Array for sockets used by the websocket service. */
        struct zsock_pollfd fds[1];
	bool new_client;
};

/*
 * Defined here, not initialised with the rest: the HTTP callback takes it
 * even when the console did not start and console_bridge_ws_init() left
 * early.
 */
static K_MUTEX_DEFINE(ws_lock);

static struct host_websocket host_websocket;

static void ws_server_cb(struct net_socket_service_event *evt);

NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(host_console_ws_server, ws_server_cb, 1);

/*
 * Call with ws_lock held. websocket_unregister() closes the websocket,
 * and Zephyr then sends its CLOSE frame with no time limit: the lock is
 * held for as long as a client that has stopped reading takes to go.
 */
static void ws_end_client_connection(struct host_websocket *ws)
{
	LOG_INF("Closing connection to #%d", ws->fds[0].fd);

	(void)net_socket_service_unregister(&host_console_ws_server);
	(void)websocket_unregister(ws->fds[0].fd);

	ws->fds[0].fd = -1;
}

/* Call with ws_lock held. Ends a client it cannot send to. */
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

/* Call with ws_lock held, so do not block */
static ssize_t ws_recv(struct host_websocket *ws, void *buf, size_t size, bool block)
{
	ssize_t ret;
	uint32_t message_type = 0;
	uint64_t remaining;

	ret = websocket_recv_msg(ws->fds[0].fd, buf, size,
				&message_type, &remaining, block ? SYS_FOREVER_MS : 0);
	if (ret < 0) {
		LOG_DBG("Websocket client error %d", ret);
		if (ret == -EAGAIN && !block)
			return -EAGAIN;
		ws_end_client_connection(ws);
		return ret;
	} else if (message_type & WEBSOCKET_FLAG_CLOSE) {
		/* The status code in a CLOSE frame is not for the host */
		LOG_DBG("Websocket client closed connection");
		ws_end_client_connection(ws);
		return 0;
	}

	/* Nor is what a PING or PONG frame carries */
	if (message_type & (WEBSOCKET_FLAG_PING | WEBSOCKET_FLAG_PONG))
		return -EAGAIN;

	return ret;
}

#define STACK_SIZE K_THREAD_STACK_SIZEOF(socket_send_thread_stack_area)
#define PRIORITY   CONFIG_CONSOLE_BRIDGE_WS_PRIORITY

static K_THREAD_STACK_DEFINE(socket_send_thread_stack_area, CONFIG_CONSOLE_BRIDGE_WS_STACK_SIZE);
static struct k_thread socket_send_thread_data;

static void socket_send_thread(void *a, void *b, void *c)
{
	struct host_websocket *ws = &host_websocket;
	uint64_t pos = 0;
	uint8_t buf[64];

	while (1) {
		ssize_t nr, ret;

		k_mutex_lock(&ws_lock, K_FOREVER);
		if (ws->fds[0].fd == -1) {
			k_mutex_unlock(&ws_lock);
			k_event_wait_safe(&host->events, CONSOLE_EVENT_CLIENT_WS, false, K_FOREVER);
			continue;
		}

		if (ws->new_client) {
			ws->new_client = false;
			pos = 0;
		}

		ret = console_read(host, buf, sizeof(buf), &pos);
		if (ret < 0) {
			k_mutex_unlock(&ws_lock);
			continue;
		}
		if (ret == 0) {
			k_mutex_unlock(&ws_lock);
			k_event_wait_safe(&host->events, CONSOLE_EVENT_CLIENT_WS, false, K_FOREVER);
			continue;
		}

		nr = ret;
		ret = ws_send(ws, buf, nr, true);
		k_mutex_unlock(&ws_lock);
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

		k_mutex_lock(&ws_lock, K_FOREVER);
		if (evt->event.fd == ws->fds[0].fd) {
			ws_end_client_connection(ws);
		}
		k_mutex_unlock(&ws_lock);

		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN)) {
		return;
	}

	k_mutex_lock(&ws_lock, K_FOREVER);
	if (evt->event.fd == ws->fds[0].fd) {
		ret = ws_recv(ws, ws_recv_buf, sizeof(ws_recv_buf), false);
	}
	k_mutex_unlock(&ws_lock);

	/* Not under the lock: the write waits for the UART */
	if (ret > 0)
		console_write(host, ws_recv_buf, ret);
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

	k_mutex_lock(&ws_lock, K_FOREVER);

	if (ctx->fds[0].fd >= 0) {
		/* There is already a websocket connection to this shell,
		 * kick the previous connection out.
		 */
		ws_end_client_connection(ctx);
	}

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN;
	ctx->new_client = true;

	ret = net_socket_service_register(&host_console_ws_server, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		LOG_ERR("Failed to register socket service, %d", ret);
		goto error;
	}

	k_mutex_unlock(&ws_lock);

	LOG_INF("%s connected client", __func__);
	k_event_post(&host->events, CONSOLE_EVENT_CLIENT_WS);

	return 0;

error:
	if (ctx->fds[0].fd >= 0) {
		(void)zsock_close(ctx->fds[0].fd);
		ctx->fds[0].fd = -1;
	}
	k_mutex_unlock(&ws_lock);

	return ret;
}

/*
 * Not sure how to size this, the http server docs example has 1024
 * bytes, but 256 seems to be okay. Could it be possible that large
 * ws packets fail? Would need to test a bulk send from the client
 * end (paste into terminal or use wscat perhaps).
 */
static uint8_t ws_recv_buf_console_service[256];

struct http_resource_detail_websocket ws_res_detail_console_service = {
	.common = {
		.type = HTTP_RESOURCE_TYPE_WEBSOCKET,

		/* We need HTTP/1.1 GET method for upgrading */
		.bitmask_of_supported_http_methods = BIT(HTTP_GET),
	},
	.cb = console_ws_http_cb,
	.data_buffer = ws_recv_buf_console_service,
	.data_buffer_len = sizeof(ws_recv_buf_console_service),
	.user_data = &host_websocket,
};
ALL_HTTP_RESOURCE_DEFINE(host_console_ws, "/console/host",
			 &ws_res_detail_console_service);

int console_bridge_ws_init(void)
{
	if (!host->ready)
		return -ENODEV;

	LOG_INF("Starting host console websocket");

	memset(&host_websocket, 0, sizeof(host_websocket));
	host_websocket.fds[0].fd = -1;

	k_thread_create(&socket_send_thread_data, socket_send_thread_stack_area,
			STACK_SIZE,
			socket_send_thread,
			NULL, NULL, NULL,
			CONFIG_CONSOLE_BRIDGE_WS_PRIORITY, 0, K_NO_WAIT);

	k_thread_name_set(&socket_send_thread_data, "websocket_send");

	return 0;
}
