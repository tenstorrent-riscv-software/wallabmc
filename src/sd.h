/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __SD_H__
#define __SD_H__

#include <stdbool.h>
#include <stdint.h>
#include <zephyr/sys/util.h>

enum sd_state {
	SD_IDLE, SD_STARTING, SD_WRITING, SD_VERIFYING, SD_HOLDING
};

/* The slot and its latest job, whoever started that */
struct sd_status {
	const char *name;	/* slot label */
	enum sd_state state;
	const char *state_name;	/* "idle", "starting", "writing", ... */
	bool stalled;		/* a job runs and has not moved for 15 s */
	int result;		/* last job: 1 none yet or still running, 0 ok, -errno */
	const char *error;	/* static text when result < 0, else NULL */
	uint64_t size;		/* image bytes of the job, 0 for a probe */
	uint64_t done;		/* bytes written (writing) or read back (verifying) */
	uint64_t card_size;	/* bytes, as the job found it */
	uint32_t crc32;		/* IEEE CRC-32 of the image, once the card has it */
	int card_detect;	/* as the job read it: 1 present, 0 absent;
				 * -ENODATA not wired, or the job did not get
				 * that far
				 */
	bool boot_sig;		/* the last probe found 55 AA at the end of sector 0 */
	bool hold;		/* the job is, or was, a hold */
	bool verify;		/* the job is, or was, a write that is read back */
};

/*
 * The receive window of a connection that brings an image. What the
 * sender has sent and the card has not taken yet waits in the receive
 * buffer pool that all connections share, and a sender is faster than
 * the BMC writes. So such a connection gets a third of the pool, which
 * is what the stack picks when it is left to choose, in place of the
 * project's larger window. With that one a waiting image left the pool
 * so short on a NUCLEO-F756ZG that the Ethernet driver had to wait for
 * buffers, and the MAC dropped the frames that came meanwhile, those of
 * other connections among them: one ping in ten. Never less than a full
 * frame's worth, though: a sender waits for a window that is smaller
 * than a segment to grow.
 */
#ifdef CONFIG_NET_BUF_FIXED_DATA_SIZE
#define SD_RX_POOL	(CONFIG_NET_BUF_RX_COUNT * CONFIG_NET_BUF_DATA_SIZE)
#else
#define SD_RX_POOL	CONFIG_NET_PKT_BUF_RX_DATA_POOL_SIZE
#endif
#define SD_RCVBUF	CLAMP(SD_RX_POOL / 3, 1500, UINT16_MAX)

#ifdef CONFIG_APP_SD
int sd_slot_init(void);
/*
 * Start a write of size bytes, which the caller then brings with
 * sd_write_data(). Returns at once: -EALREADY a job is running, -EBUSY a
 * host power operation is in progress, -EPERM the host is not off,
 * -EINVAL size is 0, -ENODEV sd_slot_init() failed. Card errors come
 * later, from sd_write_data() and in sd_get_status().
 */
int sd_write_start(uint64_t size, bool verify);
/*
 * The next len bytes of the image, from the thread that started the
 * write. Sleeps while the card is busy with what it has, for five
 * seconds at most. Returns 0 when more is wanted and 1 when that was the
 * end of the image and the card has all of it: the job is then reading
 * it back, or over. -EINPROGRESS: that was the end of the image, and the
 * card has not finished with it in time; the job goes on, and
 * sd_get_status() says how it ends. Otherwise the write has failed or
 * failed to take the data: -EIO the job has ended, and sd_get_status()
 * says with what, -ETIMEDOUT the card did not make room in time,
 * -EMSGSIZE these are more bytes than the image has left, and none of
 * them was taken, -EPIPE no write is there to take them.
 */
int sd_write_data(const uint8_t *data, size_t len);
/*
 * No more data comes: a write that has not had all of its image ends
 * with "upload ended early". The caller says so whenever it stops short,
 * and may do when it does not.
 */
void sd_write_end(void);
/*
 * Where the write that takes data stands, for a sender that brings the
 * image in more than one go: its size, and the offset of the next byte
 * that it takes. -EPIPE: no write takes data.
 */
int sd_write_next(uint64_t *size, uint64_t *offset);
/*
 * Start a job that initialises the card and reads sector 0, and writes
 * nothing. Returns at once as sd_write_start() does, -EINVAL apart.
 */
int sd_probe_start(void);
/*
 * Start a job that powers the slot and takes its mux for seconds (1 to
 * 600) and leaves the card alone, for a meter or a scope. Card detect in
 * sd_get_status() is read again every second meanwhile. Returns at once
 * as sd_probe_start() does, and -EINVAL for other seconds.
 */
int sd_hold_start(unsigned int seconds);
void sd_abort(void);
void sd_get_status(struct sd_status *st);	/* lock-free */
#else
static inline int sd_slot_init(void) { return 0; }
#endif

#endif
