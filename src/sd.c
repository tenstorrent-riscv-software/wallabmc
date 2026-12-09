/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Write a raw image to the SD card of a wallabmc,sd-slot node.
 *
 * The host owns the slot. The BMC borrows it for one job at a time and
 * only while the host is off: it locks out host power on, powers the
 * slot if it runs from host rails, points the board's mux at the MCU,
 * does the job and gives everything back.
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_sd, LOG_LEVEL_INF);

#include <zephyr/drivers/gpio.h>
#include <zephyr/shell/shell.h>
#include <zephyr/storage/disk_access.h>
#include <zephyr/sys/util.h>
#include <errno.h>

#include "main.h"
#include "power.h"
#include "sd.h"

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

#define SD_MAX_SELECT	4
#define SD_SECTOR	512
#define SD_POWER_UP_MS	50	/* rail good to card detect; not yet measured */

/* One wallabmc,sd-slot node */
struct sd_slot {
	/* From the devicetree */
	const char *name;
	const char *disk;
	struct gpio_dt_spec enable;		/* port NULL without the line */
	struct gpio_dt_spec card_detect;	/* likewise */
	struct gpio_dt_spec select[SD_MAX_SELECT];
	uint8_t nselect;
	uint8_t select_mcu;
	int8_t select_idle;			/* -1 leaves the lines as inputs */
	uint8_t nrails;
	/* Host rails the slot is powered from, in power-on order */
	const struct power_rail *const *rails;

	bool ready;		/* sd_slot_init() succeeded */
	/* What sd_slot_open() did, for sd_slot_close() to undo */
	bool powered;
	bool card_up;
	/* What sd_slot_open() found */
	uint32_t card_sectors;
};

#define SD_GPIO_OR(node, prop)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, prop),				\
		    (GPIO_DT_SPEC_GET(DT_PHANDLE(node, prop), gpios)), ({ 0 }))
#define SD_SELECT(node, prop, idx)						\
	GPIO_DT_SPEC_GET(DT_PHANDLE_BY_IDX(node, prop, idx), gpios),
#define SD_SELECTS(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, select),				\
		    (DT_FOREACH_PROP_ELEM(node, select, SD_SELECT)), ())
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
	BUILD_ASSERT(DT_PROP_LEN_OR(node, select, 0) <= SD_MAX_SELECT,		\
		     "too many select lines");					\
	BUILD_ASSERT(!DT_NODE_HAS_PROP(node, select) ||				\
		     DT_NODE_HAS_PROP(node, select_mcu),			\
		     "select needs select-mcu");

#define SD_SLOT_DEFINE(node)							\
	{									\
		.name = DT_PROP(node, label),					\
		.disk = DT_PROP_OR(DT_PHANDLE(node, disk), disk_name, "SD"),	\
		.enable = SD_GPIO_OR(node, enable),				\
		.card_detect = SD_GPIO_OR(node, card_detect),			\
		.select = { SD_SELECTS(node) },					\
		.nselect = DT_PROP_LEN_OR(node, select, 0),			\
		.select_mcu = DT_PROP_OR(node, select_mcu, 0),			\
		.select_idle = DT_PROP_OR(node, select_idle, -1),		\
		.nrails = DT_PROP_LEN_OR(node, power_on_sequence, 0),		\
		.rails = COND_CODE_1(DT_NODE_HAS_PROP(node, power_on_sequence),	\
				     (SD_RAILS(node)), (NULL)),			\
	},

DT_FOREACH_STATUS_OKAY(wallabmc_sd_slot, SD_SLOT_CHECK)
DT_FOREACH_STATUS_OKAY(wallabmc_sd_slot, SD_RAILS_DEFINE)

static struct sd_slot sd_slots[] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_sd_slot, SD_SLOT_DEFINE)
};

#define NSD DT_NUM_INST_STATUS_OKAY(wallabmc_sd_slot)

/* sd.h and the sd command name no slot, and host power has one borrower */
BUILD_ASSERT(NSD == 1, "one wallabmc,sd-slot only");

/*
 * Point the mux at the MCU (value = select_mcu) or back to its idle
 * source; a negative value leaves the lines as inputs.
 */
static void sd_select(struct sd_slot *slot, int value)
{
	for (int i = 0; i < slot->nselect; i++) {
		gpio_flags_t flags = GPIO_INPUT;

		if (value >= 0) {
			flags = (value >> i) & 1 ? GPIO_OUTPUT_ACTIVE :
						   GPIO_OUTPUT_INACTIVE;
		}
		gpio_pin_configure_dt(&slot->select[i], flags);
	}
}

/*
 * Disconnect the mux while its select lines change: they change one at
 * a time, and a connected mux would split the bus meanwhile. No result
 * is checked: the binding wants these lines on pins of the MCU.
 */
static void sd_mux(struct sd_slot *slot, int value)
{
	if (slot->enable.port != NULL) {
		gpio_pin_set_dt(&slot->enable, 0);
	}
	sd_select(slot, value);
	if (slot->enable.port != NULL) {
		gpio_pin_set_dt(&slot->enable, 1);
	}
	k_msleep(1);
}

/*
 * Take the slot from the host: power it, point the mux at the MCU,
 * initialise the card and read its size. The caller has locked out host
 * power on.
 *
 * Returns 0, or a negative errno with *error set. Either way
 * sd_slot_close() undoes what was done.
 */
static int sd_slot_open(struct sd_slot *slot, const char **error)
{
	uint32_t val;
	int ret;

	if (slot->nrails > 0) {
		ret = power_hold_rails(slot->rails, slot->nrails);
		if (ret < 0) {
			*error = "slot power failed";
			return ret;
		}
		slot->powered = true;
		/* Let the card's supply and the pull-up of card detect settle */
		k_msleep(SD_POWER_UP_MS);
	}

	if (slot->card_detect.port != NULL &&
	    gpio_pin_get_dt(&slot->card_detect) == 0) {
		*error = "no card";
		return -ENODEV;
	}

	sd_mux(slot, slot->select_mcu);

	slot->card_up = true;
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

		disk_access_ioctl(slot->disk, DISK_IOCTL_CTRL_DEINIT, &force);
		slot->card_up = false;
	}

	sd_mux(slot, slot->select_idle);

	if (slot->powered) {
		ret = power_hold_rails(NULL, 0);
		slot->powered = false;
	}

	return ret;
}

int sd_slot_init(void)
{
	int ret = 0;

	for (size_t i = 0; i < NSD; i++) {
		struct sd_slot *slot = &sd_slots[i];
		bool ready = (slot->enable.port == NULL || gpio_is_ready_dt(&slot->enable)) &&
			     (slot->card_detect.port == NULL ||
			      gpio_is_ready_dt(&slot->card_detect));

		for (int n = 0; n < slot->nselect; n++) {
			ready = ready && gpio_is_ready_dt(&slot->select[n]);
		}
		if (!ready) {
			LOG_ERR("%s: SD GPIO devices not ready", slot->name);
			ret = -ENODEV;
			continue;
		}

		if (slot->card_detect.port != NULL) {
			gpio_pin_configure_dt(&slot->card_detect, GPIO_INPUT);
		}

		/*
		 * The slot is the host's until a job takes it. This needs no
		 * sd_mux(): the board's hogs have set this state already, so
		 * nothing changes on the bus. The card is not touched.
		 */
		sd_select(slot, slot->select_idle);
		if (slot->enable.port != NULL) {
			gpio_pin_configure_dt(&slot->enable, GPIO_OUTPUT_ACTIVE);
		}

		slot->ready = true;
	}

	return ret;
}

static const char *sd_start_error(int err)
{
	switch (err) {
	case -EPERM:
		return "host is not off";
	case -EBUSY:
		return "host power operation in progress";
	default:
		return "SD slot not initialised";
	}
}

/*
 * Runs on the shell's own thread: it waits for the slot's power and for
 * the card, and a card that stops answering keeps it for as long.
 */
static int cmd_sd_probe(const struct shell *sh, size_t argc, char **argv)
{
	struct sd_slot *slot = &sd_slots[0];
	const char *error = NULL;
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	/* The lockout has one holder, so it also keeps a second probe out */
	rc = slot->ready ? host_power_lockout(true) : -ENODEV;
	if (rc < 0) {
		shell_error(sh, "sd probe failed: %s (err=%d)",
			    sd_start_error(rc), rc);
		return rc;
	}

	rc = sd_slot_open(slot, &error);
	/*
	 * A rail that could not be taken down is reported in place of
	 * the probe's own result: host power on and the next probe are
	 * refused until a power off succeeds.
	 */
	if (sd_slot_close(slot) < 0) {
		rc = -EIO;
		error = "slot power not released";
	}
	host_power_lockout(false);
	if (rc < 0) {
		shell_error(sh, "sd probe failed: %s (err=%d)", error, rc);
		return rc;
	}

	shell_print(sh, "card: %u sectors (%u MiB)", slot->card_sectors,
		    slot->card_sectors / 2048);

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_sd_cmds,
	SHELL_CMD(probe,  NULL, "Initialise the card and print its size.",
		  cmd_sd_probe),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(sd, &sub_sd_cmds, "SD card commands", NULL);
