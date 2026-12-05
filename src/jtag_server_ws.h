/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef __JTAG_SERVER_WS_H__
#define __JTAG_SERVER_WS_H__

struct jtag;

#ifdef CONFIG_JTAG_SERVER_WS
int jtag_server_ws_init(void);
const char *jtag_ws_path(const struct jtag *jtag);
#else
static inline int jtag_server_ws_init(void) { return 0; }
static inline const char *jtag_ws_path(const struct jtag *jtag) { return NULL; }
#endif
#endif
