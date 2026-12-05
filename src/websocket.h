/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef __WEBSOCKET_H__
#define __WEBSOCKET_H__

ssize_t ws_send(int fd, const void *buf, size_t size, bool block);
ssize_t ws_recv(int fd, void *buf, size_t size, bool block);

#endif
