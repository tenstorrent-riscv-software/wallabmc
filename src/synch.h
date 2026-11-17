/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __EVENTS_H__
#define __EVENTS_H__

#include <zephyr/kernel.h>

/*
 * One bit per client of the console logger. The logger posts them all
 * when the host has sent something; a client posts its own when it has a
 * new connection to serve.
 */
#define CONSOLE_EVENT_CLIENT_TCP	BIT(0)
#define CONSOLE_EVENT_CLIENT_WS		BIT(1)
#define CONSOLE_EVENT_CLIENT_ALL	(CONSOLE_EVENT_CLIENT_TCP | CONSOLE_EVENT_CLIENT_WS)

extern struct k_event events;

#endif
