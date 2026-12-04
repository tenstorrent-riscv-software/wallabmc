/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Write a raw image to the card in the wallabmc,sd-slot node. A write
 * is started with the image's size, and the thread that started it then
 * brings the image piece by piece: the HTTP server's, for the body of a
 * POST, or of several that each bring a part of the image. The sd
 * thread is the only one that touches the card or the board mux: it
 * takes the slot, which the host must not be using, for the length of
 * one job and locks host power on out meanwhile. A slot that is powered
 * from host rails has them held up for the job, with the host in reset.
 * A second thread works out the checksum while the first one waits for
 * the card. Sector 0 is zeroed with the first data written and gets its
 * content last, so a card whose write did not finish has no partition
 * table rather than half an image that looks whole.
 *
 * docs/sd-card.md has the endpoints and the tests.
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

#include "main.h"
#include "power.h"
#include "sd.h"

#ifdef CONFIG_SDMMC_STM32
#include <soc.h>

/*
 * The STM32 SD driver keeps the wide bus setting in its HAL handle once
 * a card is up, and the HAL applies the handle's setting to the host
 * while the next card it identifies is still on one data line. Left
 * alone, the switch to the wide bus then fails and only the first card
 * init after a BMC reset works. The HAL calls this before it
 * initialises a handle that was de-initialised, as every job leaves
 * it, so start again from one line and let the driver widen the bus
 * the way it does the first time.
 */
void HAL_SD_MspInit(SD_HandleTypeDef *hsd)
{
	hsd->Init.BusWide = SDMMC_BUS_WIDE_1B;
}
#endif

#define SD_MAX_SELECT	4
#define SD_SECTOR	512
#define SD_UPLOAD_S	60	/* a write that gets no data */
#define SD_ROOM_MS	5000	/* a sender that gets no room */
#define SD_STALL_MS	15000
#define SD_POWER_UP_MS	50	/* rail good to card detect; not yet measured */
#define SD_HOLD_MAX_S	600	/* the longest "sd hold" */
#define SD_PRIO		K_LOWEST_APPLICATION_THREAD_PRIO
#define SD_READ_PRIO	CONFIG_SYSTEM_WORKQUEUE_PRIORITY	/* see sd_disk_read() */

#define SD_NODE DT_INST(0, wallabmc_sd_slot)

BUILD_ASSERT(DT_NUM_INST_STATUS_OKAY(wallabmc_sd_slot) == 1,
	     "one wallabmc,sd-slot only");
BUILD_ASSERT(DT_NODE_HAS_STATUS_OKAY(DT_PHANDLE(SD_NODE, disk)),
	     "the sd-slot disk is not enabled");
BUILD_ASSERT(DT_PROP_LEN_OR(SD_NODE, select, 0) <= SD_MAX_SELECT,
	     "too many select lines");
BUILD_ASSERT(!DT_NODE_HAS_PROP(SD_NODE, select) ||
	     DT_NODE_HAS_PROP(SD_NODE, select_mcu),
	     "select needs select-mcu");

/*
 * A slot that has no power while the host is off lists the host rails
 * it needs, in the order a job brings them up. None for a slot with
 * power of its own.
 */
#define SD_RAIL(node, prop, idx) &POWER_RAIL(DT_PHANDLE_BY_IDX(node, prop, idx)),
static const struct power_rail *const sd_rails[] = {
	COND_CODE_1(DT_NODE_HAS_PROP(SD_NODE, power_on_sequence),
		    (DT_FOREACH_PROP_ELEM(SD_NODE, power_on_sequence, SD_RAIL)), ())
};

/* The read-back uses the buffer as two halves */
BUILD_ASSERT(CONFIG_APP_SD_CHUNK_SIZE > 0 &&
	     CONFIG_APP_SD_CHUNK_SIZE % (2 * SD_SECTOR) == 0,
	     "APP_SD_CHUNK_SIZE must be a multiple of 1024");
BUILD_ASSERT(SD_READ_PRIO < 0, "the system work queue must be cooperative");
/* The hardware handler returns 0 for an error, which reads as a CRC here */
BUILD_ASSERT(!IS_ENABLED(CONFIG_CRC_HW_HANDLER),
	     "the SD writer needs the software CRC-32: CONFIG_CRC_HW_HANDLER=n");

struct sd_slot {
	const char *name;
	const char *disk;
	struct gpio_dt_spec enable;		/* port NULL without the line */
	struct gpio_dt_spec card_detect;	/* likewise */
	struct gpio_dt_spec select[SD_MAX_SELECT];
	uint8_t nselect;
	uint8_t select_mcu;
	int8_t select_idle;			/* -1 leaves the lines as inputs */
};

#define NODE_NAME(node) DT_PROP_OR(node, label, DT_NODE_FULL_NAME(node))
#define SD_GPIO_OR(node, prop)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, prop),				\
		    (GPIO_DT_SPEC_GET(DT_PHANDLE(node, prop), gpios)), ({ 0 }))
#define SD_SELECT(node, prop, idx)						\
	GPIO_DT_SPEC_GET(DT_PHANDLE_BY_IDX(node, prop, idx), gpios),
#define SD_SELECTS(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, select),				\
		    (DT_FOREACH_PROP_ELEM(node, select, SD_SELECT)), ())

static const struct sd_slot slot = {
	.name = NODE_NAME(SD_NODE),
	.disk = DT_PROP_OR(DT_PHANDLE(SD_NODE, disk), disk_name, "SD"),
	.enable = SD_GPIO_OR(SD_NODE, enable),
	.card_detect = SD_GPIO_OR(SD_NODE, card_detect),
	.select = { SD_SELECTS(SD_NODE) },
	.nselect = DT_PROP_LEN_OR(SD_NODE, select, 0),
	.select_mcu = DT_PROP_OR(SD_NODE, select_mcu, 0),
	.select_idle = DT_PROP_OR(SD_NODE, select_idle, -1),
};

/*
 * sd_buf is the only copy of the image data; aligned so the driver can
 * DMA. Where the devicetree has a DTCM it is kept there: on the STM32F7
 * boards that memory, beside the main RAM, holds only the Ethernet
 * driver's buffers, and the Atlantis SLT image has no room for sd_buf
 * in its main RAM.
 */
#if DT_NODE_HAS_STATUS_OKAY(DT_CHOSEN(zephyr_dtcm))
#define SD_BUF_SECTION __dtcm_bss_section
#else
#define SD_BUF_SECTION
#endif
static uint8_t sd_buf[CONFIG_APP_SD_CHUNK_SIZE] __aligned(32) SD_BUF_SECTION;
static uint8_t sd_sector0[SD_SECTOR] __aligned(32);

/* Written by the caller that starts a job, read by the sd thread */
static struct {
	uint64_t size;
	bool verify;
	bool probe;
	uint16_t hold;		/* seconds to hold the slot and leave the card alone */
} job;

static bool sd_ready;	/* sd_slot_init() succeeded: a thread runs the jobs */
static atomic_t sd_state = ATOMIC_INIT(SD_IDLE);
static atomic_t sd_abort_req;
static atomic_t sd_alive;	/* k_uptime_get_32() when the sd thread last ran */
static int sd_result = 1;
static const char *sd_error;
static uint32_t sd_done;
static uint32_t sd_card_sectors;
static uint32_t sd_crc;
static int sd_card_detect = -ENODATA;	/* as the last job read it */
static bool sd_boot_sig;		/* as the last probe found sector 0 */

static K_SEM_DEFINE(sd_wake, 0, 1);
static struct k_thread sd_thread;
static K_THREAD_STACK_DEFINE(sd_stack, CONFIG_APP_SD_STACK_SIZE);

/*
 * The image comes in pieces from the thread that started the write,
 * straight into sd_buf: the sd thread says how many bytes it wants and
 * sleeps until it has them, and the sender sleeps while the card is busy
 * with the chunk before. So the sender is held up for as long as a card
 * write takes, and the image is not copied twice.
 */
static struct {
	size_t want;		/* bytes of sd_buf the sd thread waits for */
	size_t have;		/* of which the sender has brought these */
	uint64_t left;		/* bytes of the image the sender still owes */
	uint32_t stamp;		/* k_uptime_get_32() of the last piece */
	bool open;		/* a write takes data, or is about to */
	bool end;		/* the sender has no more */
	int ret;		/* once it takes none: how the write went, 1 for none */
} sd_in = { .ret = 1 };

static K_MUTEX_DEFINE(sd_in_lock);
static K_CONDVAR_DEFINE(sd_in_cond);

/*
 * The checksum of a chunk is worked out by a thread of its own, so
 * that it takes the time the sd thread spends waiting for the card: for
 * the write of the same chunk, or for the read of the next.
 */
static struct {
	const uint8_t *buf;
	size_t len;
	bool busy;
} sd_sum;
static uint32_t sd_sum_crc;

static K_SEM_DEFINE(sd_sum_go, 0, 1);
static K_SEM_DEFINE(sd_sum_done, 0, 1);
static struct k_thread sd_sum_thread;
static K_THREAD_STACK_DEFINE(sd_sum_stack, CONFIG_APP_SD_SUM_STACK_SIZE);

static void sd_sum_thread_fn(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	while (1) {
		k_sem_take(&sd_sum_go, K_FOREVER);
		sd_sum_crc = crc32_ieee_update(sd_sum_crc, sd_sum.buf, sd_sum.len);
		k_sem_give(&sd_sum_done);
	}
}

/* Add buf to the checksum; it must not change before sd_sum_wait() */
static void sd_sum_start(const uint8_t *buf, size_t len)
{
	sd_sum.buf = buf;
	sd_sum.len = len;
	sd_sum.busy = true;
	k_sem_give(&sd_sum_go);
}

/* Returns once the checksum has what was started, if anything was */
static void sd_sum_wait(void)
{
	if (sd_sum.busy) {
		k_sem_take(&sd_sum_done, K_FOREVER);
		sd_sum.busy = false;
	}
}

/*
 * Point the mux at the MCU (value = select_mcu) or back to its idle
 * source; a negative value leaves the lines as inputs.
 */
static void sd_select(int value)
{
	for (int i = 0; i < slot.nselect; i++) {
		gpio_flags_t flags = GPIO_INPUT;

		if (value >= 0) {
			flags = (value >> i) & 1 ? GPIO_OUTPUT_ACTIVE :
						   GPIO_OUTPUT_INACTIVE;
		}
		gpio_pin_configure_dt(&slot.select[i], flags);
	}
}

/* Disconnect the mux while the select lines change so the bus is never split */
static void sd_mux(int value)
{
	if (slot.enable.port != NULL) {
		gpio_pin_set_dt(&slot.enable, 0);
	}
	sd_select(value);
	if (slot.enable.port != NULL) {
		gpio_pin_set_dt(&slot.enable, 1);
	}
	k_msleep(1);
}

/*
 * Note that the sd thread is running, which it does before every call
 * that can block for long. Returns true when it has been asked to stop.
 */
static bool sd_tick(void)
{
	atomic_set(&sd_alive, k_uptime_get_32());

	return atomic_get(&sd_abort_req) != 0;
}

static int sd_disk_write(const uint8_t *buf, uint32_t sector, uint32_t count,
			 const char **error)
{
	sd_tick();
	if (disk_access_write(slot.disk, buf, sector, count) != 0) {
		LOG_ERR("%s: write of %u sectors at %u failed", slot.name,
			count, sector);
		*error = "write failed";
		return -EIO;
	}

	return 0;
}

/*
 * The STM32 driver starts a read of several sectors with the card's
 * interrupt on, then sends the read command and polls for the answer
 * in the calling thread. A thread that takes the CPU there for longer
 * than the transfer lasts (a TLS handshake does) lets the interrupt
 * handler receive the data and send the stop command, and the answer
 * the caller polls for is gone: five seconds of polling later the
 * driver fails a read that worked, and it stays one completion ahead
 * of the card. Every job fails until the BMC reboots.
 *
 * So the sd thread goes into a read at the system work queue's
 * priority, which is cooperative: no thread preempts it. The work item
 * that puts it back cannot run before it sleeps and, queued first at
 * the same priority, runs before it does again. As nothing else uses
 * the card, that sleep is the wait for the transfer. The driver's wait
 * for the card after the transfer, which has no timeout, is then as
 * preemptible as it was, except in a read whose transfer is over
 * before the work item got to run: a card that stops answering in such
 * a read keeps every other thread off the CPU, and only a reset of the
 * BMC from outside ends that. Interrupt handlers are not kept away,
 * and a write needs none of this: its command is answered before any
 * data moves. All of it can go once the driver guards the start of a
 * read itself.
 */
static void sd_read_started(struct k_work *work)
{
	ARG_UNUSED(work);

	k_thread_priority_set(&sd_thread, SD_PRIO);
}

static K_WORK_DEFINE(sd_read_work, sd_read_started);

static int sd_disk_read(uint8_t *buf, uint32_t sector, uint32_t count,
			const char **error)
{
	int ret;

	sd_tick();
	k_thread_priority_set(&sd_thread, SD_READ_PRIO);
	k_work_submit(&sd_read_work);
	ret = disk_access_read(slot.disk, buf, sector, count);
	/* For a read that did not sleep: a RAM disk, or one that fails at once */
	k_work_cancel(&sd_read_work);
	if (k_thread_priority_get(&sd_thread) != SD_PRIO) {
		k_thread_priority_set(&sd_thread, SD_PRIO);
	}
	if (ret != 0) {
		LOG_ERR("%s: read of %u sectors at %u failed", slot.name,
			count, sector);
		*error = "read failed";
		return -EIO;
	}

	return 0;
}

/*
 * Wait until the sender has brought the next len bytes of the image
 * into sd_buf, in 1 s steps so an abort is seen
 */
static int sd_fill(size_t len, const char **error)
{
	int ret = 0;

	k_mutex_lock(&sd_in_lock, K_FOREVER);
	sd_in.have = 0;
	sd_in.want = len;
	sd_in.stamp = k_uptime_get_32();
	k_condvar_broadcast(&sd_in_cond);

	while (sd_in.have < len) {
		if (sd_tick()) {
			*error = "aborted";
			ret = -ECANCELED;
		} else if (sd_in.end) {
			*error = "upload ended early";
			ret = -ECONNRESET;
		} else if (k_uptime_get_32() - sd_in.stamp > SD_UPLOAD_S * MSEC_PER_SEC) {
			*error = "upload stalled";
			ret = -ETIMEDOUT;
		}
		if (ret < 0) {
			break;
		}
		k_condvar_wait(&sd_in_cond, &sd_in_lock, K_SECONDS(1));
	}

	/* Nothing more goes into sd_buf until the next call */
	sd_in.want = 0;
	sd_in.have = 0;
	k_mutex_unlock(&sd_in_lock);

	return ret;
}

/*
 * The write takes no more data: wake a sender that waits to know how it
 * went, with the job in the state it is to find, which is the idle one
 * for a job that is over
 */
static void sd_in_close(int ret, enum sd_state state)
{
	k_mutex_lock(&sd_in_lock, K_FOREVER);
	atomic_set(&sd_state, state);
	if (sd_in.open) {
		sd_in.open = false;
		sd_in.ret = ret;
		k_condvar_broadcast(&sd_in_cond);
	}
	k_mutex_unlock(&sd_in_lock);
}

int sd_write_data(const uint8_t *data, size_t len)
{
	/* One limit for the call, however often it has to wait */
	k_timepoint_t end = sys_timepoint_calc(K_MSEC(SD_ROOM_MS));
	int ret = 0;

	k_mutex_lock(&sd_in_lock, K_FOREVER);
	if (sd_in.open && len > sd_in.left) {
		/* Not the image that was announced: none of it is taken */
		k_mutex_unlock(&sd_in_lock);
		return -EMSGSIZE;
	}

	while (1) {
		if (!sd_in.open) {
			/*
			 * Over, with the whole image or without. Not the job's
			 * own error number, which may be one of this function's.
			 */
			ret = sd_in.ret > 0 ? -EPIPE : sd_in.ret < 0 ? -EIO :
			      len > 0 ? -EMSGSIZE : 1;
			break;
		}

		if (len > 0 && sd_in.have < sd_in.want) {
			size_t n = MIN(len, sd_in.want - sd_in.have);

			memcpy(sd_buf + sd_in.have, data, n);
			sd_in.have += n;
			sd_in.left -= n;
			sd_in.stamp = k_uptime_get_32();
			data += n;
			len -= n;
			if (sd_in.have == sd_in.want) {
				k_condvar_broadcast(&sd_in_cond);
			}
			continue;
		}

		if (len == 0 && sd_in.left > 0) {
			break;
		}

		/*
		 * For room, while the card is busy with the chunk before or
		 * the job has not got as far as the card, or with nothing
		 * left to bring for the card to have it all
		 */
		if (k_condvar_wait(&sd_in_cond, &sd_in_lock,
				   sys_timepoint_timeout(end)) != 0) {
			ret = len > 0 ? -ETIMEDOUT : -EINPROGRESS;
			break;
		}
	}
	k_mutex_unlock(&sd_in_lock);

	return ret;
}

void sd_write_end(void)
{
	k_mutex_lock(&sd_in_lock, K_FOREVER);
	sd_in.end = true;
	k_condvar_broadcast(&sd_in_cond);
	k_mutex_unlock(&sd_in_lock);
}

int sd_write_next(uint64_t *size, uint64_t *offset)
{
	int ret = -EPIPE;

	k_mutex_lock(&sd_in_lock, K_FOREVER);
	if (sd_in.open && !sd_in.end) {
		*size = job.size;
		*offset = job.size - sd_in.left;
		ret = 0;
	}
	k_mutex_unlock(&sd_in_lock);

	return ret;
}

/*
 * Take the image and write it chunk by chunk. Sector 0 is held back and
 * written once the whole image has arrived.
 */
static int sd_receive(const char **error)
{
	uint64_t left = job.size;
	uint32_t sector = 0;
	int ret;

	sd_sum_crc = 0;

	while (left > 0) {
		size_t len = MIN(left, sizeof(sd_buf));
		uint32_t count = DIV_ROUND_UP(len, SD_SECTOR);

		ret = sd_fill(len, error);
		if (ret < 0) {
			return ret;
		}

		/* The write does not change the chunk, so sum it meanwhile */
		sd_sum_start(sd_buf, len);

		memset(sd_buf + len, 0, count * SD_SECTOR - len);
		if (sector == 0) {
			/* This does: the first chunk is summed before */
			sd_sum_wait();
			memcpy(sd_sector0, sd_buf, SD_SECTOR);
			memset(sd_buf, 0, SD_SECTOR);
		}

		ret = sd_disk_write(sd_buf, sector, count, error);
		sd_sum_wait();
		if (ret < 0) {
			return ret;
		}

		sector += count;
		left -= len;
		sd_done = sector;
	}

	sd_crc = sd_sum_crc;

	return sd_disk_write(sd_sector0, 0, 1, error);
}

/* Read the image back and compare its CRC-32 with the one received */
static int sd_verify(const char **error)
{
	const size_t half = sizeof(sd_buf) / 2;
	uint64_t left = job.size;
	uint32_t sector = 0;
	uint8_t *buf = sd_buf;
	int ret;

	sd_sum_crc = 0;

	/* One half of the buffer is read while the other one is summed */
	while (left > 0) {
		size_t len = MIN(left, half);
		uint32_t count = DIV_ROUND_UP(len, SD_SECTOR);

		if (sd_tick()) {
			*error = "aborted";
			ret = -ECANCELED;
		} else {
			ret = sd_disk_read(buf, sector, count, error);
		}
		sd_sum_wait();
		if (ret < 0) {
			return ret;
		}

		sd_sum_start(buf, len);
		buf = buf == sd_buf ? sd_buf + half : sd_buf;
		sector += count;
		left -= len;
		sd_done = sector;
	}
	sd_sum_wait();

	if (sd_sum_crc != sd_crc) {
		*error = "verify mismatch";
		return -EILSEQ;
	}

	return 0;
}

/*
 * For a meter or a scope: the slot powered and at the MCU for a while,
 * the card left alone. Card detect is read again every second.
 */
static int sd_hold(const char **error)
{
	atomic_set(&sd_state, SD_HOLDING);
	LOG_INF("%s: held for %u s", slot.name, job.hold);

	for (unsigned int i = 0; i < job.hold; i++) {
		if (sd_tick()) {
			*error = "aborted";
			return -ECANCELED;
		}

		k_msleep(1000);
		if (slot.card_detect.port != NULL) {
			sd_card_detect = gpio_pin_get_dt(&slot.card_detect);
		}
	}

	return 0;
}

static void sd_job(void)
{
	const char *error = NULL;
	bool card = false;
	bool powered = false;
	uint32_t val;
	int ret;

	if (ARRAY_SIZE(sd_rails) > 0) {
		sd_tick();
		ret = power_hold_rails(sd_rails, ARRAY_SIZE(sd_rails));
		if (ret < 0) {
			error = "slot power failed";
			goto out;
		}
		powered = true;
		/* For the card's supply and the pull-up of card detect */
		k_msleep(SD_POWER_UP_MS);
	}

	if (slot.card_detect.port != NULL) {
		sd_card_detect = gpio_pin_get_dt(&slot.card_detect);
		if (sd_card_detect == 0 && job.hold == 0) {
			error = "no card";
			ret = -ENODEV;
			goto out;
		}
	}

	sd_mux(slot.select_mcu);

	if (job.hold > 0) {
		ret = sd_hold(&error);
		goto out;
	}

	card = true;
	sd_tick();
	if (disk_access_ioctl(slot.disk, DISK_IOCTL_CTRL_INIT, NULL) != 0) {
		error = "card init failed";
		ret = -EIO;
		goto out;
	}

	if (disk_access_ioctl(slot.disk, DISK_IOCTL_GET_SECTOR_SIZE, &val) != 0 ||
	    val != SD_SECTOR ||
	    disk_access_ioctl(slot.disk, DISK_IOCTL_GET_SECTOR_COUNT, &val) != 0) {
		error = "unsupported sector size";
		ret = -ENOTSUP;
		goto out;
	}
	sd_card_sectors = val;

	if (job.probe) {
		ret = sd_disk_read(sd_buf, 0, 1, &error);
		if (ret == 0) {
			sd_boot_sig = sd_buf[510] == 0x55 && sd_buf[511] == 0xaa;
			LOG_INF("%s: %u MiB card, sector 0 %s in 55 AA", slot.name,
				val / 2048, sd_boot_sig ? "ends" : "does not end");
		}
		goto out;
	}

	/* Not DIV_ROUND_UP(): it wraps for a size close to 2^64 */
	if (job.size > (uint64_t)val * SD_SECTOR) {
		error = "image larger than card";
		ret = -EFBIG;
		goto out;
	}

	atomic_set(&sd_state, SD_WRITING);
	LOG_INF("%s: writing %llu bytes", slot.name, job.size);
	ret = sd_receive(&error);
	if (ret == 0 && job.verify) {
		/* The sender is told at once: the read-back is not its to wait for */
		sd_done = 0;
		sd_in_close(0, SD_VERIFYING);
		ret = sd_verify(&error);
		if (ret < 0) {
			/* Best effort: do not leave a bad image that looks whole */
			memset(sd_buf, 0, SD_SECTOR);
			sd_tick();
			if (disk_access_write(slot.disk, sd_buf, 0, 1) != 0) {
				LOG_WRN("%s: sector 0 not wiped", slot.name);
			}
		}
	}

out:
	if (card) {
		/*
		 * Forced: an I/O error can leave the driver busy, and the
		 * next job must start from a card that is initialised again.
		 */
		bool force = true;

		sd_tick();
		disk_access_ioctl(slot.disk, DISK_IOCTL_CTRL_DEINIT, &force);
	}

	sd_mux(slot.select_idle);
	if (powered) {
		sd_tick();
		if (power_hold_rails(NULL, 0) < 0) {
			/* power on, which is refused from here on, says more */
			LOG_ERR("%s: slot power not released", slot.name);
		}
	}
	host_power_lockout(false);

	if (ret < 0) {
		LOG_ERR("%s: %s", slot.name, error);
	} else if (!job.probe && job.hold == 0) {
		LOG_INF("%s: wrote %llu bytes, crc32 %08x", slot.name, job.size,
			sd_crc);
	}

	sd_error = error;
	sd_result = ret;
	/*
	 * Last, so that a sender that still waits can power on or write
	 * again at once: that of a write that failed, or of one that is not
	 * read back
	 */
	sd_in_close(ret, SD_IDLE);
}

static void sd_thread_fn(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	while (1) {
		k_sem_take(&sd_wake, K_FOREVER);
		sd_job();
	}
}

/* Hand a job to the sd thread, on the caller's thread */
static int sd_start(uint64_t size, bool verify, bool probe, unsigned int hold)
{
	int ret = 0;

	if (!sd_ready) {
		return -ENODEV;
	}

	/*
	 * Under the lock: the job before gives the slot up and tells its
	 * sender so in one step, which a new job must not come between
	 */
	k_mutex_lock(&sd_in_lock, K_FOREVER);
	if (atomic_get(&sd_state) != SD_IDLE) {
		ret = -EALREADY;
		goto out;
	}

	/*
	 * Stamped before the state shows a job, or sd_get_status() could
	 * take the new job for a stalled one. Not while a job runs: its
	 * own stamp is what tells whether it has stalled.
	 */
	atomic_set(&sd_alive, k_uptime_get_32());
	atomic_set(&sd_state, SD_STARTING);
	/* An abort from here on is meant for this job */
	atomic_clear(&sd_abort_req);

	ret = host_power_lockout(true);
	if (ret < 0) {
		atomic_set(&sd_state, SD_IDLE);
		goto out;
	}

	job.size = size;
	job.verify = verify;
	job.probe = probe;
	job.hold = hold;

	/* The sender of the job before may have left any of this behind */
	sd_in.want = 0;
	sd_in.have = 0;
	sd_in.left = size;
	sd_in.open = size > 0;
	sd_in.end = false;
	/* A sender left from an earlier write gets no answer of this job's */
	sd_in.ret = 1;

	sd_done = 0;
	sd_card_sectors = 0;
	sd_crc = 0;
	sd_card_detect = -ENODATA;
	sd_boot_sig = false;
	/* sd_error stays: a reader that still has the old result needs it */
	sd_result = 1;
	k_sem_give(&sd_wake);

out:
	k_mutex_unlock(&sd_in_lock);

	return ret;
}

int sd_probe_start(void)
{
	return sd_start(0, false, true, 0);
}

int sd_hold_start(unsigned int seconds)
{
	if (seconds == 0 || seconds > SD_HOLD_MAX_S) {
		return -EINVAL;
	}

	return sd_start(0, false, false, seconds);
}

int sd_write_start(uint64_t size, bool verify)
{
	if (size == 0) {
		return -EINVAL;
	}

	return sd_start(size, verify, false, 0);
}

void sd_abort(void)
{
	atomic_set(&sd_abort_req, 1);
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
	uint32_t alive;

	st->name = slot.name;
	st->state = atomic_get(&sd_state);
	st->state_name = sd_state_names[st->state];
	/*
	 * After the state, which a job shows only once it is stamped, and
	 * before the clock: a tick in between would otherwise look like
	 * 49 days of silence.
	 */
	alive = atomic_get(&sd_alive);
	st->stalled = st->state != SD_IDLE &&
		      k_uptime_get_32() - alive > SD_STALL_MS;
	st->result = sd_result;
	st->error = st->result < 0 ? sd_error : NULL;
	st->size = job.size;
	/* The last sector is padded; never report more than the image */
	st->done = MIN((uint64_t)sd_done * SD_SECTOR, st->size);
	st->card_size = (uint64_t)sd_card_sectors * SD_SECTOR;
	st->crc32 = sd_crc;
	st->card_detect = sd_card_detect;
	st->boot_sig = sd_boot_sig;
	st->hold = job.hold > 0;
	st->verify = job.verify;
}

int sd_slot_init(void)
{
	bool ready = (slot.enable.port == NULL || gpio_is_ready_dt(&slot.enable)) &&
		     (slot.card_detect.port == NULL ||
		      gpio_is_ready_dt(&slot.card_detect));

	for (int i = 0; i < slot.nselect; i++) {
		ready = ready && gpio_is_ready_dt(&slot.select[i]);
	}

	if (!ready) {
		LOG_ERR("%s: SD GPIO devices not ready", slot.name);
		return -ENODEV;
	}

	if (slot.card_detect.port != NULL) {
		gpio_pin_configure_dt(&slot.card_detect, GPIO_INPUT);
	}

	/*
	 * The slot is the host's until a job takes it. Not sd_mux(): the
	 * board's hogs already set this state, so there is nothing to
	 * disconnect while it changes. The card is not touched.
	 */
	sd_select(slot.select_idle);
	if (slot.enable.port != NULL) {
		gpio_pin_configure_dt(&slot.enable, GPIO_OUTPUT_ACTIVE);
	}

	k_thread_create(&sd_thread, sd_stack, K_THREAD_STACK_SIZEOF(sd_stack),
			sd_thread_fn, NULL, NULL, NULL, SD_PRIO, 0, K_NO_WAIT);
	k_thread_name_set(&sd_thread, "sd");
	/* Not a higher priority, or it would sum a chunk before the write starts */
	k_thread_create(&sd_sum_thread, sd_sum_stack,
			K_THREAD_STACK_SIZEOF(sd_sum_stack), sd_sum_thread_fn,
			NULL, NULL, NULL, SD_PRIO, 0, K_NO_WAIT);
	k_thread_name_set(&sd_sum_thread, "sd_sum");
	sd_ready = true;

	return 0;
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

/* Poll until the job is over (idle) or has got as far as it can alone */
static void sd_wait(struct sd_status *st, bool idle)
{
	for (int i = 0; i < 300; i++) {
		sd_get_status(st);
		if (idle ? st->state == SD_IDLE : st->state != SD_STARTING) {
			break;
		}
		k_msleep(100);
	}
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
		shell_print(sh, "last job: %s %s", st.hold ? "hold" : "probe",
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

	rc = sd_probe_start();
	if (rc < 0) {
		shell_error(sh, "sd probe failed: %s (err=%d)",
			    sd_start_error(rc), rc);
		return rc;
	}

	sd_wait(&st, true);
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
		seconds = strtoul(argv[1], &end, 0);
		if (!isdigit((unsigned char)argv[1][0]) || *end != '\0') {
			seconds = 0;
		}
	}

	/* Out of range either way: no truncation to a time that is in range */
	rc = sd_hold_start(seconds > SD_HOLD_MAX_S ? 0 : seconds);
	if (rc == -EINVAL) {
		shell_error(sh, "sd hold failed: 1 to %d seconds (err=%d)",
			    SD_HOLD_MAX_S, rc);
		return rc;
	}
	if (rc < 0) {
		shell_error(sh, "sd hold failed: %s (err=%d)",
			    sd_start_error(rc), rc);
		return rc;
	}

	/* Until the slot is held, or its supply turned the job down */
	sd_wait(&st, false);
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

static int cmd_sd_abort(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	sd_abort();

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_sd_cmds,
	SHELL_CMD(status, NULL, "Show the slot and the last job.", cmd_sd_status),
	SHELL_CMD(probe,  NULL, "Initialise the card and read sector 0.",
		  cmd_sd_probe),
	SHELL_CMD_ARG(hold, NULL,
		      "Power the slot and take its mux, the card left alone,\n"
		      "to measure the board.\n"
		      "Usage: sd hold [<seconds>]",
		      cmd_sd_hold, 1, 1),
	SHELL_CMD(abort,  NULL, "Stop the running job.", cmd_sd_abort),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(sd, &sub_sd_cmds, "SD card commands", NULL);
