# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0

if(CONFIG_APP_TEST_FAKE_I2C)
  zephyr_library()
  zephyr_library_sources(fake_i2c.c)
endif()
