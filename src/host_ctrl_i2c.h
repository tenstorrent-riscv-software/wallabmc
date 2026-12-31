/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __HOST_CTRL_I2C_H__
#define __HOST_CTRL_I2C_H__

#include <stdbool.h>

/*
 * Ask the host to shut down or reboot gracefully, by setting its
 * notification bit (and the alert GPIO). Returns 0 once the request is
 * pending, -ENODEV if the host control target isn't registered,
 * -EHOSTDOWN if the host is off, -ENOTSUP without host control.
 *
 * host_ctrl_available() says whether the target is registered, so the
 * requests can be offered at all.
 */
#if defined(CONFIG_APP_HOST_CTRL_I2C)
int host_ctrl_i2c_init(void);
int host_ctrl_request_shutdown(void);
int host_ctrl_request_reboot(void);
bool host_ctrl_available(void);
#else /* defined(CONFIG_APP_HOST_CTRL_I2C) */
#include <errno.h>
static inline int host_ctrl_i2c_init(void) { return 0; }
static inline int host_ctrl_request_shutdown(void) { return -ENOTSUP; }
static inline int host_ctrl_request_reboot(void) { return -ENOTSUP; }
static inline bool host_ctrl_available(void) { return false; }
#endif /* defined(CONFIG_APP_HOST_CTRL_I2C) */

#endif /* __HOST_CTRL_I2C_H__ */
