/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __SD_H__
#define __SD_H__

#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum sd_state {
	SD_IDLE, SD_STARTING, SD_WRITING, SD_VERIFYING, SD_HOLDING
};

/* The slot and its latest job, whoever started that */
struct sd_status {
	const char *name;	/* slot label */
	enum sd_state state;
	const char *state_name;	/* "idle", "starting", "writing", ... */
	bool stalled;		/* a job runs and has not moved for 15 s */
	int result;		/* 1 no job yet or still running, 0 ok, -errno */
	const char *error;	/* static text when result < 0, else NULL */
	uint64_t size;		/* image bytes of the job, 0 for any other job */
	uint64_t done;		/* bytes written (writing) or read back (verifying) */
	uint64_t card_size;	/* bytes, as the job found it */
	uint32_t crc32;		/* IEEE CRC-32 of the image, once the card has it */
	int card_detect;	/* 1 present, 0 absent, -ENODATA not wired or not read */
	bool boot_sig;		/* the job was a probe that found 55 AA in sector 0 */
	bool hold;		/* the job is, or was, a hold */
	bool peek;		/* the job is, or was, an sd_peek() or sd_poke() */
};

#ifdef CONFIG_APP_SD
int sd_slot_init(void);

/*
 * Write an image to the card: sd_write_begin(), then sd_write_data()
 * until the image is complete. The slot then reads the card back by
 * itself, and sd_get_status() has the result. A write that gets no
 * data for 60 s fails. Only one thread may make the write calls.
 */

/*
 * With offset 0, begin a write of size bytes. With any other offset,
 * check that the write in progress is of size bytes and continues at
 * offset. An error leaves a write in progress as it was.
 *
 * Returns 0, or:
 * -EINVAL if size is 0, or no write of size bytes continues at offset
 * -EALREADY if a job has the slot, try again when the state is SD_IDLE
 * -EPERM if the host is not off
 * -EBUSY if a host power operation is in progress or another borrower
 *        has locked out host power, try again
 * -ENODEV if sd_slot_init() failed
 */
int sd_write_begin(uint64_t size, uint64_t offset);

/*
 * Write the next len bytes of the image. Sleeps while the card is
 * busy.
 *
 * Returns 0, or:
 * -ETIMEDOUT if the data was not written within 5 s, cancel the write
 * -EIO if the write failed, use sd_get_status() to query the reason
 * -EFBIG if the image has fewer than len bytes left, none is written
 */
int sd_write_data(const uint8_t *data, size_t len);

/*
 * Cancel the write in progress, if any. sd_write_data() then fails,
 * and the next write cannot begin until this one has ended
 * (-EALREADY). The card may hold none, some or all of the image. A
 * write that has all of its data is not cancelled.
 */
void sd_write_cancel(void);

/* Call it from any thread, but not before sd_slot_init() */
void sd_get_status(struct sd_status *st);

/*
 * Read len bytes of the card, from byte offset on, into data: what the
 * hexdump shell command shows. A job of the slot's thread reads them,
 * and the caller sleeps until that job is over, for 30 s at most. Not
 * before sd_slot_init().
 *
 * Returns 0, or a negative errno with *error set to a text for the
 * user:
 * -EALREADY, -EPERM, -EBUSY, -ENODEV as sd_write_begin()
 * -EINVAL if len is 0
 * -ERANGE if the card does not have all of these bytes
 * -ETIMEDOUT if the job still runs: data is left alone from then on.
 *            A slot whose power did not come up gives the same number,
 *            and a job that finds the slot's mux held gives -EBUSY as a
 *            refused start does: *error tells them apart
 * or what the job failed with, as sd_get_status() has it
 */
int sd_peek(uint64_t offset, uint8_t *data, size_t len, const char **error);

/*
 * Write the len bytes of data to the card, from byte offset on: what
 * "hexdump write" does. A job of the slot's thread reads each sector
 * that has some of them twice, changes it, writes it and reads it back,
 * and the caller sleeps until that job is over, as for sd_peek(). Only
 * these bytes change. They may lie in several sectors, which are
 * written one after the other: a job that fails has written none, some
 * or all of them.
 *
 * Returns 0 once the card has read back right, or a negative errno
 * with *error set, as sd_peek(). After -ETIMEDOUT the job writes no
 * further sector.
 */
int sd_poke(uint64_t offset, const uint8_t *data, size_t len, const char **error);
#else
static inline int sd_slot_init(void) { return 0; }
/* So that hexdump.c builds without the writer: it then has no "sd" */
static inline int sd_peek(uint64_t offset, uint8_t *data, size_t len,
			  const char **error) { *error = "not built"; return -ENODEV; }
static inline int sd_poke(uint64_t offset, const uint8_t *data, size_t len,
			  const char **error) { *error = "not built"; return -ENODEV; }
#endif

#endif
