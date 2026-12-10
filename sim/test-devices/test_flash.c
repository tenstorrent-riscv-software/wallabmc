/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * A flash for tests on QEMU, in front of the flash that its "backing"
 * property names. It hands every call on to that flash, but for what
 * the "testnor" shell command asks:
 *
 *   testnor slow <ms>        the next read takes that much longer: a
 *                            slow flash, or with enough of it a driver
 *                            that does not return
 *   testnor write-slow <ms>  the same for the next write
 *   testnor read-fail <n>    the nth read from now fails
 *   testnor write-fail <n>   the nth write from now fails
 *
 * As the flash behind it, it is started by the first job that needs it.
 */
#define DT_DRV_COMPAT wallabmc_test_flash

#include <zephyr/device.h>
#include <zephyr/drivers/flash.h>
#include <zephyr/kernel.h>
#include <zephyr/shell/shell.h>
#include <zephyr/sys/atomic.h>
#include <stdlib.h>

static const struct device *const backing = DEVICE_DT_GET(DT_INST_PHANDLE(0, backing));

static atomic_t test_slow_ms;	/* for the next read only */
static atomic_t test_write_slow_ms;	/* for the next write only */
static atomic_t test_read_fail;	/* reads to go until one fails */
static atomic_t test_write_fail;	/* writes to go until one fails */

/* True when the count that the shell command set runs out */
static bool test_due(atomic_t *count)
{
	return atomic_get(count) > 0 && atomic_dec(count) == 1;
}

static int test_read(const struct device *dev, off_t off, void *data, size_t len)
{
	int ms = atomic_set(&test_slow_ms, 0);

	if (ms > 0) {
		k_msleep(ms);
	}
	if (test_due(&test_read_fail)) {
		return -EIO;
	}

	return flash_read(backing, off, data, len);
}

static int test_write(const struct device *dev, off_t off, const void *data, size_t len)
{
	int ms = atomic_set(&test_write_slow_ms, 0);

	if (ms > 0) {
		k_msleep(ms);
	}
	if (test_due(&test_write_fail)) {
		return -EIO;
	}

	return flash_write(backing, off, data, len);
}

static int test_erase(const struct device *dev, off_t off, size_t size)
{
	return flash_erase(backing, off, size);
}

static const struct flash_parameters *test_parameters(const struct device *dev)
{
	return flash_get_parameters(backing);
}

static int test_size(const struct device *dev, uint64_t *size)
{
	return flash_get_size(backing, size);
}

static void test_layout(const struct device *dev, const struct flash_pages_layout **layout,
			size_t *layout_size)
{
	DEVICE_API_GET(flash, backing)->page_layout(backing, layout, layout_size);
}

static DEVICE_API(flash, test_flash_api) = {
	.read = test_read,
	.write = test_write,
	.erase = test_erase,
	.get_parameters = test_parameters,
	.get_size = test_size,
	.page_layout = test_layout,
};

static int test_flash_init(const struct device *dev)
{
	return device_is_ready(backing) ? 0 : device_init(backing);
}

DEVICE_DT_INST_DEFINE(0, test_flash_init, NULL, NULL, NULL, POST_KERNEL,
		      CONFIG_FLASH_INIT_PRIORITY, &test_flash_api);

static int cmd_slow(const struct shell *sh, size_t argc, char **argv)
{
	atomic_set(&test_slow_ms, atoi(argv[1]));

	return 0;
}

static int cmd_write_slow(const struct shell *sh, size_t argc, char **argv)
{
	atomic_set(&test_write_slow_ms, atoi(argv[1]));

	return 0;
}

static int cmd_read_fail(const struct shell *sh, size_t argc, char **argv)
{
	atomic_set(&test_read_fail, atoi(argv[1]));

	return 0;
}

static int cmd_write_fail(const struct shell *sh, size_t argc, char **argv)
{
	atomic_set(&test_write_fail, atoi(argv[1]));

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_testnor_cmds,
	SHELL_CMD_ARG(slow, NULL, "The next flash read takes <ms> longer", cmd_slow, 2, 0),
	SHELL_CMD_ARG(write-slow, NULL, "The next flash write takes <ms> longer",
		      cmd_write_slow, 2, 0),
	SHELL_CMD_ARG(read-fail, NULL, "The <n>th flash read from now fails",
		      cmd_read_fail, 2, 0),
	SHELL_CMD_ARG(write-fail, NULL, "The <n>th flash write from now fails",
		      cmd_write_fail, 2, 0),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(testnor, &sub_testnor_cmds, "Test: faults of the boot flash", NULL);
