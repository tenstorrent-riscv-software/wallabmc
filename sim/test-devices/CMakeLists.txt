# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0

if(CONFIG_APP_TEST_DISK OR CONFIG_APP_TEST_FLASH)
  zephyr_library()
  zephyr_library_sources_ifdef(CONFIG_APP_TEST_DISK test_disk.c)
  zephyr_library_sources_ifdef(CONFIG_APP_TEST_FLASH test_flash.c)
endif()
