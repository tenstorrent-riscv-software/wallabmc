/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(jtag_server_ws, LOG_LEVEL_INF);

#include <zephyr/posix/fcntl.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/net/socket.h>
#include <zephyr/net/socket_service.h>
#include <zephyr/net/http/service.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/websocket.h>
#include <ctype.h>
#include <errno.h>
#include <unistd.h>
#include <sys/socket.h>
#include <string.h>

#include "jtag.h"
#include "jtag_server_tcp.h"
#include "http.h"

/*
 * How much of a client's frame is read at a time, and sent at a time. A
 * ping longer than this is answered with its first WS_BUF_SIZE bytes and
 * the rest is dropped.
 */
#define WS_BUF_SIZE 64

/* The largest websocket frame header */
#define WS_HEADER_MAX 14

/*
 * How long a send to a client may take: as long as a send() on the raw TCP
 * port waits. The sender holds the jtag's lock meanwhile.
 */
#define WS_SEND_TIMEOUT_MS CONFIG_NET_SOCKET_MAX_SEND_WAIT

/* One websocket endpoint per jtag, one client at a time */
struct jtag_websocket {
	char *path;
	struct jtag *jtag;

	const struct net_socket_service_desc *svc;
	/** Array for sockets used by the websocket service. */
	struct zsock_pollfd fds[1];
	bool new_client;
};

static void ws_server_cb(struct net_socket_service_event *evt);

/* The websocket_unregister() wait is as for a console, see console_bridge_ws.c */
static void ws_end_client_connection(struct jtag_websocket *ws)
{
	LOG_INF("%s jtag: closing websocket #%d", ws->jtag->name, ws->fds[0].fd);

	jtag_select(ws->jtag, ws->jtag->select_idle);
	jtag_pins_disable(ws->jtag);

	(void)net_socket_service_unregister(ws->svc);
	(void)websocket_unregister(ws->fds[0].fd);

	ws->fds[0].fd = -1;
	jtag_port_release(ws->jtag);
}

static ssize_t ws_send(struct jtag_websocket *ws, const void *buf, size_t size, bool block)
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

static ssize_t ws_recv(struct jtag_websocket *ws, void *buf, size_t size, bool block)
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

static void ws_server_cb(struct net_socket_service_event *evt)
{
	struct jtag_websocket *ws;
	struct jtag *jtag;
	uint8_t buf[WS_BUF_SIZE];
	uint8_t replies[WS_BUF_SIZE];
	size_t nreplies = 0;
	bool quit = false;
	ssize_t rc;

	ws = (struct jtag_websocket *)evt->user_data;
	jtag = ws->jtag;

	if (evt->event.revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		/* The websocket has no getsockopt() for SO_ERROR: the flags are what there is */
		LOG_ERR("Websocket socket %d error, revents %x", evt->event.fd, evt->event.revents);

		if (evt->event.fd == ws->fds[0].fd) {
			ws_end_client_connection(ws);
		}

		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN)) {
		return;
	}

	if (evt->event.fd != ws->fds[0].fd)
		return;

	rc = ws_recv(ws, buf, sizeof(buf), false);
	if (rc <= 0)
		return;

	for (int n = 0; n < rc && !quit; n++) {
		unsigned char cmd = buf[n];
		unsigned char reply;
		bool has_reply;

		if (!jtag_remote_bitbang(jtag, cmd, &has_reply, &reply)) {
			LOG_INF("%s: client sent Quit.", jtag->name);
			quit = true; /* once the replies to what came before it have gone */
		} else if (has_reply)
			replies[nreplies++] = reply;

	}

	if (nreplies > 0 && ws_send(ws, replies, nreplies, true) < 0) {
		/* ws_send() has ended the client */
		LOG_WRN("%s: client send() error: %d", jtag->name, errno);
		return;
	}
	if (quit)
		ws_end_client_connection(ws);
}

static int jtag_ws_http_cb(int ws_socket, struct http_request_ctx *request_ctx, void *user_data)
{
	struct jtag_websocket *ctx = user_data;
	struct jtag *jtag = ctx->jtag;
	int ret;

	if (ws_socket < 0) {
		LOG_ERR("Invalid socket %d", ws_socket);
		return -EBADF;
	}

	if (!jtag->enabled) {
		LOG_ERR("%s jtag: chain not served", jtag->name);
		return -EIO;
	}

	/*
	 * Before reading anything from the new connection: the HTTP server
	 * gives every connection on this resource the one receive buffer,
	 * which the client the socket service thread is serving is parsing
	 * frames out of, so the auth read of a second client would land on
	 * top of the first one's commands.
	 */
	if (ctx->fds[0].fd >= 0) {
		LOG_ERR("%s jtag: endpoint already in use", jtag->name);
		return -EBUSY;
	}

	ret = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (ret < 0)
		return ret;

	if (!jtag_port_claim(ctx->jtag)) {
		LOG_ERR("%s jtag: jtag port already in use", jtag->name);
		return -EBUSY;
	}

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN;
	ctx->new_client = true;

	jtag_pins_enable(jtag);
	jtag_select(jtag, jtag->select_mcu);

	ret = net_socket_service_register(ctx->svc, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		jtag_select(jtag, jtag->select_idle);
		jtag_pins_disable(jtag);
		jtag_port_release(jtag);
		LOG_ERR("Failed to register socket service, %d", ret);
		goto error;
	}

	LOG_INF("%s jtag: websocket client connected", jtag->name);

	return 0;

error:
	/* The HTTP server closes the websocket and the socket under it */
	ctx->fds[0].fd = -1;

	return ret;
}

/*
 * The buffer the websocket layer parses a client's frames out of, given
 * to the HTTP server with the resource: one read's worth and a header.
 */
#define WS_FRAMING_BUF_SIZE (WS_BUF_SIZE + WS_HEADER_MAX)

/*
 * The socket service and the HTTP resource need a static definition per
 * jtag, so they are generated from the devicetree: the node's
 * dependency ordinal makes the names unique. The label ends the path,
 * and jtag_server_ws_init() puts it in lower case.
 */
#define WS_ID(what, id) UTIL_CAT(jtag_ws_##what##_, id)

#define JTAG_WS_DEFINE(id, path_)						\
	NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(WS_ID(svc, id), ws_server_cb, 1);	\
	static struct jtag_websocket WS_ID(ctx, id) = {				\
		.path = path_,							\
		.svc = &WS_ID(svc, id),						\
		.fds = { { .fd = -1 } },					\
	};									\
	static uint8_t WS_ID(buf, id)[WS_FRAMING_BUF_SIZE];			\
	static struct http_resource_detail_websocket WS_ID(detail, id) = {	\
		.common = {							\
			.type = HTTP_RESOURCE_TYPE_WEBSOCKET,			\
										\
			/* We need HTTP/1.1 GET method for upgrading */		\
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),	\
		},								\
		.cb = jtag_ws_http_cb,					\
		.data_buffer = WS_ID(buf, id),					\
		.data_buffer_len = sizeof(WS_ID(buf, id)),			\
		.user_data = &WS_ID(ctx, id),					\
	};									\
	ALL_HTTP_RESOURCE_DEFINE(WS_ID(res, id), path_, &WS_ID(detail, id))

#define JTAG_WS_PATH "/jtag/"

#define JTAG_WS_NODE(node)							\
	static char WS_ID(path, DT_DEP_ORD(node))[] =				\
		JTAG_WS_PATH DT_PROP(node, label);				\
	JTAG_WS_DEFINE(DT_DEP_ORD(node), WS_ID(path, DT_DEP_ORD(node)));

DT_FOREACH_STATUS_OKAY(wallabmc_jtag_gpio, JTAG_WS_NODE)

#define JTAG_WS_PTR(node) &WS_ID(ctx, DT_DEP_ORD(node)),

static struct jtag_websocket *const wss[NJTAG] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_jtag_gpio, JTAG_WS_PTR)
};

const char *jtag_ws_path(const struct jtag *jtag)
{
	for (int i = 0; i < NJTAG; i++) {
		if (wss[i]->jtag == jtag)
			return wss[i]->path;
	}
	return NULL;
}

int jtag_server_ws_init(void)
{
	for (int i = 0; i < NJTAG; i++) {
		struct jtag_websocket *ws = wss[i];
		char *p;

		/* Whatever the case of the label, the path is lower case */
		for (p = ws->path + strlen(JTAG_WS_PATH); *p; p++)
			*p = tolower((unsigned char)*p);

		ws->fds[0].fd = -1;
		/* The websockets and the chains are both in devicetree order */
		ws->jtag = jtag_get_node(i);

		if (ws->jtag->enabled)
			LOG_INF("%s jtag: websocket at %s", ws->jtag->name, ws->path);
	}

	return 0;
}
