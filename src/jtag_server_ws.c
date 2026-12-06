/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(jtag_server_ws, LOG_LEVEL_INF);

#include <zephyr/zvfs/eventfd.h>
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
#include "websocket.h"

/*
 * Receive buffer size. Bitbang commands come a few at a time, but it is
 * also the largest control frame payload, so a ping is received whole and
 * echoed as a single pong.
 */
#define WS_RX_BUF_SIZE 128

/*
 * One websocket endpoint per jtag, one client at a time. fds[0] is the
 * client socket, or -1; fds[1] is the chain's eventfd, which wakes the
 * service for input the websocket holds that its poll() does not report.
 */
struct jtag_websocket {
	char *path;
	int jtag_nr;
	struct jtag *jtag;
	int eventfd;

	const struct net_socket_service_desc *svc;
	struct zsock_pollfd fds[2];
};

static void ws_server_cb(struct net_socket_service_event *evt);

static void ws_end_client_connection(struct jtag_websocket *ws)
{
	LOG_INF("%s jtag: closing websocket #%d", ws->jtag->name, ws->fds[0].fd);

	jtag_select(ws->jtag, ws->jtag->select_idle);
	jtag_pins_disable(ws->jtag);

	(void)net_socket_service_unregister(ws->svc);
	(void)websocket_unregister(ws->fds[0].fd);

	/* fds[0] last: once it is -1 the HTTP server's thread may take a new client */
	ws->fds[1].fd = -1;
	ws->fds[0].fd = -1;
	jtag_port_release(ws->jtag);
}

/*
 * Zephyr's websocket code reads more from the socket than it hands over,
 * keeping the rest in a buffer of its own that its poll() does not report,
 * so a batch of commands bigger than the read buffer would wait, after its
 * first read, for the next batch to wake the service, which a client that
 * wants its replies first never sends. So after a wake read on until
 * ws_recv returns -EAGAIN, nothing left; but a few reads at a time, a
 * client streaming 'Z' sleeps being able to hold the socket service
 * thread otherwise, and poke the chain's eventfd for the rest.
 *
 * All of which goes once Zephyr's websocket reports what it holds to
 * poll(), and one read a wake is enough.
 */
#define WS_RX_READS_PER_CALL 4

static void ws_pump_input(struct jtag_websocket *ws)
{
	struct jtag *jtag = ws->jtag;
	uint8_t buf[WS_RX_BUF_SIZE];
	uint8_t replies[WS_RX_BUF_SIZE];

	for (int i = 0; i < WS_RX_READS_PER_CALL; i++) {
		size_t nreplies = 0;
		bool quit = false;
		ssize_t rc;

		rc = ws_recv(ws->fds[0].fd, buf, sizeof(buf), false);
		if (rc < 0) {
			if (rc != -EAGAIN)
				ws_end_client_connection(ws);
			return;
		}
		if (rc == 0)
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

		if (nreplies > 0 && ws_send(ws->fds[0].fd, replies, nreplies, true) < 0) {
			LOG_WRN("%s: client send() error: %d", jtag->name, errno);
			ws_end_client_connection(ws);
			return;
		}
		if (quit) {
			ws_end_client_connection(ws);
			return;
		}
	}

	zvfs_eventfd_write(ws->eventfd, 1);
}

static void ws_server_cb(struct net_socket_service_event *evt)
{
	net_socklen_t optlen = sizeof(int);
	struct jtag_websocket *ws;
	int sock_error;

	ws = (struct jtag_websocket *)evt->user_data;

	if (evt->event.revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		(void)zsock_getsockopt(evt->event.fd, ZSOCK_SOL_SOCKET,
				       ZSOCK_SO_ERROR, &sock_error, &optlen);
		LOG_ERR("Websocket socket %d error (%d)", evt->event.fd, sock_error);

		if (evt->event.fd == ws->fds[0].fd) {
			ws_end_client_connection(ws);
		}

		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN)) {
		return;
	}

	if (evt->event.fd == ws->fds[1].fd) { /* Asked for another read */
		zvfs_eventfd_t data;

		zvfs_eventfd_read(ws->eventfd, &data);
	} else if (evt->event.fd != ws->fds[0].fd) {
		return;
	}

	ws_pump_input(ws);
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

	ret = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (ret < 0)
		return ret;

	if (!jtag->enabled) {
		LOG_ERR("%s jtag: chain not served", jtag->name);
		return -EIO;
	}
	if (ctx->fds[0].fd >= 0) {
		LOG_ERR("%s jtag: endpoint already in use", jtag->name);
		return -EBUSY;
	}
	if (!jtag_port_claim(ctx->jtag)) {
		LOG_ERR("%s jtag: jtag port already in use", jtag->name);
		return -EBUSY;
	}

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN;
	ctx->fds[1].fd = ctx->eventfd;
	ctx->fds[1].events = ZSOCK_POLLIN;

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

	/*
	 * Trigger a read: the auth read may have taken the client's first
	 * commands off the socket into the websocket's buffer, where poll()
	 * does not see them, and nothing would call for them until the next
	 * frame came.
	 */
	zvfs_eventfd_write(ctx->eventfd, 1);

	LOG_INF("%s jtag: websocket client connected", jtag->name);

	return 0;

error:
	if (ctx->fds[0].fd >= 0) {
		(void)zsock_close(ctx->fds[0].fd);
		ctx->fds[1].fd = -1;
		ctx->fds[0].fd = -1;
	}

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
 * jtag, so they are generated from the devicetree: the node's
 * dependency ordinal makes the names unique. The label ends the path,
 * and jtag_bridge_ws_init() puts it in lower case.
 */
#define WS_ID(what, id) UTIL_CAT(jtag_ws_##what##_, id)

#define JTAG_WS_DEFINE(id, path_)						\
	NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(WS_ID(svc, id), ws_server_cb, 2);	\
	static struct jtag_websocket WS_ID(ctx, id) = {				\
		.path = path_,							\
		.svc = &WS_ID(svc, id),						\
		.fds = { { .fd = -1 }, { .fd = -1 } },				\
	};									\
	static uint8_t WS_ID(buf, id)[WS_UPGRADE_BUF_SIZE];			\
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
		ws->fds[1].fd = -1;
		ws->eventfd = zvfs_eventfd(0, 0);
		if (ws->eventfd < 0)
			LOG_ERR("%s: eventfd failed: %d", ws->path, errno);
		/* The websockets and the chains are both in devicetree order */
		ws->jtag = jtag_get_node(i);

		if (ws->jtag->enabled)
			LOG_INF("%s jtag: websocket at %s", ws->jtag->name, ws->path);
	}

	return 0;
}
