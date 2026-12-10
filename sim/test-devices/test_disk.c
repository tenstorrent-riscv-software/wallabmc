/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * A disk for tests on QEMU, in front of the disk that its "backing"
 * property names. It hands every read and write on to that disk, but
 * for what the "testsd" shell command asks:
 *
 *   testsd slow <ms>        the next read takes that much longer: a slow
 *                           card, or with enough of it a driver that
 *                           does not return
 *   testsd write-slow <ms>  the same for the next write
 *   testsd read-fail <n>    the nth read from now fails
 *   testsd read-flip <n>    the nth read from now returns its last byte
 *                           wrong
 *   testsd write-fail <n>   the nth write from now fails
 *
 * With "gap-sectors" the disk is a card far larger than the one behind
 * it: the first half of the backing disk is the start of the card and
 * the second half its end. The sectors between the two read as zeros
 * and fail a write. So a test reaches offsets beyond 4 GiB with a RAM
 * disk of four sectors.
 */
#define DT_DRV_COMPAT wallabmc_test_disk

#include <zephyr/drivers/disk.h>
#include <zephyr/init.h>
#include <zephyr/kernel.h>
#include <zephyr/shell/shell.h>
#include <zephyr/storage/disk_access.h>
#include <zephyr/sys/atomic.h>
#include <stdlib.h>
#include <string.h>

#define BACKING		DT_INST_PROP(0, backing)
#define GAP		DT_INST_PROP(0, gap_sectors)
#define SECTOR		512

static atomic_t test_slow_ms;	/* for the next read only */
static atomic_t test_write_slow_ms;	/* for the next write only */
static atomic_t test_read_fail;	/* reads to go until one fails */
static atomic_t test_read_flip;	/* reads to go until one comes back wrong */
static atomic_t test_write_fail;	/* writes to go until one fails */

/* True when the count that the shell command set runs out */
static bool test_due(atomic_t *count)
{
	return atomic_get(count) > 0 && atomic_dec(count) == 1;
}

/*
 * Where the card's sector is on the backing disk, or -ENOENT for one
 * in the gap, or -EINVAL for one beyond the end of the card.
 */
static int test_map(uint32_t sector, uint32_t *backing)
{
	uint32_t count;

	if (disk_access_ioctl(BACKING, DISK_IOCTL_GET_SECTOR_COUNT, &count) != 0) {
		return -EIO;
	}
	if (sector < count / 2) {
		*backing = sector;
		return 0;
	}
	if (sector < GAP + count / 2) {
		return -ENOENT;
	}
	if (sector - GAP < count) {
		*backing = sector - GAP;
		return 0;
	}

	return -EINVAL;
}

static int test_init(struct disk_info *disk)
{
	return disk_access_ioctl(BACKING, DISK_IOCTL_CTRL_INIT, NULL);
}

static int test_status(struct disk_info *disk)
{
	return disk_access_status(BACKING);
}

static int test_read(struct disk_info *disk, uint8_t *buf, uint32_t sector, uint32_t count)
{
	int ms = atomic_set(&test_slow_ms, 0);

	if (ms > 0) {
		k_msleep(ms);
	}
	if (test_due(&test_read_fail)) {
		return -EIO;
	}

	for (uint32_t i = 0; i < count; i++) {
		uint32_t backing;
		int ret = test_map(sector + i, &backing);

		if (ret == -ENOENT) {
			memset(buf + i * SECTOR, 0, SECTOR);
		} else if (ret < 0 ||
			   disk_access_read(BACKING, buf + i * SECTOR, backing, 1) != 0) {
			return -EIO;
		}
	}

	if (test_due(&test_read_flip)) {
		buf[count * SECTOR - 1] ^= 0xff;
	}

	return 0;
}

static int test_write(struct disk_info *disk, const uint8_t *buf, uint32_t sector,
		      uint32_t count)
{
	int ms = atomic_set(&test_write_slow_ms, 0);

	if (ms > 0) {
		k_msleep(ms);
	}
	if (test_due(&test_write_fail)) {
		return -EIO;
	}

	for (uint32_t i = 0; i < count; i++) {
		uint32_t backing;

		if (test_map(sector + i, &backing) < 0 ||
		    disk_access_write(BACKING, buf + i * SECTOR, backing, 1) != 0) {
			return -EIO;
		}
	}

	return 0;
}

static int test_ioctl(struct disk_info *disk, uint8_t cmd, void *buf)
{
	int ret = disk_access_ioctl(BACKING, cmd, buf);

	if (ret == 0 && cmd == DISK_IOCTL_GET_SECTOR_COUNT) {
		*(uint32_t *)buf += GAP;
	}

	return ret;
}

static const struct disk_operations test_ops = {
	.init = test_init,
	.status = test_status,
	.read = test_read,
	.write = test_write,
	.ioctl = test_ioctl,
};

static struct disk_info test_disk = {
	.name = DT_INST_PROP(0, disk_name),
	.ops = &test_ops,
};

static int test_register(void)
{
	return disk_access_register(&test_disk);
}

SYS_INIT(test_register, POST_KERNEL, CONFIG_KERNEL_INIT_PRIORITY_DEFAULT);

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

static int cmd_read_flip(const struct shell *sh, size_t argc, char **argv)
{
	atomic_set(&test_read_flip, atoi(argv[1]));

	return 0;
}

static int cmd_write_fail(const struct shell *sh, size_t argc, char **argv)
{
	atomic_set(&test_write_fail, atoi(argv[1]));

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_testsd_cmds,
	SHELL_CMD_ARG(slow, NULL, "The next card read takes <ms> longer", cmd_slow, 2, 0),
	SHELL_CMD_ARG(write-slow, NULL, "The next card write takes <ms> longer",
		      cmd_write_slow, 2, 0),
	SHELL_CMD_ARG(read-fail, NULL, "The <n>th card read from now fails",
		      cmd_read_fail, 2, 0),
	SHELL_CMD_ARG(read-flip, NULL,
		      "The <n>th card read from now returns its last byte wrong",
		      cmd_read_flip, 2, 0),
	SHELL_CMD_ARG(write-fail, NULL, "The <n>th card write from now fails",
		      cmd_write_fail, 2, 0),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(testsd, &sub_testsd_cmds, "Test: faults of the SD card", NULL);
