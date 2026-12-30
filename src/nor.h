/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __NOR_H__
#define __NOR_H__

#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum nor_state {
	NOR_IDLE, NOR_STARTING, NOR_WRITING, NOR_HOLDING
};

/* The flash and its latest job, whoever started that */
struct nor_status {
	const char *name;	/* flash label */
	enum nor_state state;
	const char *state_name;	/* "idle", "starting", "writing", "holding" */
	bool stalled;		/* a job runs and has not moved for 15 s */
	int result;		/* 1 no job yet or still running, 0 ok, -errno */
	const char *error;	/* static text when result < 0, else NULL */
	uint64_t size;		/* image bytes of the job, 0 for any other job */
	uint64_t offset;	/* where in the flash the job's image goes */
	uint64_t done;		/* bytes of the image in the sectors that are done */
	uint64_t flash_size;	/* bytes, as the job found it */
	uint32_t crc32;		/* IEEE CRC-32 of the image, once the flash has it */
	uint32_t written;	/* sectors that the job had to write */
	uint32_t unchanged;	/* sectors that already held the image's bytes */
	uint8_t id[3];		/* JEDEC ID, as the job read it */
	bool have_id;		/* the flash driver gave an ID */
	bool hold;		/* the job is, or was, a hold */
	bool peek;		/* the job is, or was, a nor_peek() or nor_poke() */
};

#ifdef CONFIG_APP_NOR
int nor_flash_init(void);

/*
 * Write an image to the flash: nor_write_begin(), then nor_write_data()
 * until the image is complete. The flash is written as the data comes,
 * a sector at a time, each read back, and nor_get_status() has the
 * result. A write that gets no data for 60 s fails. Only one thread may
 * make the write calls.
 */

/*
 * With first 0, begin a write of size bytes at offset in the flash.
 * With any other first, check that the write in progress is of size
 * bytes at offset and continues at first. An error leaves a write in
 * progress as it was. first is what sd_write_begin() calls offset, the
 * place in the image. offset is the image's place in the flash, which
 * a card image does not have.
 *
 * Returns 0, or:
 * -EINVAL if size is 0, or no write of size bytes at offset continues
 *         at first
 * -EALREADY if a job has the flash, try again when the state is NOR_IDLE
 * -EPERM if the host is not off
 * -EBUSY if a host power operation is in progress or another borrower
 *        has locked out host power, try again
 * -ENODEV if nor_flash_init() failed
 */
int nor_write_begin(uint64_t size, uint64_t first, uint64_t offset);

/*
 * Write the next len bytes of the image. Sleeps while the flash is
 * busy.
 *
 * Returns 0, or:
 * -ETIMEDOUT if the data was not written within 5 s, cancel the write
 * -EIO if the write failed, use nor_get_status() to query the reason
 * -EFBIG if the image has fewer than len bytes left, none is written
 */
int nor_write_data(const uint8_t *data, size_t len);

/*
 * Cancel the write in progress, if any. nor_write_data() then fails,
 * and the next write cannot begin until this one has ended
 * (-EALREADY). The flash may hold none, some or all of the image. A
 * write that has all of its data is not cancelled.
 */
void nor_write_cancel(void);

/* Call it from any thread, but not before nor_flash_init() */
void nor_get_status(struct nor_status *st);

/*
 * Read len bytes of the flash, from byte offset on, into data: what
 * the hexdump shell command shows. A job of the flash's thread reads
 * them, and the caller sleeps until that job is over, for 30 s at
 * most. Not before nor_flash_init().
 *
 * Returns 0, or a negative errno with *error set to a text for the
 * user:
 * -EALREADY, -EPERM, -EBUSY, -ENODEV as nor_write_begin()
 * -EINVAL if len is 0
 * -ERANGE if the flash does not have all of these bytes
 * -ETIMEDOUT if the job still runs: data is left alone from then on
 * or what the job failed with, as nor_get_status() has it. A job can
 * fail with -EBUSY or -ENODEV too, where it cannot hold the flash's
 * mux or finds no flash, and *error tells them apart
 */
int nor_peek(uint64_t offset, uint8_t *data, size_t len, const char **error);

/*
 * Write the len bytes of data to the flash, from byte offset on: what
 * "hexdump write" does. A job of the flash's thread writes them with
 * the code that writes an image, and the caller sleeps until that job
 * is over, as for nor_peek(). Only these bytes change, but a sector in
 * which one of them needs a bit back at 1 is erased and written again
 * whole. They may lie in several sectors, which are written one after
 * the other: a job that fails has written none, some or all of them,
 * and one that fails after an erase can leave the rest of that sector
 * blank.
 *
 * Returns 0 once the flash has read back right, or a negative errno
 * with *error set, as nor_peek(). After -ETIMEDOUT the job begins no
 * further sector.
 */
int nor_poke(uint64_t offset, const uint8_t *data, size_t len, const char **error);
#else
static inline int nor_flash_init(void) { return 0; }
/* So that hexdump.c builds without the writer: it then has no "nor" */
static inline int nor_peek(uint64_t offset, uint8_t *data, size_t len,
			   const char **error) { *error = "not built"; return -ENODEV; }
static inline int nor_poke(uint64_t offset, const uint8_t *data, size_t len,
			   const char **error) { *error = "not built"; return -ENODEV; }
#endif

#endif
