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

#define JTAG_NR_POLLFD 2

/*
 * The replies to a burst of commands go in one frame, whatever number of
 * reads the burst is taken in: OpenOCD waits for all of them, and of
 * several small frames the second would wait in TCP for the client's
 * ACK of the first. Room for the 255 replies OpenOCD asks for at a time
 * and one more read.
 */
#define JTAG_WS_REPLIES (256 + WS_BUF_SIZE)

/* One websocket endpoint per jtag, one client at a time */
struct jtag_websocket {
	char *path;
	struct jtag *jtag;

	const struct net_socket_service_desc *svc;

	/* eventfd for sending wakeups */
	int eventfd;

	struct ws_keepalive keepalive;

	/* Replies not yet sent */
	uint8_t replies[JTAG_WS_REPLIES];
	size_t nreplies;

	/** Array for sockets used by the websocket service. */
	struct zsock_pollfd fds[JTAG_NR_POLLFD];
};

static void ws_server_cb(struct net_socket_service_event *evt);

/* The websocket_unregister() wait is as for a console, see console_bridge_ws.c */
static void ws_end_client_connection(struct jtag_websocket *ws)
{
	LOG_INF("%s jtag: closing websocket #%d", ws->jtag->name, ws->fds[0].fd);

	jtag_mux_release(ws->jtag);
	jtag_pins_disable(ws->jtag);

	ws_keepalive_stop(&ws->keepalive);
	(void)net_socket_service_unregister(ws->svc);
	(void)websocket_unregister(ws->fds[0].fd);

	ws->fds[0].fd = -1;
	ws->nreplies = 0;
	jtag_port_release(ws->jtag);
}

static int ws_send_replies(struct jtag_websocket *ws)
{
	size_t n = ws->nreplies;

	ws->nreplies = 0;
	if (n > 0 && ws_send(ws->fds[0].fd, ws->replies, n, true) < 0) {
		LOG_WRN("%s: client send() error: %d", ws->jtag->name, errno);
		return -1;
	}

	return 0;
}

static void ws_server_cb(struct net_socket_service_event *evt)
{
	struct jtag_websocket *ws;
	struct jtag *jtag;
	uint8_t buf[WS_BUF_SIZE];
	bool quit = false;
	ssize_t rc;

	ws = (struct jtag_websocket *)evt->user_data;
	jtag = ws->jtag;

	if (evt->event.revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		/* The websocket has no getsockopt() for SO_ERROR: the flags are what there is */
		LOG_ERR("Websocket socket %d error, revents %x", evt->event.fd, evt->event.revents);

		if (evt->event.fd == ws->fds[0].fd)
			ws_end_client_connection(ws);

		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN))
		return;

	/*
	 * Zephyr has an issue with polling websockets, they have a framing
	 * buffer internally which can have readable data in it, but it does
	 * not signal poll() POLLIN if data had been read out of the socket.
	 * Until that issue is fixed, use an eventfd to signal the poll()
	 * to wake us up here any time we read the websocket and don't find
	 * it empty. A wake from the eventfd is a read of the websocket too:
	 * take the count and go on to it.
	 */
	if (evt->event.fd == ws->eventfd) {
		zvfs_eventfd_t data;
		zvfs_eventfd_read(ws->eventfd, &data);

		if (ws_keepalive_check(&ws->keepalive, ws->fds[0].fd) < 0) {
			LOG_WRN("%s jtag: client not answering pings, ending it", jtag->name);
			ws_end_client_connection(ws);
			return;
		}
	}

	rc = ws_recv(ws->fds[0].fd, buf, sizeof(buf), false, &ws->keepalive);
	if (rc < 0) {
		/*
		 * Nothing more is ready after a read that filled the buffer,
		 * or the client has sent a CLOSE: the replies to what came
		 * before go first
		 */
		if (ws_send_replies(ws) < 0 || rc != -EAGAIN)
			ws_end_client_connection(ws);
		return;
	}
	/* Come back for what may be behind the frame, see the poll comment above */
	zvfs_eventfd_write(ws->eventfd, 1);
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
			ws->replies[ws->nreplies++] = reply;

	}

	/*
	 * A read that did not fill the buffer has taken the last of what the
	 * client sent: its replies go now, in this turn. So do they at a
	 * quit, and when there is no room for another read's worth.
	 */
	if ((quit || (size_t)rc < sizeof(buf) ||
	     ws->nreplies > sizeof(ws->replies) - sizeof(buf)) &&
	    ws_send_replies(ws) < 0) {
		ws_end_client_connection(ws);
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

	/* Without the eventfd nothing would come back for buffered commands */
	if (ctx->eventfd < 0) {
		LOG_ERR("%s jtag: no eventfd, refusing the websocket client", jtag->name);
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
	jtag_pins_enable(jtag);
	if (!jtag_mux_hold(jtag)) {
		jtag_pins_disable(jtag);
		jtag_port_release(jtag);
		return -EBUSY;
	}

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN;
	ctx->fds[1].fd = ctx->eventfd;
	ctx->fds[1].events = ZSOCK_POLLIN;

	/* Before the service can run the callback, which checks it */
	ws_keepalive_start(&ctx->keepalive);

	ret = net_socket_service_register(ctx->svc, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		ws_keepalive_stop(&ctx->keepalive);
		jtag_mux_release(jtag);
		jtag_pins_disable(jtag);
		jtag_port_release(jtag);
		LOG_ERR("Failed to register socket service, %d", ret);
		goto error;
	}

	/*
	 * A first turn: commands that came along with the auth are in the
	 * framing buffer after the auth read, where poll() does not see them.
	 */
	zvfs_eventfd_write(ctx->eventfd, 1);

	LOG_INF("%s jtag: websocket client connected", jtag->name);

	return 0;

error:
	/* The HTTP server closes the websocket and the socket under it */
	ctx->fds[0].fd = -1;

	return ret;
}

/*
 * The socket service and the HTTP resource need a static definition per
 * jtag, so they are generated from the devicetree: the node's
 * dependency ordinal makes the names unique. The label ends the path,
 * and jtag_server_ws_init() puts it in lower case.
 */
#define WS_ID(what, id) UTIL_CAT(jtag_ws_##what##_, id)

#define JTAG_WS_DEFINE(id, path_)						\
	NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(WS_ID(svc, id), ws_server_cb, JTAG_NR_POLLFD);	\
	static struct jtag_websocket WS_ID(ctx, id) = {				\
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

		ws->eventfd = zvfs_eventfd(0, 0);
		if (ws->eventfd < 0)
			LOG_ERR("%s: no eventfd for the websocket (%d), see ZVFS_EVENTFD_MAX",
				ws->path, errno);
		ws_keepalive_init(&ws->keepalive, ws->eventfd);

		ws->fds[0].fd = -1;
		/* The websockets and the chains are both in devicetree order */
		ws->jtag = jtag_get_node(i);

		if (ws->jtag->enabled)
			LOG_INF("%s jtag: websocket at %s", ws->jtag->name, ws->path);
	}

	return 0;
}
