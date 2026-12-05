/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __JTAG_SERVER_TCP_H__
#define __JTAG_SERVER_TCP_H__

#ifdef CONFIG_JTAG_SERVER_TCP
int jtag_server_tcp_init(void);
#else
static inline int jtag_server_tcp_init(void) { return 0; }
#endif

#endif
