/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __HOST_EEPROM_H__
#define __HOST_EEPROM_H__

#if defined(CONFIG_APP_HOST_EEPROM)
int host_eeprom_init(void);
#else /* defined(CONFIG_APP_HOST_EEPROM) */
static inline int host_eeprom_init(void) { return 0; }
#endif /* defined(CONFIG_APP_HOST_EEPROM) */

#endif /* __HOST_EEPROM_H__ */
