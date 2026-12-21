/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * An I2C bus for tests on qemu, which has none. On it are a model of the
 * identity EEPROM of the Atlantis boards, an M24M01, and a device that
 * only answers at 0x49, where those boards have a temperature sensor.
 * Zephyr's own AT24 driver and its "i2c" and "eeprom" shell commands run
 * on top of it, see boards/qemu_cortex_m3.md.
 *
 * The model does what the part does on the bus: two addresses for the two
 * halves of 128 KiB, two address bytes, page writes that roll over inside
 * a page of 256 bytes, and no answer during the write cycle that follows a
 * write. Its content survives "bmc reboot". "fakei2c" in the shell gives
 * the bus or the part a fault that a board can have.
 */
#define DT_DRV_COMPAT wallabmc_fake_i2c

#include <zephyr/device.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/kernel.h>
#include <zephyr/shell/shell.h>
#include <zephyr/sys/util.h>
#include <errno.h>
#include <string.h>

#define EE_ADDR		0x56	/* the lower half; the upper half is one above */
#define TMP_ADDR	0x49
#define EE_SIZE		(128 * 1024)
#define EE_PAGE		256
#define EE_PAGES	(EE_SIZE / EE_PAGE)
/*
 * The part's write cycle: 5 ms at most. The AT24 driver waits that long for
 * it, which on this board's tick of 10 ms comes to about 20 ms: only a cycle
 * above that outlasts the driver here.
 */
#define EE_WRITE_MS	4
#define EE_MAGIC	0x4d32344dU

/*
 * qemu_cortex_m3 has 64 KiB of RAM, so the 128 KiB are kept as one value
 * for each page, and a few pages that hold more than one value. That is
 * enough for a part that is blank or filled but for an identity and the
 * cells of a test. A write that needs one page more is not acknowledged.
 */
#define EE_SLOTS	8

static __noinit struct {
	uint32_t magic;
	uint8_t fill[EE_PAGES];
	int8_t slot[EE_PAGES];	/* of a page with more than one value, or -1 */
	uint8_t data[EE_SLOTS][EE_PAGE];
	bool used[EE_SLOTS];
} ee;

enum {
	F_ABSENT,	/* the EEPROM does not answer */
	F_NOHIGH,	/* nothing at the upper address: a 512 Kbit part */
	F_WP,		/* write control high: data bytes are not acknowledged */
	F_ALIAS,	/* a write ignores the top bit of its address */
	F_NOTMP,	/* nothing at 0x49 */
	F_COUNT,
};

static const char *const fault_names[F_COUNT] = {
	"absent", "nohigh", "wp", "alias", "notmp",
};

static struct {
	uint32_t faults;
	uint16_t ee_addr;	/* where the part answers: its two straps */
	uint16_t write_ms;
	uint16_t dead_ms;	/* a bus held low: every transfer fails after this */
	uint16_t flaky;		/* one read in this many has a wrong bit */
	uint16_t reads;
	uint32_t writes;	/* that the part took since "ok" */
	uint32_t counter;	/* the part's address counter */
	int64_t busy_until;
	uint8_t tmp_ptr;
} bus = {
	.ee_addr = EE_ADDR,
	.write_ms = EE_WRITE_MS,
};

static void ee_blank(void)
{
	memset(&ee, 0, sizeof(ee));
	memset(ee.fill, 0xff, sizeof(ee.fill));
	memset(ee.slot, -1, sizeof(ee.slot));
	ee.magic = EE_MAGIC;
}

static uint8_t ee_get(uint32_t off)
{
	int8_t s = ee.slot[off / EE_PAGE];

	return s < 0 ? ee.fill[off / EE_PAGE] : ee.data[s][off % EE_PAGE];
}

/* A page write: bytes past the end of the page go to its start */
static int ee_put(uint32_t off, const uint8_t *p, size_t n)
{
	uint32_t page = off / EE_PAGE;
	int8_t s = ee.slot[page];
	size_t i;

	if (s < 0) {
		for (i = 0; i < n && p[i] == ee.fill[page]; i++) {
		}
		if (i == n) {
			return 0;
		}
		for (s = 0; s < EE_SLOTS && ee.used[s]; s++) {
		}
		if (s == EE_SLOTS) {
			return -EIO;
		}
		ee.used[s] = true;
		ee.slot[page] = s;
		memset(ee.data[s], ee.fill[page], EE_PAGE);
	}

	for (i = 0; i < n; i++) {
		ee.data[s][(off + i) % EE_PAGE] = p[i];
	}

	for (i = 1; i < EE_PAGE && ee.data[s][i] == ee.data[s][0]; i++) {
	}
	if (i == EE_PAGE) {
		ee.fill[page] = ee.data[s][0];
		ee.slot[page] = -1;
		ee.used[s] = false;
	}

	return 0;
}

static int ee_transfer(struct i2c_msg *msgs, uint8_t num, uint32_t a16)
{
	if (k_uptime_get() < bus.busy_until) {
		return -EIO;
	}

	for (; num > 0; num--, msgs++) {
		if (msgs->flags & I2C_MSG_READ) {
			bus.counter = (bus.counter & 0xffff) | a16;
			for (size_t i = 0; i < msgs->len; i++) {
				msgs->buf[i] = ee_get(bus.counter);
				bus.counter = (bus.counter + 1) % EE_SIZE;
			}
			if (bus.flaky > 0 && msgs->len > 0 && ++bus.reads % bus.flaky == 0) {
				msgs->buf[0] ^= 1;
			}
			continue;
		}

		/* Two address bytes, then data. Fewer change nothing. */
		if (msgs->len < 2) {
			continue;
		}
		bus.counter = a16 | msgs->buf[0] << 8 | msgs->buf[1];
		if (msgs->len == 2) {
			continue;
		}
		if (bus.faults & BIT(F_WP)) {
			return -EIO;
		}
		if (!(msgs->flags & I2C_MSG_STOP)) {
			continue;	/* no Stop behind the data: nothing is written */
		}
		if (ee_put(bus.faults & BIT(F_ALIAS) ? bus.counter & 0xffff : bus.counter,
			   &msgs->buf[2], msgs->len - 2) < 0) {
			return -EIO;
		}
		bus.counter = ROUND_DOWN(bus.counter, EE_PAGE) +
			      (bus.counter + msgs->len - 2) % EE_PAGE;
		bus.busy_until = k_uptime_get() + bus.write_ms;
		bus.writes++;
	}

	return 0;
}

/* The sensor's stand-in: only its identity, at register 0x0f */
static int tmp_transfer(struct i2c_msg *msgs, uint8_t num)
{
	static const uint8_t id[] = { 0x01, 0x17 };

	for (; num > 0; num--, msgs++) {
		if (msgs->flags & I2C_MSG_READ) {
			memset(msgs->buf, 0, msgs->len);
			if (bus.tmp_ptr == 0x0f) {
				memcpy(msgs->buf, id, MIN(msgs->len, sizeof(id)));
			}
		} else if (msgs->len > 0) {
			bus.tmp_ptr = msgs->buf[0];
		}
	}

	return 0;
}

static int fake_transfer(const struct device *dev, struct i2c_msg *msgs, uint8_t num,
			 uint16_t addr)
{
	if (bus.dead_ms > 0) {
		k_msleep(bus.dead_ms);
		return -EIO;
	}

	if (addr == TMP_ADDR && !(bus.faults & BIT(F_NOTMP))) {
		return tmp_transfer(msgs, num);
	}

	if (bus.faults & BIT(F_ABSENT)) {
		return -EIO;
	}
	if (addr == bus.ee_addr) {
		return ee_transfer(msgs, num, 0);
	}
	if (addr == bus.ee_addr + 1 && !(bus.faults & BIT(F_NOHIGH))) {
		return ee_transfer(msgs, num, 0x10000);
	}

	return -EIO;
}

/* "i2c speed" of the shell: a rate is nothing to a bus without wires */
static int fake_configure(const struct device *dev, uint32_t config)
{
	return 0;
}

static DEVICE_API(i2c, fake_api) = {
	.configure = fake_configure,
	.transfer = fake_transfer,
};

static int fake_init(const struct device *dev)
{
	if (ee.magic != EE_MAGIC) {
		ee_blank();
	}

	return 0;
}

I2C_DEVICE_DT_INST_DEFINE(0, fake_init, NULL, NULL, NULL, POST_KERNEL,
			  CONFIG_I2C_INIT_PRIORITY, &fake_api);

static int cmd_fakei2c(const struct shell *sh, size_t argc, char **argv)
{
	int err = 0;
	unsigned long arg = argc > 2 ? shell_strtoul(argv[2], 0, &err) : 0;

	if (err != 0 || arg > UINT16_MAX) {
		shell_error(sh, "not a number of 16 bits");
		return -EINVAL;
	}

	if (argc == 1) {
		int pages = 0;

		for (int i = 0; i < EE_PAGES; i++) {
			pages += ee.slot[i] >= 0 || ee.fill[i] != 0xff;
		}
		shell_fprintf(sh, SHELL_NORMAL, "faults:");
		for (int i = 0; i < F_COUNT; i++) {
			if (bus.faults & BIT(i)) {
				shell_fprintf(sh, SHELL_NORMAL, " %s", fault_names[i]);
			}
		}
		shell_print(sh, " at 0x%02x write %u dead %u flaky %u: %u writes, "
			    "%d pages not blank", bus.ee_addr, bus.write_ms, bus.dead_ms,
			    bus.flaky, bus.writes, pages);
		return 0;
	}

	for (int i = 0; i < F_COUNT; i++) {
		if (strcmp(argv[1], fault_names[i]) == 0) {
			bus.faults |= BIT(i);
			return 0;
		}
	}

	if (strcmp(argv[1], "ok") == 0) {
		bus.faults = 0;
		bus.ee_addr = EE_ADDR;
		bus.write_ms = EE_WRITE_MS;
		bus.dead_ms = 0;
		bus.flaky = 0;
		bus.reads = 0;
		bus.writes = 0;
		bus.busy_until = 0;
	} else if (strcmp(argv[1], "blank") == 0) {
		ee_blank();
	} else if (argc < 3) {
		shell_error(sh, "unknown fault, or a number is missing");
		return -EINVAL;
	} else if (strcmp(argv[1], "at") == 0) {
		bus.ee_addr = arg;
	} else if (strcmp(argv[1], "write") == 0) {
		bus.write_ms = arg;
	} else if (strcmp(argv[1], "dead") == 0) {
		bus.dead_ms = arg;
	} else if (strcmp(argv[1], "flaky") == 0) {
		bus.flaky = arg;
	} else {
		shell_error(sh, "unknown fault");
		return -EINVAL;
	}

	return 0;
}

SHELL_CMD_ARG_REGISTER(fakei2c, NULL,
		       "Test: a fault for the I2C bus or its EEPROM\n"
		       "ok | blank | absent | nohigh | wp | alias | notmp |\n"
		       "at <address> | write <ms> | dead <ms> | flaky <n>",
		       cmd_fakei2c, 1, 2);
