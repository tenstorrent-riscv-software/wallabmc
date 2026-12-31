/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Write an image to the flash of a wallabmc,nor node: the host's boot
 * flash.
 *
 * The BMC owns the flash while the host is off. When the host is
 * powered on the host owns the flash. The BMC takes it for one job at
 * a time and only while the host is off: it locks out host power on,
 * holds the board's mux on its route to the MCU, does the job and
 * gives everything back.
 *
 * Jobs run on the flash's own thread, for two reasons. A write that
 * comes in several calls keeps the flash between them and must give it
 * back if the next one never comes. And a flash driver can wait for a
 * flash without a time limit, which must not happen on the HTTP
 * server's thread or the shell's.
 *
 * A write takes its image from the thread that brings it (the HTTP
 * server's) and writes it to the flash a sector at a time. The thread
 * that brings the image sleeps in nor_write_data() while the flash is
 * busy. A sector that already holds its bytes is left alone, a sector
 * is erased only if a bit has to go back to 1, and what was written is
 * read back: the flash driver reports neither a failed erase nor a
 * flash that is write-protected. Only the image's bytes change. In the
 * board validation build, nor fill writes test data that the nor thread
 * makes itself in place of an image, the same way.
 *
 * docs/nor.md describes the writer and its tests.
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_nor, LOG_LEVEL_INF);

#include <zephyr/device.h>
#include <zephyr/drivers/flash.h>
#include <zephyr/shell/shell.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/util.h>
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "muxes.h"
#include "main.h"
#include "power.h"
#include "nor.h"
#include "test_data.h"

#define NOR_SECTOR	CONFIG_APP_NOR_SECTOR_SIZE	/* what the flash erases */
#define NOR_PAGE	256				/* what it programs */
#define NOR_PAGES	(NOR_SECTOR / NOR_PAGE)
#define NOR_UPLOAD_S	60	/* a write fails after this long without data */
#define NOR_ROOM_MS	5000	/* nor_write_data() waits this long for room */
#define NOR_STALL_MS	15000	/* a job that has not moved for this long is stalled */
#define NOR_HOLD_MAX_S	600	/* the longest "nor hold" */
#define NOR_PEEK_S	30	/* nor_peek() and nor_poke() wait this long */
#define NOR_PRIO	K_LOWEST_APPLICATION_THREAD_PRIO

/* nor_sector() has one bit of a word for each page */
BUILD_ASSERT(NOR_SECTOR % NOR_PAGE == 0 && NOR_PAGES >= 1 && NOR_PAGES <= 32,
	     "APP_NOR_SECTOR_SIZE must be a multiple of 256, 8192 at most");
/* nor_flash_open() asks the driver for the size of a sector */
BUILD_ASSERT(IS_ENABLED(CONFIG_FLASH_PAGE_LAYOUT),
	     "the boot flash writer needs CONFIG_FLASH_PAGE_LAYOUT");
/* A pipe without a buffer copies to the reader that waits: not with this option */
BUILD_ASSERT(!IS_ENABLED(CONFIG_KERNEL_COHERENCE),
	     "the boot flash writer's pipe needs KERNEL_COHERENCE=n");
/* The hardware handler returns 0 for an error, which reads as a CRC here */
BUILD_ASSERT(!IS_ENABLED(CONFIG_CRC_HW_HANDLER),
	     "the boot flash writer needs the software CRC-32: CONFIG_CRC_HW_HANDLER=n");

/* What nor_peek() or nor_poke() asks of a job, and where the job answers */
struct nor_peek {
	uint64_t off;		/* bytes of the flash from here on */
	size_t len;
	uint8_t *data;		/* where they go, or */
	const uint8_t *poke;	/* the bytes to write there */
	struct k_sem done;	/* the job is over */
	int ret;		/* how it ended: 0 or -errno */
	const char *error;
};

/* One wallabmc,nor node */
struct nor_flash {
	/* From the devicetree */
	const char *name;
	const struct device *dev;
	const char *mux_label;			/* the board mux the flash is behind, NULL without one */
	const char *mux_route;			/* its route to the MCU */
	bool erases_4k;				/* the driver erases any 4 KiB, whatever its pages */
	struct mux *mux;			/* the mux, found at init; NULL without one */

	bool ready;		/* nor_flash_init() succeeded */
	/* What nor_flash_open() did, for nor_flash_close() to undo */
	bool mux_held;
	/* What nor_flash_open() found */
	uint32_t flash_size;	/* bytes */
	uint8_t id[3];		/* JEDEC ID */
	bool have_id;		/* the flash driver gave one */

	struct k_thread thread;	/* runs the jobs */
	struct k_sem wake;	/* a job is there to run */
	uint8_t *buf;		/* NOR_SECTOR bytes, the only copy of the image data */
	uint8_t *page;		/* NOR_PAGE bytes of what the flash holds */

	/*
	 * What the job is to do: a write if size is set, a hold if hold is,
	 * a peek if peek is, a probe if none is. Written by nor_start()
	 * under lock.
	 */
	struct {
		uint64_t size;	/* image bytes; 0 for any other job */
		uint64_t offset;	/* where in the flash the image goes */
		uint16_t hold;	/* seconds to hold the mux, flash left alone */
		size_t peek;	/* bytes to read at off for nor_peek() */
		uint64_t off;
		bool poke;	/* nor_poke(): the bytes are written, not read */
		struct test_data fill;	/* nor fill's test data, the image of a write */
	} job;

	/* What nor_get_status() reads. The nor thread writes each as it goes. */
	atomic_t state;		/* enum nor_state */
	atomic_t abort;		/* the job is asked to stop */
	atomic_t alive;		/* k_uptime_get_32() when the nor thread last ran */
	int result;		/* 1 no job yet or still running, 0 ok, -errno */
	const char *error;
	uint32_t done;		/* image bytes in the sectors that are done */
	uint32_t written;	/* sectors that had to be written */
	uint32_t unchanged;	/* sectors that already held the image's bytes */
	uint32_t crc;		/* of the image as it came */

	struct k_mutex lock;	/* a job starts and ends under it */

	/*
	 * Image data on its way from the caller's thread. The pipe has no
	 * buffer of its own: the nor thread reads a sector's bytes into buf
	 * and sleeps until it has them, and the caller's bytes are copied
	 * straight there. The caller sleeps while the flash is busy with
	 * the previous sector. The pipe is open while a write takes data.
	 */
	struct k_pipe pipe;
	uint64_t got;		/* image bytes that the caller has brought */

	/*
	 * The caller of nor_peek() or nor_poke() that waits for the job, or
	 * NULL: the job is no peek, or its caller has stopped waiting. What
	 * this points to is on that caller's stack, so it is only used
	 * under lock.
	 */
	struct nor_peek *peek;
};

#define NOR_MUX_LABEL(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (DT_PROP(DT_PHANDLE(node, mux), label)), (NULL))

#define NOR_FLASH_CHECK(node)							\
	BUILD_ASSERT(DT_NODE_HAS_STATUS_OKAY(DT_PHANDLE(node, flash)),		\
		     "the nor flash is not enabled");				\
	BUILD_ASSERT(DT_NODE_HAS_PROP(node, mux) ==				\
		     DT_NODE_HAS_PROP(node, mux_route),				\
		     DT_NODE_PATH(node) ": mux and mux-route go together");	\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (BUILD_ASSERT(DT_NODE_HAS_COMPAT(DT_PHANDLE(node, mux),	\
						     wallabmc_mux),		\
				  DT_NODE_PATH(node) ": mux is not a wallabmc,mux");), \
		    ())

/* result is not 0 before the first job: "nor status" reads it */
#define NOR_FLASH_DEFINE(node)							\
	{									\
		.name = DT_PROP(node, label),					\
		.dev = DEVICE_DT_GET(DT_PHANDLE(node, flash)),			\
		.mux_label = NOR_MUX_LABEL(node),				\
		.mux_route = DT_PROP_OR(node, mux_route, NULL),			\
		.erases_4k = DT_NODE_HAS_COMPAT(DT_PHANDLE(node, flash),	\
						jedec_spi_nor),			\
		.state = ATOMIC_INIT(NOR_IDLE),					\
		.result = 1,							\
	},

DT_FOREACH_STATUS_OKAY(wallabmc_nor, NOR_FLASH_CHECK)

static struct nor_flash nor_flashes[] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_nor, NOR_FLASH_DEFINE)
};

#define NNOR DT_NUM_INST_STATUS_OKAY(wallabmc_nor)

/* nor.h and the nor command name no flash, and host power has one borrower */
BUILD_ASSERT(NNOR == 1, "one wallabmc,nor only");

K_THREAD_STACK_ARRAY_DEFINE(nor_stacks, NNOR, CONFIG_APP_NOR_STACK_SIZE);

/*
 * A flash's buffer for image data, a sector, and behind it a page of
 * what the flash holds. Where the devicetree has a DTCM they go there,
 * to spare the main RAM, as the SD card writer's buffer does.
 */
#if DT_NODE_HAS_STATUS_OKAY(DT_CHOSEN(zephyr_dtcm))
#define NOR_BUF_SECTION __dtcm_bss_section
#else
#define NOR_BUF_SECTION
#endif
static uint8_t nor_bufs[NNOR][NOR_SECTOR + NOR_PAGE] NOR_BUF_SECTION;

/*
 * Hold the board mux on its route to the MCU for the job, the flash's
 * name as the owner, and let the lines settle. The mux subsystem opens
 * the mux while its select lines change, which would split the bus.
 */
static int nor_mux_hold(struct nor_flash *nor)
{
	int ret;

	if (nor->mux == NULL) {
		return 0;
	}
	ret = mux_hold(nor->mux, nor->mux_route, nor->name);
	if (ret < 0) {
		LOG_ERR("%s: mux %s could not be held: %d", nor->name, nor->mux_label, ret);
		return ret;
	}
	nor->mux_held = true;
	k_msleep(1);

	return 0;
}

/* Let the mux go back to the route chosen for it, the host's */
static void nor_mux_release(struct nor_flash *nor)
{
	if (nor->mux_held) {
		mux_release(nor->mux);
		nor->mux_held = false;
	}
}

/*
 * Stamp the time, so that nor_get_status() can tell a job that is
 * stuck. The nor thread calls this before every call that can block for
 * long. Returns true if the job has been asked to stop.
 */
static bool nor_tick(struct nor_flash *nor)
{
	atomic_set(&nor->alive, k_uptime_get_32());

	return atomic_get(&nor->abort) != 0;
}

/*
 * Read the flash's ID, where its driver can. A flash that does not
 * answer reads as all zeroes or all ones, whichever its data line is
 * pulled to, and so does every sector of it: an image of zeroes would
 * compare equal. So a write reads the ID before its first sector and
 * again after its last.
 */
static int nor_read_id(struct nor_flash *nor, const char **error)
{
#ifdef CONFIG_FLASH_JESD216_API
	int ret;

	nor_tick(nor);
	ret = flash_read_jedec_id(nor->dev, nor->id);
	if (ret == -ENOTSUP) {
		/* A driver that has no ID to give */
		return 0;
	}
	/* A driver that has started and fails here has given up on its controller */
	if (ret != 0) {
		*error = "read failed";
		return -EIO;
	}
	nor->have_id = true;

	if (nor->id[0] == 0x00 || nor->id[0] == 0xff) {
		LOG_ERR("%s: the ID reads %02x %02x %02x", nor->name, nor->id[0],
			nor->id[1], nor->id[2]);
		*error = "no flash";
		return -ENODEV;
	}
#endif

	return 0;
}

/*
 * Take the flash: hold the mux on the MCU. With flash, also start the
 * flash driver and read the flash's ID and size. The caller has locked
 * out host power on.
 *
 * The driver could not reach the flash when the BMC booted, with the
 * mux at the host, so its node has zephyr,deferred-init and the first
 * probe or write starts it. One after a job that found no flash tries
 * again.
 *
 * Returns 0, or a negative errno with *error set. Either way
 * nor_flash_close() gives the flash back. The driver stays started.
 */
static int nor_flash_open(struct nor_flash *nor, bool flash, const char **error)
{
	struct flash_pages_info info = { 0 };
	uint64_t size = 0;
	int ret;

	ret = nor_mux_hold(nor);
	if (ret < 0) {
		*error = ret == -EBUSY ? "flash mux held" : "flash mux not routed";
		return ret;
	}
	if (!flash) {
		return 0;
	}

	nor_tick(nor);
	if (!device_is_ready(nor->dev) && device_init(nor->dev) != 0) {
		*error = "no flash";
		return -ENODEV;
	}

	ret = nor_read_id(nor, error);
	if (ret < 0) {
		return ret;
	}

	/*
	 * The binding wants an ID whose last byte is the size as a power of
	 * two. A sector is erased with flash_erase(), which takes whole pages
	 * of the driver's layout, so a page must be a sector. The SPI NOR
	 * driver is the exception: its page is a size it is configured with,
	 * 64 KiB by default, but it erases any 4 KiB on a 4 KiB boundary with
	 * the flash's smallest erase, and refuses if the flash has none that
	 * small.
	 */
	if (flash_get_size(nor->dev, &size) != 0 || size > UINT32_MAX ||
	    flash_get_page_info_by_offs(nor->dev, 0, &info) != 0 ||
	    (info.size != NOR_SECTOR &&
	     !(nor->erases_4k && NOR_SECTOR % 4096 == 0 && info.size % NOR_SECTOR == 0)) ||
	    (nor->have_id && (nor->id[2] > 31 || BIT(nor->id[2]) != size))) {
		/* What was held against what: 0 where the driver gave nothing */
		LOG_ERR("%s: %llu bytes in sectors of %u, where the writer has sectors of %u",
			nor->name, size, (unsigned int)info.size, NOR_SECTOR);
		if (nor->have_id) {
			LOG_ERR("%s: the ID reads %02x %02x %02x", nor->name, nor->id[0],
				nor->id[1], nor->id[2]);
		}
		*error = "unsupported flash";
		return -ENOTSUP;
	}
	nor->flash_size = size;

	return 0;
}

/* Give the flash back: let the mux go */
static void nor_flash_close(struct nor_flash *nor)
{
	nor_mux_release(nor);
}

static int nor_flash_read(struct nor_flash *nor, uint32_t off, uint8_t *buf,
			  size_t len, const char **error)
{
	nor_tick(nor);
	if (flash_read(nor->dev, off, buf, len) != 0) {
		LOG_ERR("%s: read at 0x%x failed", nor->name, off);
		*error = "read failed";
		return -EIO;
	}

	return 0;
}

static bool nor_blank(const uint8_t *buf, size_t len)
{
	for (size_t i = 0; i < len; i++) {
		if (buf[i] != 0xff) {
			return false;
		}
	}

	return true;
}

/*
 * Make the sector at off hold what buf has: the image's n bytes from
 * skip on, and around them what the flash holds now. Returns 1 if the
 * sector was written, 0 if it held the image's bytes already, or a
 * negative errno with *error set.
 *
 * Begin no sector once the job has been asked to stop. An abort that
 * comes with the last of the image, or while the flash is busy with the
 * sector before, then keeps that sector off the flash. A sector that
 * was begun is finished: stopped between its erase and its write, it
 * would lose the bytes around the image's. So an abort that comes once
 * the last sector has begun changes nothing, and the write ends well.
 */
static int nor_sector(struct nor_flash *nor, uint32_t off, size_t skip, size_t n,
		      const char **error)
{
	uint32_t differ = 0;	/* one bit for each page that has to change */
	bool erase = false;
	int ret;

	if (nor_tick(nor)) {
		*error = "aborted";
		return -ECANCELED;
	}

	/* Around the image's bytes the sector keeps what the flash holds */
	if (skip > 0) {
		ret = nor_flash_read(nor, off, nor->buf, skip, error);
		if (ret < 0) {
			return ret;
		}
	}
	if (skip + n < NOR_SECTOR) {
		ret = nor_flash_read(nor, off + skip + n, nor->buf + skip + n,
				     NOR_SECTOR - skip - n, error);
		if (ret < 0) {
			return ret;
		}
	}

	/* Only a page that differs is written, and only a 0 that must be 1 erases */
	for (int p = 0; p < NOR_PAGES; p++) {
		const uint8_t *new = nor->buf + p * NOR_PAGE;

		ret = nor_flash_read(nor, off + p * NOR_PAGE, nor->page, NOR_PAGE, error);
		if (ret < 0) {
			return ret;
		}
		if (memcmp(nor->page, new, NOR_PAGE) == 0) {
			continue;
		}

		differ |= BIT(p);
		for (int i = 0; i < NOR_PAGE; i++) {
			size_t at = p * NOR_PAGE + i;

			/* A byte that is not the image's differs only if a read went wrong */
			if ((at < skip || at >= skip + n) && nor->page[i] != new[i]) {
				LOG_ERR("%s: two reads of 0x%x differ", nor->name,
					off + (uint32_t)at);
				*error = "unstable read";
				return -EIO;
			}
			if ((nor->page[i] & new[i]) != new[i]) {
				erase = true;
			}
		}
	}
	if (differ == 0) {
		return 0;
	}

	if (erase) {
		nor_tick(nor);
		if (flash_erase(nor->dev, off, NOR_SECTOR) != 0) {
			LOG_ERR("%s: erase at 0x%x failed", nor->name, off);
			*error = "erase failed";
			return -EIO;
		}

		/* Every page is blank now, and one that is to be blank is done */
		differ = 0;
		for (int p = 0; p < NOR_PAGES; p++) {
			if (!nor_blank(nor->buf + p * NOR_PAGE, NOR_PAGE)) {
				differ |= BIT(p);
			}
		}
	}

	for (int p = 0; p < NOR_PAGES; p++) {
		if ((differ & BIT(p)) == 0) {
			continue;
		}

		nor_tick(nor);
		if (flash_write(nor->dev, off + p * NOR_PAGE, nor->buf + p * NOR_PAGE,
				NOR_PAGE) != 0) {
			LOG_ERR("%s: write at 0x%x failed", nor->name,
				off + p * NOR_PAGE);
			*error = "write failed";
			return -EIO;
		}
	}

	/* The driver reports neither a failed erase nor a protected flash */
	for (int p = 0; p < NOR_PAGES; p++) {
		ret = nor_flash_read(nor, off + p * NOR_PAGE, nor->page, NOR_PAGE, error);
		if (ret < 0) {
			return ret;
		}
		if (memcmp(nor->page, nor->buf + p * NOR_PAGE, NOR_PAGE) != 0) {
			LOG_ERR("%s: verify mismatch at 0x%x", nor->name,
				off + p * NOR_PAGE);
			*error = "verify mismatch";
			return -EILSEQ;
		}
	}

	return 1;
}

/*
 * Read the next len bytes of the image into dst. Wakes every second to
 * look for an abort. Returns 0, or a negative errno with *error set.
 */
static int nor_fill(struct nor_flash *nor, uint8_t *dst, size_t len, const char **error)
{
	size_t have = 0;
	int quiet = 0;		/* seconds without data */

#ifdef CONFIG_APP_BOARD_TEST
	if (nor->job.fill.kind != TEST_DATA_NONE) {
		/* nor fill: the image is made here, not brought */
		if (nor_tick(nor)) {
			*error = "aborted";
			return -ECANCELED;
		}
		test_data_make(&nor->job.fill, nor->got, dst, len);
		nor->got += len;
		return 0;
	}
#endif

	while (have < len) {
		int n;

		if (nor_tick(nor)) {
			*error = "aborted";
			return -ECANCELED;
		}

		n = k_pipe_read(&nor->pipe, dst + have, len - have, K_SECONDS(1));
		if (n > 0) {
			have += n;
			quiet = 0;
		} else if (n == -EPIPE) {
			/* nor_write_cancel() has closed the pipe */
			*error = "upload ended early";
			return -ECONNRESET;
		} else if (++quiet >= NOR_UPLOAD_S) {
			*error = "upload stalled";
			return -ETIMEDOUT;
		}
	}

	return 0;
}

int nor_write_data(const uint8_t *data, size_t len)
{
	struct nor_flash *nor = &nor_flashes[0];
	int n;

	if (len == 0) {
		return 0;
	}
	if (len > nor->job.size - nor->got) {
		/* The image is not that long */
		return -EFBIG;
	}

	/*
	 * Sleeps until the nor thread reads: while the flash is busy with
	 * the previous sector, or the job has not reached the flash yet. The
	 * pipe returns -EPIPE if it is closed: the write has ended or was
	 * cancelled.
	 */
	n = k_pipe_write(&nor->pipe, data, len, K_MSEC(NOR_ROOM_MS));
	if (n > 0) {
		nor->got += n;
	}
	if (n == (int)len) {
		return 0;
	}

	return n == -EPIPE ? -EIO : -ETIMEDOUT;
}

void nor_write_cancel(void)
{
	k_pipe_close(&nor_flashes[0].pipe);
}

/*
 * Take the image and write it sector by sector. Its first and its last
 * sector may be the image's only in part. Nothing of a sector is
 * written before the image's bytes for it are whole: a write that ends
 * sooner leaves that sector as it was.
 */
static int nor_receive(struct nor_flash *nor, const char **error)
{
	uint32_t off = ROUND_DOWN((uint32_t)nor->job.offset, NOR_SECTOR);
	size_t skip = (uint32_t)nor->job.offset - off;
	uint64_t left = nor->job.size;
	uint32_t crc = 0;
	int ret;

	while (left > 0) {
		size_t len = MIN(left, NOR_SECTOR - skip);

		ret = nor_fill(nor, nor->buf + skip, len, error);
		if (ret < 0) {
			return ret;
		}
		crc = crc32_ieee_update(crc, nor->buf + skip, len);

		ret = nor_sector(nor, off, skip, len, error);
		if (ret < 0) {
			return ret;
		}
		if (ret > 0) {
			nor->written++;
		} else {
			nor->unchanged++;
		}

		off += NOR_SECTOR;
		skip = 0;
		left -= len;
		nor->done += len;
	}

	nor->crc = crc;

	return 0;
}

static int nor_write(struct nor_flash *nor, const char **error)
{
	int ret;

	if (nor->job.offset > nor->flash_size ||
	    nor->job.size > nor->flash_size - nor->job.offset) {
		*error = "image beyond the flash";
		return -EFBIG;
	}

	atomic_set(&nor->state, NOR_WRITING);
	LOG_INF("%s: writing %llu bytes at 0x%llx", nor->name, nor->job.size,
		nor->job.offset);
	ret = nor_receive(nor, error);
	if (ret < 0) {
		return ret;
	}

	/* The flash still answers: see nor_read_id() */
	return nor_read_id(nor, error);
}

/*
 * nor_flash_open() has read the flash's ID and size: say what answered.
 * A probe has no later step that would see an abort, so it looks here.
 */
static int nor_probe(struct nor_flash *nor, const char **error)
{
	if (nor_tick(nor)) {
		*error = "aborted";
		return -ECANCELED;
	}

	LOG_INF("%s: a flash of %u sectors answers", nor->name,
		nor->flash_size / NOR_SECTOR);

	return 0;
}

/*
 * Put the next n bytes of nor_poke() into the sector at off, from skip
 * on, and write the sector as an image's is written: see nor_sector().
 * got is how many bytes the sectors before had.
 */
static int nor_poke_sector(struct nor_flash *nor, uint32_t off, size_t skip,
			   size_t got, size_t n, const char **error)
{
	bool waits;
	int ret;

	k_mutex_lock(&nor->lock, K_FOREVER);
	waits = nor->peek != NULL;
	if (waits) {
		memcpy(nor->buf + skip, nor->peek->poke + got, n);
	}
	k_mutex_unlock(&nor->lock);
	if (!waits) {
		/* The caller took its bytes along: write nothing more */
		*error = "given up";
		return -ECANCELED;
	}

	ret = nor_sector(nor, off, skip, n, error);
	if (ret < 0) {
		return ret;
	}
	if (ret > 0) {
		nor->written++;
	} else {
		nor->unchanged++;
	}

	return 0;
}

/*
 * Give the caller of nor_peek() the n bytes at buf, got bytes into its
 * data. Under the lock: the caller may stop waiting at any time, and
 * its data is then no longer there.
 */
static void nor_peek_give(struct nor_flash *nor, const uint8_t *buf, size_t got, size_t n)
{
	k_mutex_lock(&nor->lock, K_FOREVER);
	if (nor->peek != NULL) {
		memcpy(nor->peek->data + got, buf, n);
	}
	k_mutex_unlock(&nor->lock);
}

/*
 * Read the job's bytes for nor_peek(), a sector's at a time: buf holds
 * no more. For nor_poke() each of these sectors is written instead.
 */
static int nor_peek_job(struct nor_flash *nor, const char **error)
{
	uint64_t off = nor->job.off;
	size_t len = nor->job.peek;
	int ret;

	/* Not off + len: that wraps for an offset close to 2^64 */
	if (off >= nor->flash_size || len > nor->flash_size - off) {
		*error = "beyond the end of the flash";
		return -ERANGE;
	}

	if (nor->job.poke) {
		LOG_INF("%s: writing %u bytes at 0x%llx", nor->name,
			(unsigned int)len, off);
	}

	for (size_t got = 0; got < len;) {
		uint32_t sector = ROUND_DOWN((uint32_t)off + got, NOR_SECTOR);
		size_t skip = (uint32_t)off + got - sector;
		size_t n = MIN(NOR_SECTOR - skip, len - got);

		if (nor->job.poke) {
			ret = nor_poke_sector(nor, sector, skip, got, n, error);
			if (ret < 0) {
				return ret;
			}
		} else {
			ret = nor_flash_read(nor, sector + skip, nor->buf, n, error);
			if (ret < 0) {
				return ret;
			}
			/* As for a probe: no later step would see an abort */
			if (nor_tick(nor)) {
				*error = "aborted";
				return -ECANCELED;
			}
			nor_peek_give(nor, nor->buf, got, n);
		}
		got += n;
	}

	/* The flash still answers: see nor_read_id() */
	return nor_read_id(nor, error);
}

#ifdef CONFIG_APP_BOARD_TEST
/*
 * Keep the mux at the MCU for a while and leave the flash alone, so
 * that the board can be measured: the board validation build's job,
 * for its bring-up procedure (docs/nor-slt.md).
 */
static int nor_hold(struct nor_flash *nor, const char **error)
{
	atomic_set(&nor->state, NOR_HOLDING);
	LOG_INF("%s: held for %u s", nor->name, nor->job.hold);

	for (unsigned int i = 0; i < nor->job.hold; i++) {
		k_msleep(1000);

		/* After the sleep, so that an abort in the last second counts too */
		if (nor_tick(nor)) {
			*error = "aborted";
			return -ECANCELED;
		}
	}

	return 0;
}
#else
/* Only that build's nor hold starts a hold: not reached */
static int nor_hold(struct nor_flash *nor, const char **error)
{
	ARG_UNUSED(nor);
	*error = "no hold in this build";

	return -ENOTSUP;
}
#endif

static void nor_thread_fn(void *a, void *b, void *c)
{
	struct nor_flash *nor = a;

	ARG_UNUSED(b);
	ARG_UNUSED(c);

	while (1) {
		const char *error = NULL;
		int ret;

		k_sem_take(&nor->wake, K_FOREVER);

		ret = nor_flash_open(nor, nor->job.hold == 0, &error);
		if (ret == 0) {
			ret = nor->job.hold > 0 ? nor_hold(nor, &error) :
			      nor->job.size > 0 ? nor_write(nor, &error) :
			      nor->job.peek > 0 ? nor_peek_job(nor, &error) :
			      nor_probe(nor, &error);
		}
		/* Give the flash back before the host may be powered on */
		nor_flash_close(nor);
		host_power_lockout(false);

		if (ret < 0) {
			LOG_ERR("%s: %s", nor->name, error);
		} else if (nor->job.size > 0) {
			LOG_INF("%s: wrote %llu bytes, crc32 %08x, at 0x%llx, "
				"%u sectors written, %u unchanged", nor->name,
				nor->job.size, nor->crc, nor->job.offset,
				nor->written, nor->unchanged);
		}

		/*
		 * Go idle last, with the result, under the lock that a job
		 * starts under. Closing the pipe wakes a caller that still
		 * waits for room: it finds the result in nor_get_status().
		 * Whoever then sees the flash idle is not turned away by this
		 * job's lockout.
		 */
		k_mutex_lock(&nor->lock, K_FOREVER);
		nor->error = error;
		nor->result = ret;
		if (nor->peek != NULL) {
			/* The caller of nor_peek() or nor_poke() still waits: wake it */
			nor->peek->error = error;
			nor->peek->ret = ret;
			k_sem_give(&nor->peek->done);
			nor->peek = NULL;
		}
		atomic_set(&nor->state, NOR_IDLE);
		k_pipe_close(&nor->pipe);
		k_mutex_unlock(&nor->lock);
	}
}

/*
 * Hand a job to the nor thread: a write of size bytes at offset, a hold
 * of hold seconds, or a probe if size and hold are 0. Returns at once:
 * 0, -EALREADY if a job is running, -EBUSY if a host power operation is
 * in progress or another borrower has locked out host power, -EPERM if
 * the host is not off, -ENODEV if nor_flash_init() failed.
 * With peek set, the job is what peek asks for, not a probe. With fill
 * set, the write's image is that test data, and no caller brings it.
 */
static int nor_start(struct nor_flash *nor, uint64_t size, uint64_t offset,
		     unsigned int hold, struct nor_peek *peek,
		     const struct test_data *fill)
{
	int ret = 0;

	if (!nor->ready) {
		return -ENODEV;
	}

	/* Under the lock, so that two callers cannot both find the flash idle */
	k_mutex_lock(&nor->lock, K_FOREVER);
	if (atomic_get(&nor->state) != NOR_IDLE) {
		ret = -EALREADY;
		goto out;
	}

	ret = host_power_lockout(true);
	if (ret < 0) {
		goto out;
	}

	atomic_set(&nor->alive, k_uptime_get_32());
	atomic_set(&nor->state, NOR_STARTING);
	/* An abort from here on is meant for this job */
	atomic_clear(&nor->abort);

	nor->job.size = size;
	nor->job.offset = offset;
	nor->job.hold = hold;
	nor->job.peek = peek != NULL ? peek->len : 0;
	nor->job.off = peek != NULL ? peek->off : 0;
	nor->job.poke = peek != NULL && peek->poke != NULL;
	nor->peek = peek;
	if (fill != NULL) {
		nor->job.fill = *fill;
	} else {
		memset(&nor->job.fill, 0, sizeof(nor->job.fill));
	}

	nor->got = 0;
	if (size > 0 && fill == NULL) {
		/*
		 * Open the pipe again: the job before left it closed. For
		 * test data it stays closed, and nor_write_data() refuses.
		 */
		k_pipe_init(&nor->pipe, NULL, 0);
	}

	nor->done = 0;
	nor->written = 0;
	nor->unchanged = 0;
	nor->crc = 0;
	nor->flash_size = 0;
	nor->have_id = false;
	nor->result = 1;
	k_sem_give(&nor->wake);

out:
	k_mutex_unlock(&nor->lock);

	return ret;
}

int nor_write_begin(uint64_t size, uint64_t first, uint64_t offset)
{
	struct nor_flash *nor = &nor_flashes[0];
	int ret = 0;

	if (size == 0 || first >= size) {
		return -EINVAL;
	}
	if (first == 0) {
		return nor_start(nor, size, offset, 0, NULL, NULL);
	}

	/* More of the write that is under way, if these are its next bytes */
	k_mutex_lock(&nor->lock, K_FOREVER);
	if (atomic_get(&nor->state) == NOR_IDLE || nor->job.size != size ||
	    nor->job.offset != offset || nor->job.fill.kind != TEST_DATA_NONE ||
	    nor->got != first) {
		ret = -EINVAL;
	}
	k_mutex_unlock(&nor->lock);

	return ret;
}

static const char *const nor_state_names[] = {
	[NOR_IDLE] = "idle",
	[NOR_STARTING] = "starting",
	[NOR_WRITING] = "writing",
	[NOR_HOLDING] = "holding",
};

void nor_get_status(struct nor_status *st)
{
	struct nor_flash *nor = &nor_flashes[0];
	uint32_t alive;

	/* A job starts and ends under the lock: its state and result agree */
	k_mutex_lock(&nor->lock, K_FOREVER);
	st->name = nor->name;
	st->state = atomic_get(&nor->state);
	st->state_name = nor_state_names[st->state];
	/* The stamp before the clock: a stamp from after it would look 49 days old */
	alive = atomic_get(&nor->alive);
	st->stalled = st->state != NOR_IDLE &&
		      k_uptime_get_32() - alive > NOR_STALL_MS;
	st->result = nor->result;
	st->error = st->result < 0 ? nor->error : NULL;
	st->size = nor->job.size;
	st->offset = nor->job.offset;
	st->done = nor->done;
	st->flash_size = nor->flash_size;
	st->crc32 = nor->crc;
	st->written = nor->written;
	st->unchanged = nor->unchanged;
	memcpy(st->id, nor->id, sizeof(st->id));
	st->have_id = nor->have_id;
	st->hold = nor->job.hold > 0;
	st->peek = nor->job.peek > 0;
	k_mutex_unlock(&nor->lock);
}

int nor_flash_init(void)
{
	int ret = 0;

	for (size_t i = 0; i < NNOR; i++) {
		struct nor_flash *nor = &nor_flashes[i];

		/* Also for a flash that is not ready: its functions take these */
		k_mutex_init(&nor->lock);
		k_pipe_init(&nor->pipe, NULL, 0);
		k_pipe_close(&nor->pipe);
		k_sem_init(&nor->wake, 0, 1);
		nor->buf = nor_bufs[i];
		nor->page = nor->buf + NOR_SECTOR;

		/*
		 * The mux is at the host until a job takes the flash: it is
		 * the mux subsystem's, which routed it to the host before
		 * this, as the board's hogs had. The flash is not touched.
		 */
		if (nor->mux_label != NULL) {
			if (!IS_ENABLED(CONFIG_APP_MUXES)) {
				LOG_ERR("%s: behind mux %s, and APP_MUXES is not built",
					nor->name, nor->mux_label);
				ret = -ENODEV;
				continue;
			}
			nor->mux = mux_find(nor->mux_label);
			if (nor->mux == NULL || !mux_has_route(nor->mux, nor->mux_route)) {
				LOG_ERR("%s: no mux %s with route %s", nor->name,
					nor->mux_label, nor->mux_route);
				ret = -ENODEV;
				continue;
			}
		}

		k_thread_create(&nor->thread, nor_stacks[i],
				K_THREAD_STACK_SIZEOF(nor_stacks[i]), nor_thread_fn,
				nor, NULL, NULL, NOR_PRIO, 0, K_NO_WAIT);
		k_thread_name_set(&nor->thread, "nor");
		nor->ready = true;
	}

	return ret;
}

static const char *nor_start_error(int err)
{
	switch (err) {
	case -EALREADY:
		return "a job is already running";
	case -EPERM:
		return "host is not off";
	case -EBUSY:
		return "host power operation in progress";
	default:
		return "boot flash writer not initialised";
	}
}

/*
 * Start the peek or the poke and sleep until its job is over. If that
 * takes too long, take the caller's block away from the job, which then
 * has nowhere to put what it reads and no more bytes to write.
 */
static int nor_peek_run(struct nor_flash *nor, struct nor_peek *peek, const char **error)
{
	int ret;

	if (peek->len == 0) {
		*error = "no bytes asked for";
		return -EINVAL;
	}

	k_sem_init(&peek->done, 0, 1);
	ret = nor_start(nor, 0, 0, 0, peek, NULL);
	if (ret < 0) {
		*error = nor_start_error(ret);
		return ret;
	}

	if (k_sem_take(&peek->done, K_SECONDS(NOR_PEEK_S)) != 0) {
		k_mutex_lock(&nor->lock, K_FOREVER);
		/* Unless the job has ended meanwhile, with its result in the block */
		if (nor->peek == peek) {
			nor->peek = NULL;
			peek->ret = -ETIMEDOUT;
			peek->error = "still running, see nor status";
		}
		k_mutex_unlock(&nor->lock);
	}

	*error = peek->error;

	return peek->ret;
}

int nor_peek(uint64_t offset, uint8_t *data, size_t len, const char **error)
{
	struct nor_peek peek = { .off = offset, .len = len, .data = data };

	return nor_peek_run(&nor_flashes[0], &peek, error);
}

int nor_poke(uint64_t offset, const uint8_t *data, size_t len, const char **error)
{
	struct nor_peek peek = { .off = offset, .len = len, .poke = data };

	return nor_peek_run(&nor_flashes[0], &peek, error);
}

/*
 * Poll until the job that the shell started is over, or until a hold
 * has started. Returns false if the status is another job's by then: one
 * can start in the moment after a job has ended.
 */
static bool nor_wait(struct nor_status *st, bool hold)
{
	for (int i = 0; i < 300; i++) {
		nor_get_status(st);
		if (st->size != 0 || st->hold != hold || st->peek) {
			return false;
		}
		if (st->state == NOR_IDLE || (hold && st->state == NOR_HOLDING)) {
			break;
		}
		k_msleep(100);
	}

	return true;
}

static void nor_print_flash(const struct shell *sh, const struct nor_status *st)
{
	char id[9] = "no ID";

	if (st->have_id) {
		snprintf(id, sizeof(id), "%02x %02x %02x", st->id[0], st->id[1],
			 st->id[2]);
	}
	shell_print(sh, "flash: %s, %llu sectors (%llu MiB)", id,
		    st->flash_size / NOR_SECTOR, st->flash_size >> 20);
}

static int cmd_nor_status(const struct shell *sh, size_t argc, char **argv)
{
	struct nor_status st;
	int host = host_power_state();

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	/* nor_get_status() takes the flash's lock, which nor_flash_init() sets up */
	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	nor_get_status(&st);

	shell_print(sh, "%s: %s%s, host %s", st.name, st.state_name,
		    st.stalled ? " (stalled)" : "",
		    host < 0 ? "unknown" : host ? "on" : "off");

	if (st.flash_size > 0) {
		nor_print_flash(sh, &st);
	}

	if (st.result < 0 && st.size == 0) {
		shell_print(sh, "last job: failed: %s (err=%d)", st.error,
			    st.result);
	} else if (st.result < 0) {
		shell_print(sh, "last job: failed: %s (err=%d), after %llu of %llu "
			    "bytes, stopped at 0x%llx", st.error, st.result, st.done,
			    st.size, st.offset + st.done);
	} else if (st.result > 0 && st.state == NOR_IDLE) {
		shell_print(sh, "last job: none");
	} else if (st.size == 0) {
		shell_print(sh, "last job: %s %s",
			    st.hold ? "hold" : st.peek ? "hexdump" : "probe",
			    st.result == 0 ? "ok" : "running");
	} else if (st.result == 0) {
		shell_print(sh, "last job: ok, %llu bytes, crc32 %08x, at 0x%llx, "
			    "%u sectors written, %u unchanged", st.size, st.crc32,
			    st.offset, st.written, st.unchanged);
	} else {
		shell_print(sh, "last job: running, %llu of %llu bytes, at 0x%llx",
			    st.done, st.size, st.offset);
	}

	return 0;
}

static int cmd_nor_probe(const struct shell *sh, size_t argc, char **argv)
{
	struct nor_status st;
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = nor_start(&nor_flashes[0], 0, 0, 0, NULL, NULL);
	if (rc < 0) {
		shell_error(sh, "nor probe failed: %s (err=%d)",
			    nor_start_error(rc), rc);
		return rc;
	}

	if (!nor_wait(&st, false)) {
		shell_error(sh, "nor probe is over and another job has the flash, "
			    "see nor status");
		return -EBUSY;
	}
	if (st.result < 0) {
		shell_error(sh, "nor probe failed: %s (err=%d)", st.error,
			    st.result);
		return st.result;
	}
	if (st.result > 0) {
		shell_error(sh, "nor probe still running, see nor status");
		return -ETIMEDOUT;
	}

	nor_print_flash(sh, &st);

	return 0;
}

#ifdef CONFIG_APP_BOARD_TEST
static int cmd_nor_hold(const struct shell *sh, size_t argc, char **argv)
{
	unsigned long seconds = 60;
	struct nor_status st;
	char *end;
	int rc;

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (argc > 1) {
		seconds = strtoul(argv[1], &end, 10);
		if (!isdigit((unsigned char)argv[1][0]) || *end != '\0') {
			seconds = 0;
		}
	}
	if (seconds == 0 || seconds > NOR_HOLD_MAX_S) {
		shell_error(sh, "nor hold failed: 1 to %d seconds (err=%d)",
			    NOR_HOLD_MAX_S, -EINVAL);
		return -EINVAL;
	}

	rc = nor_start(&nor_flashes[0], 0, 0, seconds, NULL, NULL);
	if (rc < 0) {
		shell_error(sh, "nor hold failed: %s (err=%d)",
			    nor_start_error(rc), rc);
		return rc;
	}

	/* Wait until the flash is held or the job has failed */
	if (!nor_wait(&st, true)) {
		shell_error(sh, "nor hold is over and another job has the flash, "
			    "see nor status");
		return -EBUSY;
	}
	if (st.result < 0) {
		shell_error(sh, "nor hold failed: %s (err=%d)", st.error,
			    st.result);
		return st.result;
	}
	if (st.state == NOR_STARTING) {
		shell_error(sh, "nor hold still starting, see nor status");
		return -ETIMEDOUT;
	}

	shell_print(sh, "%s: held for %lu s, nor abort ends it", st.name, seconds);

	return 0;
}

static int cmd_nor_fill(const struct shell *sh, size_t argc, char **argv)
{
	struct test_data fill;
	struct nor_status st;
	const char *error;
	uint64_t size;
	char *end;
	int rc;

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	size = strtoull(argv[1], &end, 10);
	if (!isdigit((unsigned char)argv[1][0]) || *end != '\0' || size == 0) {
		shell_error(sh, "nor fill failed: the size is a number of bytes above 0 (err=%d)",
			    -EINVAL);
		return -EINVAL;
	}
	rc = test_data_parse(&fill, size, argv[2], argc > 3 ? argv[3] : NULL, &error);
	if (rc < 0) {
		shell_error(sh, "nor fill failed: %s (err=%d)", error, rc);
		return rc;
	}

	/* From the start of the flash, as the passes of test-nor.py write */
	rc = nor_start(&nor_flashes[0], size, 0, 0, NULL, &fill);
	if (rc < 0) {
		shell_error(sh, "nor fill failed: %s (err=%d)",
			    nor_start_error(rc), rc);
		return rc;
	}

	/*
	 * Wait until the flash is taken and the job writes, or the job has
	 * ended. The rest takes minutes: nor status follows it.
	 */
	for (int i = 0; i < 300; i++) {
		nor_get_status(&st);
		if (st.state != NOR_STARTING) {
			break;
		}
		k_msleep(100);
	}
	if (st.size != size || st.hold || st.peek) {
		shell_error(sh, "nor fill is over and another job has the flash, "
			    "see nor status");
		return -EBUSY;
	}
	if (st.result < 0) {
		/* With how far it got, as nor status says it */
		shell_error(sh, "nor fill failed: %s (err=%d), after %llu of %llu "
			    "bytes", st.error, st.result, st.done, st.size);
		return st.result;
	}
	if (st.state == NOR_STARTING) {
		shell_error(sh, "nor fill still starting, see nor status");
		return -ETIMEDOUT;
	}

	shell_print(sh, "%s: writing %llu bytes of test data, nor status follows it, "
		    "nor abort ends it", st.name, size);

	return 0;
}
#endif /* CONFIG_APP_BOARD_TEST */

static int cmd_nor_abort(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	atomic_set(&nor_flashes[0].abort, 1);

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_nor_cmds,
	SHELL_CMD(status, NULL, "Show the flash and the last job.", cmd_nor_status),
	SHELL_CMD(probe,  NULL, "Take the flash and read its ID.", cmd_nor_probe),
#ifdef CONFIG_APP_BOARD_TEST
	SHELL_CMD_ARG(hold, NULL,
		      "Take the flash's mux, the flash left alone,\n"
		      "to measure the board.\n"
		      "Usage: nor hold [<seconds>]",
		      cmd_nor_hold, 1, 1),
	SHELL_CMD_ARG(fill, NULL,
		      "Write test data that the BMC makes itself from the start\n"
		      "of the flash: two hex digits, walking, or random or named\n"
		      "with a seed.\n"
		      "Usage: nor fill <bytes> <pattern> [<seed>]",
		      cmd_nor_fill, 3, 1),
#endif
	SHELL_CMD(abort,  NULL, "Stop the running job.", cmd_nor_abort),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(nor, &sub_nor_cmds, "Boot flash commands", NULL);
