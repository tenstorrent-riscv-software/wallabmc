/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef __WEBSOCKET_H__
#define __WEBSOCKET_H__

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

ssize_t ws_send(int fd, const void *buf, size_t size, bool block);
ssize_t ws_recv(int fd, void *buf, size_t size, bool block);

#endif
