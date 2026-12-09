/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __SD_H__
#define __SD_H__

#ifdef CONFIG_APP_SD
int sd_slot_init(void);
#else
static inline int sd_slot_init(void) { return 0; }
#endif

#endif
