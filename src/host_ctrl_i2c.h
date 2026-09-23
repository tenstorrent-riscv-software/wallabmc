/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __HOST_CTRL_I2C_H__
#define __HOST_CTRL_I2C_H__

#if defined(CONFIG_APP_HOST_CTRL_I2C)
int host_ctrl_i2c_init(void);
int host_ctrl_request_shutdown(void);
int host_ctrl_request_reboot(void);
#else /* defined(CONFIG_APP_HOST_CTRL_I2C) */
#include <errno.h>
static inline int host_ctrl_i2c_init(void) { return 0; }
static inline int host_ctrl_request_shutdown(void) { return -ENOTSUP; }
static inline int host_ctrl_request_reboot(void) { return -ENOTSUP; }
#endif /* defined(CONFIG_APP_HOST_CTRL_I2C) */

#endif /* __HOST_CTRL_I2C_H__ */
