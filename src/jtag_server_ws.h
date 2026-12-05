/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef __JTAG_SERVER_WS_H__
#define __JTAG_SERVER_WS_H__

struct jtag;

int jtag_server_ws_init(void);
const char *jtag_ws_path(const struct jtag *jtag);
#endif
