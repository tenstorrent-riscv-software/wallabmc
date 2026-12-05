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

ssize_t ws_recv(int fd, void *buf, size_t size, bool block)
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
	} else if (message_type & WEBSOCKET_FLAG_CLOSE) {
		/* The status code in a CLOSE frame is not for the host */
		LOG_DBG("Websocket client closed connection");
		return -ENOTCONN;
	} else if (drain_partial) {
		if (!remaining)
			drain_partial = false;
		goto again;
	} else if (message_type & WEBSOCKET_FLAG_PING) {
		/*
		 * Echo the received payload back as a PONG. The short wait is
		 * for a client that has stopped reading, which holds the
		 * output up the same way, this being the one thread.
		 */
		websocket_send_msg(fd, ret > 0 ? buf : NULL, ret,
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
