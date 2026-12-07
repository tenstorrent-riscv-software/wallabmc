/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef __WEBSOCKET_H__
#define __WEBSOCKET_H__

#include <zephyr/kernel.h>

/*
 * How much of a client's frame is read at a time, and sent at a time. A
 * ping longer than this is answered with its first WS_BUF_SIZE bytes and
 * the rest is dropped.
 */
#define WS_BUF_SIZE 64

/* The largest websocket frame header */
#define WS_HEADER_MAX 14

/*
 * The buffer the websocket layer parses a client's frames out of, given
 * to the HTTP server with the resource: one read's worth and a header.
 */
#define WS_FRAMING_BUF_SIZE (WS_BUF_SIZE + WS_HEADER_MAX)

/*
 * A client silent for CONFIG_NET_TCP_KEEPIDLE_DEFAULT seconds is sent a
 * PING, and ended when CONFIG_NET_TCP_KEEPCNT_DEFAULT pings,
 * CONFIG_NET_TCP_KEEPINTVL_DEFAULT seconds apart, go unanswered: the
 * times a TCP socket with SO_KEEPALIVE probes on, which a websocket's
 * socket cannot be given. Any frame from the client answers, a pong or
 * input. The work item only wakes the socket service thread through the
 * eventfd; the callback that serves the connection checks and pings.
 */
struct ws_keepalive {
	struct k_work_delayable work;
	int eventfd;
	int64_t heard;		/* uptime, ms, the client last sent a frame */
	int64_t due;		/* uptime, ms, the next check is due */
	unsigned int pings;	/* sent since the client was last heard from */
};

void ws_keepalive_init(struct ws_keepalive *ka, int eventfd);
void ws_keepalive_start(struct ws_keepalive *ka);
void ws_keepalive_stop(struct ws_keepalive *ka);
int ws_keepalive_check(struct ws_keepalive *ka, int fd);

ssize_t ws_send(int fd, const void *buf, size_t size, bool block);
/* 0 is a control frame dealt with; read again for what may be behind it */
ssize_t ws_recv(int fd, void *buf, size_t size, bool block, struct ws_keepalive *ka);

#endif
