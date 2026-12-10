# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0

if(CONFIG_APP_TEST_DISK)
  zephyr_library()
  zephyr_library_sources(test_disk.c)
endif()
