/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(websocket, LOG_LEVEL_INF);

#include <zephyr/net/socket.h>
#include <zephyr/net/socket_service.h>
#include <zephyr/net/http/service.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/websocket.h>
#include <zephyr/zvfs/eventfd.h>
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>
#include <sys/socket.h>
#include <string.h>

#include "websocket.h"

/*
 * How long a send to a client may take: as long as a send() on the raw TCP
 * port waits.
 */
#define WS_SEND_TIMEOUT_MS CONFIG_NET_SOCKET_MAX_SEND_WAIT

ssize_t ws_send(int fd, const void *buf, size_t size, bool block)
{
	size_t copied = 0;
	ssize_t ret;

	while (copied < size) {
		/*
		 * Binary format should be used because we can't control what the host
		 * sends, and text requires valid UTF-8 or the websocket connection gets
		 * closed.
		 */
		ret = websocket_send_msg(fd, (uint8_t *)buf + copied, size - copied,
					 WEBSOCKET_OPCODE_DATA_BINARY, false, true,
					 block ? WS_SEND_TIMEOUT_MS : 0);
		if (ret < 0) {
			if ((ret == -EAGAIN || ret == -ETIMEDOUT) && !block)
				return copied;
			LOG_ERR("Failed to send (err %zd), shutting down", ret);
			return ret;
		}

		copied += ret;
	}

	return copied;
}

#define WS_KEEPIDLE_MS (CONFIG_NET_TCP_KEEPIDLE_DEFAULT * MSEC_PER_SEC)
#define WS_KEEPINTVL_MS (CONFIG_NET_TCP_KEEPINTVL_DEFAULT * MSEC_PER_SEC)
#define WS_KEEPCNT CONFIG_NET_TCP_KEEPCNT_DEFAULT

static void ws_keepalive_work_fn(struct k_work *work)
{
	struct k_work_delayable *dwork = k_work_delayable_from_work(work);
	struct ws_keepalive *ka = CONTAINER_OF(dwork, struct ws_keepalive, work);

	zvfs_eventfd_write(ka->eventfd, 1);
}

void ws_keepalive_init(struct ws_keepalive *ka, int eventfd)
{
	k_work_init_delayable(&ka->work, ws_keepalive_work_fn);
	ka->eventfd = eventfd;
}

static void ws_keepalive_arm(struct ws_keepalive *ka, int64_t due)
{
	int64_t wait = due - k_uptime_get();

	ka->due = due;
	k_work_reschedule(&ka->work, K_MSEC(MAX(wait, 0)));
}

void ws_keepalive_start(struct ws_keepalive *ka)
{
	ka->heard = k_uptime_get();
	ka->pings = 0;
	ws_keepalive_arm(ka, ka->heard + WS_KEEPIDLE_MS);
}

void ws_keepalive_stop(struct ws_keepalive *ka)
{
	k_work_cancel_delayable(&ka->work);
}

/* Any frame from the client, input or a pong: the idle time starts over */
static void ws_keepalive_heard(struct ws_keepalive *ka)
{
	ka->heard = k_uptime_get();
	ka->pings = 0;
}

/*
 * From the service callback on a wake from the eventfd. Nothing to do
 * before the due time. At it, a client heard from since is left until
 * its idle time is up, an idle one is pinged and checked again after
 * the interval, and one that has had all its pings is given up.
 */
int ws_keepalive_check(struct ws_keepalive *ka, int fd)
{
	int64_t now = k_uptime_get();

	if (now < ka->due)
		return 0;

	if (ka->pings == 0 && now - ka->heard < WS_KEEPIDLE_MS) {
		ws_keepalive_arm(ka, ka->heard + WS_KEEPIDLE_MS);
		return 0;
	}

	if (ka->pings >= WS_KEEPCNT)
		return -ETIMEDOUT;

	/* The short wait is for a client that has stopped reading, as for a pong */
	websocket_send_msg(fd, NULL, 0, WEBSOCKET_OPCODE_PING, false, true, 1000);
	ka->pings++;
	ws_keepalive_arm(ka, now + WS_KEEPINTVL_MS);

	return 0;
}

/*
 * Read one frame of the client's: its data, or 0 for a control frame,
 * which is dealt with here. One control frame a call: this runs on the
 * thread that serves every client, so a client sending ping after ping
 * must not keep it, and the caller, which comes back after a read that
 * returned anything, picks up what is behind the frame. ka, if given, is
 * told of every frame the client sends.
 */
ssize_t ws_recv(int fd, void *buf, size_t size, bool block, struct ws_keepalive *ka)
{
	ssize_t ret;
	uint32_t message_type = 0;
	uint64_t remaining;
	bool drain_partial = false;

again:
	ret = websocket_recv_msg(fd, buf, size,
				&message_type, &remaining, block ? SYS_FOREVER_MS : 0);
	if (ret < 0) {
		if ((ret == -EAGAIN || ret == -EWOULDBLOCK) && !block)
			return -EAGAIN;  /* nothing more is ready: the drain below stops here */
		LOG_DBG("Websocket client error %d", (int)ret);
		return ret;
	}

	if (ka)
		ws_keepalive_heard(ka);

	if (message_type & WEBSOCKET_FLAG_CLOSE) {
		/* The status code in a CLOSE frame is not for the host */
		LOG_DBG("Websocket client closed connection");
		return -ENOTCONN;
	} else if (drain_partial) {
		/* The rest of a control frame too long for the buffer, dropped */
		if (remaining)
			goto again;
		return 0;
	} else if (message_type & WEBSOCKET_FLAG_PING) {
		/*
		 * Echo the received payload back as a PONG. The short wait is
		 * for a client that has stopped reading, which holds the
		 * output up the same way, this being the one thread.
		 */
		websocket_send_msg(fd, ret > 0 ? buf : NULL, ret,
				   WEBSOCKET_OPCODE_PONG, false, true, 1000);
		if (remaining) {
			drain_partial = true;
			goto again;
		}
		return 0;
	} else if (message_type & WEBSOCKET_FLAG_PONG) {
		/* An unsolicited pong is allowed, and is not console input */
		if (remaining) {
			drain_partial = true;
			goto again;
		}
		return 0;
	}

	return ret;
}
