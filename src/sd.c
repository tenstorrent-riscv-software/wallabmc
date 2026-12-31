/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Write a raw image to the SD card of a wallabmc,sd-slot node.
 *
 * The host owns the slot. The BMC borrows it for one job at a time and
 * only while the host is off: it locks out host power on, powers the
 * slot if it runs from host rails, holds the board's mux on its route
 * to the MCU, does the job and gives everything back.
 *
 * Jobs run on the slot's own thread, for three reasons. A write reads
 * the card back after its caller has returned, which takes minutes
 * for a large image. A write that comes in several calls keeps the
 * slot between them and must give it back if the next one never comes.
 * And the STM32 SD driver can wait for a card without a time limit,
 * which must not happen on the HTTP server's thread or the shell's.
 *
 * A write takes its image from the thread that brings it (the HTTP
 * server's), writes it to the card and reads it back. The thread that
 * brings the image sleeps in sd_write_data() while the card is busy.
 * Sector 0 is written last, after the read-back of everything else, so
 * a card that holds part of an image has zeros in sector 0. In the board
 * validation build, sd fill writes test data that the sd thread makes
 * itself in place of an image, and checks it the same way.
 *
 * docs/sd-card.md describes the writer and its tests.
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_sd, LOG_LEVEL_INF);

#include <zephyr/drivers/gpio.h>
#include <zephyr/shell/shell.h>
#include <zephyr/storage/disk_access.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/util.h>
#include <ctype.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>

#include "muxes.h"
#include "main.h"
#include "power.h"
#include "sd.h"
#include "test_data.h"

#ifdef CONFIG_SDMMC_STM32
#include <soc.h>

/*
 * The STM32 SD driver leaves the wide bus setting in its HAL handle
 * after a card is up. The HAL then applies it to the controller while
 * the next card is still on one data line, the switch to the wide bus
 * fails, and only the first card init after a BMC reset works.
 *
 * The HAL calls this hook before it initialises a handle that was
 * de-initialised, which is how every job leaves it. Start from one data
 * line again and let the driver widen the bus as it does the first time.
 */
void HAL_SD_MspInit(SD_HandleTypeDef *hsd)
{
	hsd->Init.BusWide = SDMMC_BUS_WIDE_1B;
}
#endif

#define SD_SECTOR	512
#define SD_POWER_UP_MS	50	/* rail good to card detect; not yet measured */
#define SD_CHUNK	((size_t)CONFIG_APP_SD_CHUNK_SIZE)
#define SD_UPLOAD_S	60	/* a write fails after this long without data */
#define SD_ROOM_MS	5000	/* sd_write_data() waits this long for room */
#define SD_STALL_MS	15000	/* a job that has not moved for this long is stalled */
#define SD_HOLD_MAX_S	600	/* the longest "sd hold" */
#define SD_PEEK_S	30	/* sd_peek() and sd_poke() wait this long */
#define SD_PRIO		K_LOWEST_APPLICATION_THREAD_PRIO
/* The lowest cooperative priority, to start a read: see sd_card_read() */
#define SD_READ_PRIO	K_PRIO_COOP(CONFIG_NUM_COOP_PRIORITIES - 1)
#define SD_READ_MS	10

BUILD_ASSERT(CONFIG_APP_SD_CHUNK_SIZE > 0 &&
	     CONFIG_APP_SD_CHUNK_SIZE % SD_SECTOR == 0,
	     "APP_SD_CHUNK_SIZE must be a multiple of 512");
BUILD_ASSERT(!IS_ENABLED(CONFIG_SDMMC_STM32) || CONFIG_NUM_COOP_PRIORITIES > 0,
	     "a read from the STM32 SD driver needs a cooperative priority");
/* A pipe without a buffer copies to the reader that waits: not with this option */
BUILD_ASSERT(!IS_ENABLED(CONFIG_KERNEL_COHERENCE), "the SD writer's pipe needs KERNEL_COHERENCE=n");
/* The hardware handler returns 0 for an error, which reads as a CRC here */
BUILD_ASSERT(!IS_ENABLED(CONFIG_CRC_HW_HANDLER),
	     "the SD writer needs the software CRC-32: CONFIG_CRC_HW_HANDLER=n");

/* What sd_peek() or sd_poke() asks of a job, and where the job answers */
struct sd_peek {
	uint64_t off;		/* bytes of the card from here on */
	size_t len;
	uint8_t *data;		/* where they go, or */
	const uint8_t *poke;	/* the bytes to write there */
	struct k_sem done;	/* the job is over */
	int ret;		/* how it ended: 0 or -errno */
	const char *error;
};

/* One wallabmc,sd-slot node */
struct sd_slot {
	/* From the devicetree */
	const char *name;
	const char *disk;
	struct gpio_dt_spec card_detect;	/* port NULL without the line */
	const char *mux_label;			/* the board mux the slot is behind, NULL without one */
	const char *mux_route;			/* its route to the MCU */
	struct mux *mux;			/* the mux, found at init; NULL without one */
	uint8_t nrails;
	/* Host rails the slot is powered from, in power-on order */
	const struct power_rail *const *rails;

	bool ready;		/* sd_slot_init() succeeded */
	/* What sd_slot_open() did, for sd_slot_close() to undo */
	bool powered;
	bool mux_held;
	bool card_up;
	/* What sd_slot_open() found */
	uint32_t card_sectors;
	int detected;		/* card detect as last read: 1, 0, or -ENODATA */

	struct k_thread thread;	/* runs the jobs */
	struct k_sem wake;	/* a job is there to run */
	struct k_timer read_timer;	/* see sd_card_read() */
	uint8_t *buf;		/* SD_CHUNK bytes, the only copy of the image data */
	uint8_t *sector0;	/* the image's sector 0, which is written last */

	/*
	 * What the job is to do: a write if size is set, a hold if hold is,
	 * a peek if peek is, a probe if none is. Written by sd_start() under
	 * lock.
	 */
	struct {
		uint64_t size;	/* image bytes; 0 for any other job */
		uint16_t hold;	/* seconds to hold the slot, card left alone */
		size_t peek;	/* bytes to read at off for sd_peek() */
		uint64_t off;
		bool poke;	/* sd_poke(): the bytes are written, not read */
		struct test_data fill;	/* sd fill's test data, the image of a write */
	} job;

	/* What sd_get_status() reads. The sd thread writes each as it goes. */
	atomic_t state;		/* enum sd_state */
	atomic_t abort;		/* the job is asked to stop */
	atomic_t alive;		/* k_uptime_get_32() when the sd thread last ran */
	int result;		/* 1 no job yet or still running, 0 ok, -errno */
	const char *error;
	uint32_t done;		/* sectors written, or read back */
	uint32_t crc;		/* of the image as it came */
	bool boot_sig;		/* a probe found 55 AA at the end of sector 0 */

	struct k_mutex lock;	/* a job starts and ends under it */

	/*
	 * Image data on its way from the caller's thread. The pipe has no
	 * buffer of its own: the sd thread reads a chunk into buf and sleeps
	 * until it has it, and the caller's bytes are copied straight there.
	 * The caller sleeps while the card is busy with the previous chunk.
	 * The pipe is open while a write takes data.
	 */
	struct k_pipe pipe;
	uint64_t got;		/* image bytes that the caller has brought */

	/*
	 * The caller of sd_peek() or sd_poke() that waits for the job, or
	 * NULL: the job is no peek, or its caller has stopped waiting. What
	 * this points to is on that caller's stack, so it is only used
	 * under lock.
	 */
	struct sd_peek *peek;
};

#define SD_GPIO_OR(node, prop)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, prop),				\
		    (GPIO_DT_SPEC_GET(DT_PHANDLE(node, prop), gpios)), ({ 0 }))
#define SD_MUX_LABEL(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (DT_PROP(DT_PHANDLE(node, mux), label)), (NULL))
#define SD_RAILS(node) UTIL_CAT(sd_rails_, DT_DEP_ORD(node))
#define SD_RAIL(node, prop, idx) &POWER_RAIL(DT_PHANDLE_BY_IDX(node, prop, idx)),
#define SD_RAILS_DEFINE(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, power_on_sequence),			\
		(static const struct power_rail *const SD_RAILS(node)[] = {	\
			DT_FOREACH_PROP_ELEM(node, power_on_sequence, SD_RAIL)	\
		};), ())

#define SD_SLOT_CHECK(node)							\
	BUILD_ASSERT(DT_NODE_HAS_STATUS_OKAY(DT_PHANDLE(node, disk)),		\
		     "the sd-slot disk is not enabled");			\
	BUILD_ASSERT(DT_NODE_HAS_PROP(node, mux) ==				\
		     DT_NODE_HAS_PROP(node, mux_route),				\
		     DT_NODE_PATH(node) ": mux and mux-route go together");	\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (BUILD_ASSERT(DT_NODE_HAS_COMPAT(DT_PHANDLE(node, mux),	\
						     wallabmc_mux),		\
				  DT_NODE_PATH(node) ": mux is not a wallabmc,mux");), \
		    ())

/* result and detected are not 0 before the first job: "sd status" reads them */
#define SD_SLOT_DEFINE(node)							\
	{									\
		.name = DT_PROP(node, label),					\
		.disk = DT_PROP_OR(DT_PHANDLE(node, disk), disk_name, "SD"),	\
		.card_detect = SD_GPIO_OR(node, card_detect),			\
		.mux_label = SD_MUX_LABEL(node),				\
		.mux_route = DT_PROP_OR(node, mux_route, NULL),			\
		.nrails = DT_PROP_LEN_OR(node, power_on_sequence, 0),		\
		.rails = COND_CODE_1(DT_NODE_HAS_PROP(node, power_on_sequence),	\
				     (SD_RAILS(node)), (NULL)),			\
		.detected = -ENODATA,						\
		.state = ATOMIC_INIT(SD_IDLE),					\
		.result = 1,							\
	},

DT_FOREACH_STATUS_OKAY(wallabmc_sd_slot, SD_SLOT_CHECK)
DT_FOREACH_STATUS_OKAY(wallabmc_sd_slot, SD_RAILS_DEFINE)

static struct sd_slot sd_slots[] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_sd_slot, SD_SLOT_DEFINE)
};

#define NSD DT_NUM_INST_STATUS_OKAY(wallabmc_sd_slot)

/* sd.h and the sd command name no slot, and host power has one borrower */
BUILD_ASSERT(NSD == 1, "one wallabmc,sd-slot only");

K_THREAD_STACK_ARRAY_DEFINE(sd_stacks, NSD, CONFIG_APP_SD_STACK_SIZE);

/*
 * A slot's buffer for image data, and the image's sector 0 behind it,
 * aligned so the driver can DMA. Where the devicetree has a DTCM they
 * go there, to spare the main RAM: on the STM32F7 boards that memory
 * holds little else, the buffers of the Ethernet driver and of the boot
 * flash writer.
 */
#if DT_NODE_HAS_STATUS_OKAY(DT_CHOSEN(zephyr_dtcm))
#define SD_BUF_SECTION __dtcm_bss_section
#else
#define SD_BUF_SECTION
#endif
static uint8_t sd_bufs[NSD][SD_CHUNK + SD_SECTOR] __aligned(32) SD_BUF_SECTION;

/*
 * Hold the board mux on its route to the MCU for the job, the slot's
 * name as the owner, and let the lines settle. The mux subsystem opens
 * the mux while its select lines change, which would split the bus.
 */
static int sd_mux_hold(struct sd_slot *slot)
{
	int ret;

	if (slot->mux == NULL) {
		return 0;
	}
	ret = mux_hold(slot->mux, slot->mux_route, slot->name);
	if (ret < 0) {
		LOG_ERR("%s: mux %s could not be held: %d", slot->name, slot->mux_label, ret);
		return ret;
	}
	slot->mux_held = true;
	k_msleep(1);

	return 0;
}

/* Let the mux go back to the route chosen for it, the host's */
static void sd_mux_release(struct sd_slot *slot)
{
	if (slot->mux_held) {
		mux_release(slot->mux);
		slot->mux_held = false;
	}
}

/*
 * Stamp the time, so that sd_get_status() can tell a job that is
 * stuck. The sd thread calls this before every call that can block for
 * long. Returns true if the job has been asked to stop.
 */
static bool sd_tick(struct sd_slot *slot)
{
	atomic_set(&slot->alive, k_uptime_get_32());

	return atomic_get(&slot->abort) != 0;
}

/*
 * Take the slot from the host: power it and hold the mux on the MCU.
 * With card, also initialise the card and read its size. The caller has
 * locked out host power on.
 *
 * Returns 0, or a negative errno with *error set. Either way
 * sd_slot_close() undoes what was done.
 */
static int sd_slot_open(struct sd_slot *slot, bool card, const char **error)
{
	uint32_t val;
	int ret;

	if (slot->nrails > 0) {
		sd_tick(slot);
		ret = power_hold_rails(slot->rails, slot->nrails);
		if (ret < 0) {
			*error = "slot power failed";
			return ret;
		}
		slot->powered = true;
		/* Let the card's supply and the pull-up of card detect settle */
		k_msleep(SD_POWER_UP_MS);
	}

	if (slot->card_detect.port != NULL) {
		slot->detected = gpio_pin_get_dt(&slot->card_detect);
		if (slot->detected == 0 && card) {
			*error = "no card";
			return -ENODEV;
		}
	}

	ret = sd_mux_hold(slot);
	if (ret < 0) {
		*error = ret == -EBUSY ? "slot mux held" : "slot mux not routed";
		return ret;
	}
	if (!card) {
		return 0;
	}

	slot->card_up = true;
	sd_tick(slot);
	if (disk_access_ioctl(slot->disk, DISK_IOCTL_CTRL_INIT, NULL) != 0) {
		*error = "card init failed";
		return -EIO;
	}

	if (disk_access_ioctl(slot->disk, DISK_IOCTL_GET_SECTOR_SIZE, &val) != 0 ||
	    val != SD_SECTOR ||
	    disk_access_ioctl(slot->disk, DISK_IOCTL_GET_SECTOR_COUNT, &val) != 0) {
		*error = "unsupported sector size";
		return -ENOTSUP;
	}
	slot->card_sectors = val;

	return 0;
}

/*
 * Give the slot back to the host. Returns 0, or a negative errno if a
 * host rail could not be taken down.
 */
static int sd_slot_close(struct sd_slot *slot)
{
	int ret = 0;

	if (slot->card_up) {
		/*
		 * Force it: an I/O error can leave the driver busy, and the
		 * next job must find a card that is initialised again.
		 */
		bool force = true;

		sd_tick(slot);
		disk_access_ioctl(slot->disk, DISK_IOCTL_CTRL_DEINIT, &force);
		slot->card_up = false;
	}

	sd_mux_release(slot);

	if (slot->powered) {
		sd_tick(slot);
		ret = power_hold_rails(NULL, 0);
		slot->powered = false;
	}

	return ret;
}

/*
 * The STM32 SD driver fails a read of several sectors, and every job
 * after it until a reboot, if the calling thread is kept off the CPU
 * from the read command until the transfer has ended. So sd_card_read()
 * starts a read at a cooperative priority. Writes are not affected.
 *
 * The driver's wait after the transfer has no timeout, so this timer
 * puts SD_PRIO back SD_READ_MS into a read, whatever the sd thread is
 * doing. If the sd thread is ready but not running,
 * k_thread_priority_set() picks the next thread as k_yield() does,
 * which from a timer would preempt a cooperative thread. k_reschedule()
 * picks again and leaves a cooperative thread running.
 */
static void sd_read_running(struct k_timer *timer)
{
	struct sd_slot *slot = CONTAINER_OF(timer, struct sd_slot, read_timer);

	k_thread_priority_set(&slot->thread, SD_PRIO);
	k_reschedule();
}

static int sd_card_read(struct sd_slot *slot, uint8_t *buf, uint32_t sector,
			uint32_t count)
{
	int ret;

	if (IS_ENABLED(CONFIG_SDMMC_STM32)) {
		k_thread_priority_set(&slot->thread, SD_READ_PRIO);
		k_timer_start(&slot->read_timer, K_MSEC(SD_READ_MS), K_NO_WAIT);
	}
	ret = disk_access_read(slot->disk, buf, sector, count);
	if (IS_ENABLED(CONFIG_SDMMC_STM32)) {
		k_timer_stop(&slot->read_timer);
		if (k_thread_priority_get(&slot->thread) != SD_PRIO) {
			k_thread_priority_set(&slot->thread, SD_PRIO);
		}
	}
	if (ret != 0) {
		LOG_ERR("%s: read of %u sectors at %u failed", slot->name,
			count, sector);
		return -EIO;
	}

	return 0;
}

static int sd_card_write(struct sd_slot *slot, const uint8_t *buf,
			 uint32_t sector, uint32_t count)
{
	if (disk_access_write(slot->disk, buf, sector, count) != 0) {
		LOG_ERR("%s: write of %u sectors at %u failed", slot->name,
			count, sector);
		return -EIO;
	}

	return 0;
}

/*
 * Write nothing once the job has been asked to stop. An abort that
 * comes with the last of the image, or while the card is busy with it,
 * then keeps sector 0 off the card.
 */
static int sd_job_write(struct sd_slot *slot, const uint8_t *buf,
			uint32_t sector, uint32_t count, const char **error)
{
	if (sd_tick(slot)) {
		*error = "aborted";
		return -ECANCELED;
	}
	if (sd_card_write(slot, buf, sector, count) < 0) {
		*error = "write failed";
		return -EIO;
	}

	return 0;
}

/*
 * Read nothing once the job has been asked to stop. Also fail a read if
 * the abort came while it ran: a probe has no later step that would see
 * the abort.
 */
static int sd_job_read(struct sd_slot *slot, uint8_t *buf, uint32_t sector,
		       uint32_t count, const char **error)
{
	if (sd_tick(slot)) {
		*error = "aborted";
		return -ECANCELED;
	}
	if (sd_card_read(slot, buf, sector, count) < 0) {
		*error = "read failed";
		return -EIO;
	}
	if (sd_tick(slot)) {
		*error = "aborted";
		return -ECANCELED;
	}

	return 0;
}

/*
 * Read the next len bytes of the image into buf. Wakes every second to
 * look for an abort. Returns 0, or a negative errno with *error set.
 */
static int sd_fill(struct sd_slot *slot, size_t len, const char **error)
{
	size_t have = 0;
	int quiet = 0;		/* seconds without data */

#ifdef CONFIG_APP_BOARD_TEST
	if (slot->job.fill.kind != TEST_DATA_NONE) {
		/* sd fill: the image is made here, not brought */
		if (sd_tick(slot)) {
			*error = "aborted";
			return -ECANCELED;
		}
		test_data_make(&slot->job.fill, slot->got, slot->buf, len);
		slot->got += len;
		return 0;
	}
#endif

	while (have < len) {
		int n;

		if (sd_tick(slot)) {
			*error = "aborted";
			return -ECANCELED;
		}

		n = k_pipe_read(&slot->pipe, slot->buf + have, len - have, K_SECONDS(1));
		if (n > 0) {
			have += n;
			quiet = 0;
		} else if (n == -EPIPE) {
			/* sd_write_cancel() has closed the pipe */
			*error = "upload ended early";
			return -ECONNRESET;
		} else if (++quiet >= SD_UPLOAD_S) {
			*error = "upload stalled";
			return -ETIMEDOUT;
		}
	}

	return 0;
}

int sd_write_data(const uint8_t *data, size_t len)
{
	struct sd_slot *slot = &sd_slots[0];
	int n;

	if (len == 0) {
		return 0;
	}
	if (len > slot->job.size - slot->got) {
		/* The image is not that long */
		return -EFBIG;
	}

	/*
	 * Sleeps until the sd thread reads: while the card is busy with the
	 * previous chunk, or the job has not reached the card yet. The pipe
	 * returns -EPIPE if it is closed: the write has ended or was
	 * cancelled.
	 */
	n = k_pipe_write(&slot->pipe, data, len, K_MSEC(SD_ROOM_MS));
	if (n > 0) {
		slot->got += n;
	}
	if (n == (int)len) {
		return 0;
	}

	return n == -EPIPE ? -EIO : -ETIMEDOUT;
}

void sd_write_cancel(void)
{
	k_pipe_close(&sd_slots[0].pipe);
}

/*
 * Take the image and write it chunk by chunk, with sector 0 zeroed. The
 * image's sector 0 is kept in sector0 for sd_write() to write last. It
 * is the MBR, or the protective MBR of a GPT image, so a card that
 * holds part of an image has none. Nothing is written before the first
 * chunk is whole: a write that ends sooner leaves the card as it was.
 */
static int sd_receive(struct sd_slot *slot, const char **error)
{
	uint64_t left = slot->job.size;
	uint32_t sector = 0;
	uint32_t crc = 0;
	int ret;

	while (left > 0) {
		size_t len = MIN(left, SD_CHUNK);
		uint32_t count = DIV_ROUND_UP(len, SD_SECTOR);

		ret = sd_fill(slot, len, error);
		if (ret < 0) {
			return ret;
		}

		crc = crc32_ieee_update(crc, slot->buf, len);
		memset(slot->buf + len, 0, count * SD_SECTOR - len);
		if (sector == 0) {
			memcpy(slot->sector0, slot->buf, SD_SECTOR);
			memset(slot->buf, 0, SD_SECTOR);
		}

		ret = sd_job_write(slot, slot->buf, sector, count, error);
		if (ret < 0) {
			return ret;
		}

		sector += count;
		left -= len;
		slot->done = sector;
	}

	slot->crc = crc;

	return 0;
}

/*
 * Read the image back and compare its CRC-32 with the one received.
 * Sector 0 is still zero on the card, so sector0 is summed in its place.
 */
static int sd_verify(struct sd_slot *slot, const char **error)
{
	uint64_t left = slot->job.size;
	uint32_t sector = 0;
	uint32_t crc = 0;
	int ret;

	while (left > 0) {
		size_t len = MIN(left, SD_CHUNK);
		uint32_t count = DIV_ROUND_UP(len, SD_SECTOR);

		ret = sd_job_read(slot, slot->buf, sector, count, error);
		if (ret < 0) {
			return ret;
		}

		if (sector == 0) {
			memcpy(slot->buf, slot->sector0, SD_SECTOR);
		}
		crc = crc32_ieee_update(crc, slot->buf, len);
		sector += count;
		left -= len;
		slot->done = sector;
	}

	if (crc != slot->crc) {
		*error = "verify mismatch";
		return -EILSEQ;
	}

	return 0;
}

static int sd_write(struct sd_slot *slot, const char **error)
{
	int ret;

	/* Compare in bytes: DIV_ROUND_UP() wraps for a size close to 2^64 */
	if (slot->job.size > (uint64_t)slot->card_sectors * SD_SECTOR) {
		*error = "image larger than card";
		return -EFBIG;
	}

	atomic_set(&slot->state, SD_WRITING);
	LOG_INF("%s: writing %llu bytes", slot->name, slot->job.size);
	ret = sd_receive(slot, error);
	if (ret < 0) {
		return ret;
	}

	slot->done = 0;
	atomic_set(&slot->state, SD_VERIFYING);
	ret = sd_verify(slot, error);
	if (ret < 0) {
		return ret;
	}

	/*
	 * The card has read back right. Write sector 0, last, and read it
	 * back as well.
	 */
	ret = sd_job_write(slot, slot->sector0, 0, 1, error);
	if (ret == 0) {
		ret = sd_job_read(slot, slot->buf, 0, 1, error);
	}
	if (ret == 0 && memcmp(slot->buf, slot->sector0, SD_SECTOR) != 0) {
		*error = "verify mismatch";
		ret = -EILSEQ;
	}
	if (ret < 0) {
		/*
		 * Zero sector 0 again: a write that fails here must not
		 * leave the image's sector 0 on the card. Call
		 * sd_card_write() directly, because sd_job_write() writes
		 * nothing after an abort. A failure is only logged.
		 */
		memset(slot->buf, 0, SD_SECTOR);
		sd_tick(slot);
		if (sd_card_write(slot, slot->buf, 0, 1) < 0) {
			LOG_WRN("%s: sector 0 not wiped", slot->name);
		}
	}

	return ret;
}

/* Read sector 0 and note whether it ends in a boot signature */
static int sd_probe(struct sd_slot *slot, const char **error)
{
	int ret;

	ret = sd_job_read(slot, slot->buf, 0, 1, error);
	if (ret == 0) {
		slot->boot_sig = slot->buf[510] == 0x55 && slot->buf[511] == 0xaa;
		LOG_INF("%s: %u MiB card, sector 0 %s in 55 AA", slot->name,
			slot->card_sectors / 2048,
			slot->boot_sig ? "ends" : "does not end");
	}

	return ret;
}

/*
 * Put the next n bytes of sd_poke() into the sector that buf holds,
 * from skip on, write the sector and read it back. The rest of the
 * sector goes back as it was read: the sector is read a second time
 * first, and is not written unless the two reads agree. Once written,
 * all of it is compared: what the caller did not bring went through
 * the BMC too. got is how many bytes the sectors before had. sector0
 * is free: only an image uses it.
 *
 * An abort is acted on before the sector is written, not between its
 * write and its check.
 */
static int sd_poke_sector(struct sd_slot *slot, uint32_t sector, size_t skip,
			  size_t got, size_t n, const char **error)
{
	bool waits;
	int ret;

	ret = sd_job_read(slot, slot->sector0, sector, 1, error);
	if (ret < 0) {
		return ret;
	}
	if (memcmp(slot->sector0, slot->buf, SD_SECTOR) != 0) {
		LOG_ERR("%s: two reads of sector %u differ", slot->name, sector);
		*error = "unstable read";
		return -EIO;
	}

	k_mutex_lock(&slot->lock, K_FOREVER);
	waits = slot->peek != NULL;
	if (waits) {
		memcpy(slot->buf + skip, slot->peek->poke + got, n);
	}
	k_mutex_unlock(&slot->lock);
	if (!waits) {
		/* The caller took its bytes along: write nothing more */
		*error = "given up";
		return -ECANCELED;
	}

	ret = sd_job_write(slot, slot->buf, sector, 1, error);
	if (ret < 0) {
		return ret;
	}

	/*
	 * Not sd_job_read(): a sector that is written is read back also
	 * after an abort, which the read of the next sector then sees
	 */
	sd_tick(slot);
	if (sd_card_read(slot, slot->sector0, sector, 1) < 0) {
		/* Unlike a read that fails before the sector is changed */
		*error = "sector written, read back failed";
		return -EIO;
	}

	if (memcmp(slot->sector0, slot->buf, SD_SECTOR) != 0) {
		LOG_ERR("%s: sector %u read back differently", slot->name, sector);
		*error = "verify mismatch";
		return -EILSEQ;
	}

	return 0;
}

/*
 * Give the caller of sd_peek() the n bytes at buf, got bytes into its
 * data. Under the lock: the caller may stop waiting at any time, and
 * its data is then no longer there.
 */
static void sd_peek_give(struct sd_slot *slot, const uint8_t *buf, size_t got, size_t n)
{
	k_mutex_lock(&slot->lock, K_FOREVER);
	if (slot->peek != NULL) {
		memcpy(slot->peek->data + got, buf, n);
	}
	k_mutex_unlock(&slot->lock);
}

/*
 * Read the job's bytes for sd_peek(), a sector at a time: they may
 * start anywhere in a sector and end in the next. For sd_poke() each
 * of these sectors is changed and written instead.
 */
static int sd_peek_job(struct sd_slot *slot, const char **error)
{
	uint64_t end = (uint64_t)slot->card_sectors * SD_SECTOR;
	uint64_t off = slot->job.off;
	size_t len = slot->job.peek;
	int ret;

	/*
	 * Not off + len: that wraps for an offset close to 2^64. What passes
	 * is below end, so the number of its sector fits 32 bits.
	 */
	if (off >= end || len > end - off) {
		*error = "beyond the end of the card";
		return -ERANGE;
	}

	if (slot->job.poke) {
		LOG_INF("%s: writing %u bytes at 0x%llx", slot->name,
			(unsigned int)len, off);
	}

	for (size_t got = 0; got < len;) {
		uint32_t sector = (off + got) / SD_SECTOR;
		size_t skip = (off + got) % SD_SECTOR;
		size_t n = MIN(SD_SECTOR - skip, len - got);

		ret = sd_job_read(slot, slot->buf, sector, 1, error);
		if (ret < 0) {
			return ret;
		}
		if (slot->job.poke) {
			ret = sd_poke_sector(slot, sector, skip, got, n, error);
			if (ret < 0) {
				return ret;
			}
		} else {
			sd_peek_give(slot, slot->buf + skip, got, n);
		}
		got += n;
	}

	return 0;
}

#ifdef CONFIG_APP_BOARD_TEST
/*
 * Keep the slot powered and its mux at the MCU for a while and leave
 * the card alone, so that the board can be measured: the board
 * validation build's job, for its bring-up procedure (docs/sd-slt.md).
 * Card detect is read every second.
 */
static int sd_hold(struct sd_slot *slot, const char **error)
{
	atomic_set(&slot->state, SD_HOLDING);
	LOG_INF("%s: held for %u s", slot->name, slot->job.hold);

	for (unsigned int i = 0; i < slot->job.hold; i++) {
		k_msleep(1000);
		if (slot->card_detect.port != NULL) {
			slot->detected = gpio_pin_get_dt(&slot->card_detect);
		}

		/* After the sleep, so that an abort in the last second counts too */
		if (sd_tick(slot)) {
			*error = "aborted";
			return -ECANCELED;
		}
	}

	return 0;
}
#else
/* Only that build's sd hold starts a hold: not reached */
static int sd_hold(struct sd_slot *slot, const char **error)
{
	ARG_UNUSED(slot);
	*error = "no hold in this build";

	return -ENOTSUP;
}
#endif

static void sd_thread_fn(void *a, void *b, void *c)
{
	struct sd_slot *slot = a;

	ARG_UNUSED(b);
	ARG_UNUSED(c);

	while (1) {
		const char *error = NULL;
		int ret;

		k_sem_take(&slot->wake, K_FOREVER);

		ret = sd_slot_open(slot, slot->job.hold == 0, &error);
		if (ret == 0) {
			ret = slot->job.hold > 0 ? sd_hold(slot, &error) :
			      slot->job.size > 0 ? sd_write(slot, &error) :
			      slot->job.peek > 0 ? sd_peek_job(slot, &error) :
			      sd_probe(slot, &error);
		}
		/*
		 * A rail that could not be taken down is reported in place of
		 * the job's own result: host power on and the next job are
		 * refused until a power off succeeds.
		 */
		if (sd_slot_close(slot) < 0) {
			ret = -EIO;
			error = "slot power not released";
		}
		host_power_lockout(false);

		if (ret < 0) {
			LOG_ERR("%s: %s", slot->name, error);
		} else if (slot->job.size > 0) {
			LOG_INF("%s: wrote %llu bytes, crc32 %08x", slot->name,
				slot->job.size, slot->crc);
		}

		/*
		 * Go idle last, with the result, under the lock that a job
		 * starts under. Closing the pipe wakes a caller that still
		 * waits for room: it finds the result in sd_get_status().
		 * Whoever then sees the slot idle is not turned away by this
		 * job's lockout.
		 */
		k_mutex_lock(&slot->lock, K_FOREVER);
		slot->error = error;
		slot->result = ret;
		if (slot->peek != NULL) {
			/* The caller of sd_peek() or sd_poke() still waits: wake it */
			slot->peek->error = error;
			slot->peek->ret = ret;
			k_sem_give(&slot->peek->done);
			slot->peek = NULL;
		}
		atomic_set(&slot->state, SD_IDLE);
		k_pipe_close(&slot->pipe);
		k_mutex_unlock(&slot->lock);
	}
}

/*
 * Hand a job to the sd thread: a write of size bytes, a hold of hold
 * seconds, or a probe if both are 0. Returns at once: 0, -EALREADY if a
 * job is running, -EBUSY if a host power operation is in progress or
 * another borrower has locked out host power, -EPERM if the host is not
 * off, -ENODEV if sd_slot_init() failed.
 * With peek set, the job is what peek asks for, not a probe. With fill
 * set, the write's image is that test data, and no caller brings it.
 */
static int sd_start(struct sd_slot *slot, uint64_t size, unsigned int hold,
		    struct sd_peek *peek, const struct test_data *fill)
{
	int ret = 0;

	if (!slot->ready) {
		return -ENODEV;
	}

	/* Under the lock, so that two callers cannot both find the slot idle */
	k_mutex_lock(&slot->lock, K_FOREVER);
	if (atomic_get(&slot->state) != SD_IDLE) {
		ret = -EALREADY;
		goto out;
	}

	ret = host_power_lockout(true);
	if (ret < 0) {
		goto out;
	}

	atomic_set(&slot->alive, k_uptime_get_32());
	atomic_set(&slot->state, SD_STARTING);
	/* An abort from here on is meant for this job */
	atomic_clear(&slot->abort);

	slot->job.size = size;
	slot->job.hold = hold;
	slot->job.peek = peek != NULL ? peek->len : 0;
	slot->job.off = peek != NULL ? peek->off : 0;
	slot->job.poke = peek != NULL && peek->poke != NULL;
	slot->peek = peek;
	if (fill != NULL) {
		slot->job.fill = *fill;
	} else {
		memset(&slot->job.fill, 0, sizeof(slot->job.fill));
	}

	slot->got = 0;
	if (size > 0 && fill == NULL) {
		/*
		 * Open the pipe again: the job before left it closed. For
		 * test data it stays closed, and sd_write_data() refuses.
		 */
		k_pipe_init(&slot->pipe, NULL, 0);
	}

	slot->done = 0;
	slot->card_sectors = 0;
	slot->crc = 0;
	slot->detected = -ENODATA;
	slot->boot_sig = false;
	slot->result = 1;
	k_sem_give(&slot->wake);

out:
	k_mutex_unlock(&slot->lock);

	return ret;
}

int sd_write_begin(uint64_t size, uint64_t offset)
{
	struct sd_slot *slot = &sd_slots[0];
	int ret = 0;

	if (size == 0 || offset >= size) {
		return -EINVAL;
	}
	if (offset == 0) {
		return sd_start(slot, size, 0, NULL, NULL);
	}

	/* More of the write that is under way, if these are its next bytes */
	k_mutex_lock(&slot->lock, K_FOREVER);
	if (atomic_get(&slot->state) == SD_IDLE || slot->job.size != size ||
	    slot->job.fill.kind != TEST_DATA_NONE || slot->got != offset) {
		ret = -EINVAL;
	}
	k_mutex_unlock(&slot->lock);

	return ret;
}

static const char *const sd_state_names[] = {
	[SD_IDLE] = "idle",
	[SD_STARTING] = "starting",
	[SD_WRITING] = "writing",
	[SD_VERIFYING] = "verifying",
	[SD_HOLDING] = "holding",
};

void sd_get_status(struct sd_status *st)
{
	struct sd_slot *slot = &sd_slots[0];
	uint32_t alive;

	/* A job starts and ends under the lock: its state and result agree */
	k_mutex_lock(&slot->lock, K_FOREVER);
	st->name = slot->name;
	st->state = atomic_get(&slot->state);
	st->state_name = sd_state_names[st->state];
	/* The stamp before the clock: a stamp from after it would look 49 days old */
	alive = atomic_get(&slot->alive);
	st->stalled = st->state != SD_IDLE &&
		      k_uptime_get_32() - alive > SD_STALL_MS;
	st->result = slot->result;
	st->error = st->result < 0 ? slot->error : NULL;
	st->size = slot->job.size;
	/* The last sector is padded; never report more than the image */
	st->done = MIN((uint64_t)slot->done * SD_SECTOR, st->size);
	st->card_size = (uint64_t)slot->card_sectors * SD_SECTOR;
	st->crc32 = slot->crc;
	st->card_detect = slot->detected;
	st->boot_sig = slot->boot_sig;
	st->hold = slot->job.hold > 0;
	st->peek = slot->job.peek > 0;
	k_mutex_unlock(&slot->lock);
}

int sd_slot_init(void)
{
	int ret = 0;

	for (size_t i = 0; i < NSD; i++) {
		struct sd_slot *slot = &sd_slots[i];
		bool ready = slot->card_detect.port == NULL ||
			     gpio_is_ready_dt(&slot->card_detect);

		/* Also for a slot that is not ready: its functions take these */
		k_mutex_init(&slot->lock);
		k_pipe_init(&slot->pipe, NULL, 0);
		k_pipe_close(&slot->pipe);
		k_sem_init(&slot->wake, 0, 1);
		k_timer_init(&slot->read_timer, sd_read_running, NULL);
		slot->buf = sd_bufs[i];
		slot->sector0 = slot->buf + SD_CHUNK;

		if (!ready) {
			LOG_ERR("%s: SD GPIO devices not ready", slot->name);
			ret = -ENODEV;
			continue;
		}

		if (slot->card_detect.port != NULL) {
			gpio_pin_configure_dt(&slot->card_detect, GPIO_INPUT);
		}

		/*
		 * The slot is the host's until a job takes it: the mux is the
		 * mux subsystem's, which routed it to the host before this,
		 * as the board's hogs had. The card is not touched.
		 */
		if (slot->mux_label != NULL) {
			if (!IS_ENABLED(CONFIG_APP_MUXES)) {
				LOG_ERR("%s: behind mux %s, and APP_MUXES is not built",
					slot->name, slot->mux_label);
				ret = -ENODEV;
				continue;
			}
			slot->mux = mux_find(slot->mux_label);
			if (slot->mux == NULL || !mux_has_route(slot->mux, slot->mux_route)) {
				LOG_ERR("%s: no mux %s with route %s", slot->name,
					slot->mux_label, slot->mux_route);
				ret = -ENODEV;
				continue;
			}
		}

		k_thread_create(&slot->thread, sd_stacks[i],
				K_THREAD_STACK_SIZEOF(sd_stacks[i]), sd_thread_fn,
				slot, NULL, NULL, SD_PRIO, 0, K_NO_WAIT);
		k_thread_name_set(&slot->thread, "sd");
		slot->ready = true;
	}

	return ret;
}

static const char *sd_start_error(int err)
{
	switch (err) {
	case -EALREADY:
		return "a job is already running";
	case -EPERM:
		return "host is not off";
	case -EBUSY:
		return "host power operation in progress";
	default:
		return "SD slot not initialised";
	}
}

/*
 * Start the peek or the poke and sleep until its job is over. If that
 * takes too long, take the caller's block away from the job, which then
 * has nowhere to put what it reads and no more bytes to write.
 */
static int sd_peek_run(struct sd_slot *slot, struct sd_peek *peek, const char **error)
{
	int ret;

	if (peek->len == 0) {
		*error = "no bytes asked for";
		return -EINVAL;
	}

	k_sem_init(&peek->done, 0, 1);
	ret = sd_start(slot, 0, 0, peek, NULL);
	if (ret < 0) {
		*error = sd_start_error(ret);
		return ret;
	}

	if (k_sem_take(&peek->done, K_SECONDS(SD_PEEK_S)) != 0) {
		k_mutex_lock(&slot->lock, K_FOREVER);
		/* Unless the job has ended meanwhile, with its result in the block */
		if (slot->peek == peek) {
			slot->peek = NULL;
			peek->ret = -ETIMEDOUT;
			peek->error = "still running, see sd status";
		}
		k_mutex_unlock(&slot->lock);
	}

	*error = peek->error;

	return peek->ret;
}

int sd_peek(uint64_t offset, uint8_t *data, size_t len, const char **error)
{
	struct sd_peek peek = { .off = offset, .len = len, .data = data };

	return sd_peek_run(&sd_slots[0], &peek, error);
}

int sd_poke(uint64_t offset, const uint8_t *data, size_t len, const char **error)
{
	struct sd_peek peek = { .off = offset, .len = len, .poke = data };

	return sd_peek_run(&sd_slots[0], &peek, error);
}

/*
 * Poll until the job that the shell started is over, or until a hold
 * has started. Returns false if the status is another job's by then: a
 * write or a peek can start in the moment after a job has ended.
 */
static bool sd_wait(struct sd_status *st, bool hold)
{
	for (int i = 0; i < 300; i++) {
		sd_get_status(st);
		if (st->size != 0 || st->hold != hold || st->peek) {
			return false;
		}
		if (st->state == SD_IDLE || (hold && st->state == SD_HOLDING)) {
			break;
		}
		k_msleep(100);
	}

	return true;
}

static void sd_print_card(const struct shell *sh, const struct sd_status *st)
{
	shell_print(sh, "card: %llu sectors (%llu MiB)",
		    st->card_size / SD_SECTOR, st->card_size >> 20);
}

static int cmd_sd_status(const struct shell *sh, size_t argc, char **argv)
{
	struct sd_status st;
	int host = host_power_state();

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	/* sd_get_status() takes the slot's lock, which sd_slot_init() sets up */
	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	sd_get_status(&st);

	shell_print(sh, "%s: %s%s, host %s", st.name, st.state_name,
		    st.stalled ? " (stalled)" : "",
		    host < 0 ? "unknown" : host ? "on" : "off");

	if (st.card_detect >= 0) {
		shell_print(sh, "card detect %d, as the job read it", st.card_detect);
	}

	if (st.card_size > 0) {
		sd_print_card(sh, &st);
	}

	if (st.result < 0) {
		shell_print(sh, "last job: failed: %s (err=%d)", st.error,
			    st.result);
	} else if (st.result > 0 && st.state == SD_IDLE) {
		shell_print(sh, "last job: none");
	} else if (st.size == 0) {
		shell_print(sh, "last job: %s %s",
			    st.hold ? "hold" : st.peek ? "hexdump" : "probe",
			    st.result == 0 ? "ok" : "running");
	} else if (st.result == 0) {
		shell_print(sh, "last job: ok, %llu bytes, crc32 %08x", st.size,
			    st.crc32);
	} else {
		shell_print(sh, "last job: running, %llu of %llu bytes", st.done,
			    st.size);
	}

	return 0;
}

static int cmd_sd_probe(const struct shell *sh, size_t argc, char **argv)
{
	struct sd_status st;
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = sd_start(&sd_slots[0], 0, 0, NULL, NULL);
	if (rc < 0) {
		shell_error(sh, "sd probe failed: %s (err=%d)",
			    sd_start_error(rc), rc);
		return rc;
	}

	if (!sd_wait(&st, false)) {
		shell_error(sh, "sd probe is over and another job has the slot, "
			    "see sd status");
		return -EBUSY;
	}
	if (st.result < 0) {
		shell_error(sh, "sd probe failed: %s (err=%d)", st.error,
			    st.result);
		return st.result;
	}
	if (st.result > 0) {
		shell_error(sh, "sd probe still running, see sd status");
		return -ETIMEDOUT;
	}

	sd_print_card(sh, &st);

	return 0;
}

#ifdef CONFIG_APP_BOARD_TEST
static int cmd_sd_hold(const struct shell *sh, size_t argc, char **argv)
{
	unsigned long seconds = 60;
	struct sd_status st;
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
	if (seconds == 0 || seconds > SD_HOLD_MAX_S) {
		shell_error(sh, "sd hold failed: 1 to %d seconds (err=%d)",
			    SD_HOLD_MAX_S, -EINVAL);
		return -EINVAL;
	}

	rc = sd_start(&sd_slots[0], 0, seconds, NULL, NULL);
	if (rc < 0) {
		shell_error(sh, "sd hold failed: %s (err=%d)",
			    sd_start_error(rc), rc);
		return rc;
	}

	/* Wait until the slot is held or the job has failed */
	if (!sd_wait(&st, true)) {
		shell_error(sh, "sd hold is over and another job has the slot, "
			    "see sd status");
		return -EBUSY;
	}
	if (st.result < 0) {
		shell_error(sh, "sd hold failed: %s (err=%d)", st.error,
			    st.result);
		return st.result;
	}
	if (st.state == SD_STARTING) {
		shell_error(sh, "sd hold still starting, see sd status");
		return -ETIMEDOUT;
	}

	shell_print(sh, "%s: held for %lu s, sd abort ends it", st.name, seconds);

	return 0;
}

static int cmd_sd_fill(const struct shell *sh, size_t argc, char **argv)
{
	struct test_data fill;
	struct sd_status st;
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
		shell_error(sh, "sd fill failed: the size is a number of bytes above 0 (err=%d)",
			    -EINVAL);
		return -EINVAL;
	}
	rc = test_data_parse(&fill, size, argv[2], argc > 3 ? argv[3] : NULL, &error);
	if (rc < 0) {
		shell_error(sh, "sd fill failed: %s (err=%d)", error, rc);
		return rc;
	}

	rc = sd_start(&sd_slots[0], size, 0, NULL, &fill);
	if (rc < 0) {
		shell_error(sh, "sd fill failed: %s (err=%d)",
			    sd_start_error(rc), rc);
		return rc;
	}

	/*
	 * Wait until the card is up and the job writes, or the job has
	 * ended. The rest takes minutes: sd status follows it.
	 */
	for (int i = 0; i < 300; i++) {
		sd_get_status(&st);
		if (st.state != SD_STARTING) {
			break;
		}
		k_msleep(100);
	}
	if (st.size != size || st.hold || st.peek) {
		shell_error(sh, "sd fill is over and another job has the slot, "
			    "see sd status");
		return -EBUSY;
	}
	if (st.result < 0) {
		shell_error(sh, "sd fill failed: %s (err=%d)", st.error,
			    st.result);
		return st.result;
	}
	if (st.state == SD_STARTING) {
		shell_error(sh, "sd fill still starting, see sd status");
		return -ETIMEDOUT;
	}

	shell_print(sh, "%s: writing %llu bytes of test data, sd status follows it, "
		    "sd abort ends it", st.name, size);

	return 0;
}
#endif /* CONFIG_APP_BOARD_TEST */

static int cmd_sd_abort(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	atomic_set(&sd_slots[0].abort, 1);

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_sd_cmds,
	SHELL_CMD(status, NULL, "Show the slot and the last job.", cmd_sd_status),
	SHELL_CMD(probe,  NULL, "Initialise the card and read sector 0.",
		  cmd_sd_probe),
#ifdef CONFIG_APP_BOARD_TEST
	SHELL_CMD_ARG(hold, NULL,
		      "Power the slot and take its mux, the card left alone,\n"
		      "to measure the board.\n"
		      "Usage: sd hold [<seconds>]",
		      cmd_sd_hold, 1, 1),
	SHELL_CMD_ARG(fill, NULL,
		      "Write test data that the BMC makes itself, and read it\n"
		      "back: two hex digits, walking, or random or named with a\n"
		      "seed. named starts with a header that test-sd.py\n"
		      "--check-card reads.\n"
		      "Usage: sd fill <bytes> <pattern> [<seed>]",
		      cmd_sd_fill, 3, 1),
#endif
	SHELL_CMD(abort,  NULL, "Stop the running job.", cmd_sd_abort),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(sd, &sub_sd_cmds, "SD card commands", NULL);
