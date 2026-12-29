/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_host_ctrl_i2c, LOG_LEVEL_INF);

#include <zephyr/kernel.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/drivers/gpio.h>

#include "host_ctrl_i2c.h"
#include "power.h"
#include "workq.h"

#if DT_NODE_EXISTS(DT_NODELABEL(host_i2c))
#define HOST_I2C_NODE DT_NODELABEL(host_i2c)
#elif DT_NODE_EXISTS(DT_ALIAS(host_i2c))
#define HOST_I2C_NODE DT_ALIAS(host_i2c)
#else
#error "No 'host_i2c' dt node"
#endif

#if DT_NODE_EXISTS(DT_NODELABEL(host_ctrl_i2c))
#define HOST_CTRL_I2C_NODE DT_NODELABEL(host_ctrl_i2c)
#else
#error "No 'host_ctrl_i2c' dt node"
#endif

/* Bus */
static const struct device *host_i2c = DEVICE_DT_GET(HOST_I2C_NODE);

/* host-ctrl-i2c device */
static const struct i2c_dt_spec host_ctrl_i2c = I2C_DT_SPEC_GET(HOST_CTRL_I2C_NODE);

/* host-alert-gpios from the host-ctrl-i2c device, if it exists */
static const struct gpio_dt_spec host_alert_gpio = GPIO_DT_SPEC_GET_OR(HOST_CTRL_I2C_NODE, host_alert_gpios, { 0 });
static bool use_host_alert_gpio;

/*
 * Begin all commands (i2c write-then-read transaction) with a protocol byte.
 *
 * ChromeOS EC protocol I2C transport initiates its transactions with 0xda so
 * that could also be provided by wallabmc, for example.
 */
#define PROTOCOL_WBMC_HOST_CTRL_BYTE	0x77

#define HOST_CTRL_RSP_ERROR		0xf0
#define HOST_CTRL_RSP_SUCCESS		0xf1
#define HOST_CTRL_RSP_FAILED		0xf2
#define HOST_CTRL_RSP_INPROGRESS	0xf3

/* host_ctrl_cmd_select states that aren't commands */
#define HOST_CTRL_CMD_NONE		0xff
#define HOST_CTRL_CMD_ERR		0xfe
#define HOST_CTRL_CMD_FINISHED		0xf0 /* Sentinel value (not on the wire) */

#define HOST_CTRL_CMD_HELLO		1

#define HOST_CTRL_CMD_STATUS		2

#define HOST_CTRL_CMD_NOTIFY		3 /* BMC to host notification status */
#define   NOTIFY_SHUTDOWN		0x01 /* BMC asks for graceful poweroff */
#define   NOTIFY_REBOOT			0x02 /* BMC asks for graceful reboot */

#define HOST_CTRL_CMD_POWER		4 /* Host to BMC power control */
#define   POWER_OFF			1 /* Host asks for power off */
#define   POWER_CYCLE			2 /* Host asks for power cycle */

#define HOST_CTRL_CMD_DATA_LEN_MAX	1

static uint8_t i2c_write_byte_num;
static uint8_t i2c_read_byte_num;
static bool host_ctrl_read_phase;
static uint8_t host_ctrl_cmd_seq;
static uint8_t host_ctrl_cmd_select = HOST_CTRL_CMD_NONE;
static uint8_t host_ctrl_cmd_data[HOST_CTRL_CMD_DATA_LEN_MAX];

static uint8_t host_ctrl_last_cmd_seq;
static atomic_t host_ctrl_last_cmd_status;

static struct k_spinlock host_notify_lock;
static uint8_t host_notify = 0;

/*
 * Set and clear notification bits, then drive the alert GPIO from what
 * remains, asserted while any bit is pending. Doing both under one lock
 * means the line can never be left asserted with nothing pending, or
 * released with something pending, whatever the interleaving of the
 * I2C ISR and requests from threads.
 */
static uint8_t host_notify_get_update(uint8_t set_bits, uint8_t clear_bits)
{
	k_spinlock_key_t key;
	uint8_t ret;

	key = k_spin_lock(&host_notify_lock);
	ret = host_notify;
	host_notify |= set_bits;
	host_notify &= ~clear_bits;

	/*
	 * This is called directly from I2C ISR which could deadlock
	 * if the GPIO is driven by I2C. STM32 onboard GPIOs are fine,
	 * but some systems might not be. A workqueue to set the GPIO
	 * would be needed.
	 */
	if (use_host_alert_gpio)
		gpio_pin_set_dt(&host_alert_gpio, host_notify != 0);

	k_spin_unlock(&host_notify_lock, key);

	return ret;
}

static int power_op(uint8_t op)
{
	int ret;

	/*
	 * These wait for any other power operation to finish. A power off can
	 * still fail with -EBUSY while the host rails are held, see
	 * power_hold_rails(), but that shouldn't happen while the host is
	 * running and asking for it.
	 */
	switch (op) {
	case POWER_OFF:
		ret = power_force_off(true);
		break;
	case POWER_CYCLE:
		ret = power_cycle(true);
		break;
	default:
		ret = -EINVAL;
		LOG_ERR("power op %d requested", op);
		break;
	}
	return ret;
}

static atomic_t power_op_val;

static void power_work_fn(struct k_work *work)
{
	int ret;

	ret = power_op(atomic_get(&power_op_val));
	atomic_set(&power_op_val, 0);
	if (atomic_get(&host_ctrl_last_cmd_status) != HOST_CTRL_RSP_INPROGRESS)
		LOG_ERR("state machine error, power_work_fn called with cmd status not inprogress");

	if (ret)
		atomic_set(&host_ctrl_last_cmd_status, HOST_CTRL_RSP_FAILED);
	else
		atomic_set(&host_ctrl_last_cmd_status, HOST_CTRL_RSP_SUCCESS);
}

static K_WORK_DELAYABLE_DEFINE(power_work, power_work_fn);

static int do_power_op(uint8_t val)
{
	/*
	 * Zero marks no operation pending, so a zero op would schedule the
	 * worker without claiming the slot, and its clear could then wipe a
	 * real op that arrived meanwhile. Refuse unknown ops here.
	 */
	if (val != POWER_OFF && val != POWER_CYCLE) {
		LOG_ERR("power op %d requested", val);
		return -EINVAL;
	}

	/* power operations can sleep, so use the blocking work queue */
	if (!atomic_cas(&power_op_val, 0, val)) {
		LOG_ERR("power op %d requested, power op already in progress", val);
		return -EBUSY;
	}

	k_work_schedule_for_queue(&blocking_work_q, &power_work, K_NO_WAIT);

	return 0;
}

static bool host_ctrl_registered;

bool host_ctrl_available(void)
{
	return host_ctrl_registered;
}

/*
 * A request is only useful if the host can see it now. One made while the
 * host is off would be discarded unseen by its HELLO when it next boots,
 * so refuse it and the requester is told. An unknown power state is let
 * through, since a board without a power-good input can't tell.
 */
static int host_ctrl_request_check(void)
{
	if (!host_ctrl_registered)
		return -ENODEV;
	if (host_power_state() == 0)
		return -EHOSTDOWN;
	return 0;
}

/* Request graceful shutdown */
int host_ctrl_request_shutdown(void)
{
	int ret = host_ctrl_request_check();

	if (ret < 0)
		return ret;
	host_notify_get_update(NOTIFY_SHUTDOWN, 0);
	return 0;
}

/* Request graceful reboot */
int host_ctrl_request_reboot(void)
{
	int ret = host_ctrl_request_check();

	if (ret < 0)
		return ret;
	host_notify_get_update(NOTIFY_REBOOT, 0);
	return 0;
}

static void reset_state_machine(struct i2c_target_config *config)
{
	i2c_write_byte_num = 0;
	i2c_read_byte_num = 0;
	host_ctrl_read_phase = false;
	if (host_ctrl_cmd_select != HOST_CTRL_CMD_NONE) {
		if (host_ctrl_cmd_select != HOST_CTRL_CMD_ERR)
			LOG_WRN("target state machine reset with cmd 0x%02x selected", host_ctrl_cmd_select);
		host_ctrl_cmd_select = HOST_CTRL_CMD_NONE;
	}
}

/*
 * @brief Callback which is called when a write request is received from the master.
 * @param config Pointer to the target configuration.
 */
static int target_write_requested_cb(struct i2c_target_config *config)
{
	reset_state_machine(config);

	return 0;
}

/*
 * @brief Callback which is called when a write is received from the master.
 * @param config Pointer to the target configuration.
 * @param val The byte received from the master.
 */
static int target_write_received_cb(struct i2c_target_config *config, uint8_t val)
{
	uint8_t host_cmd_len;
	static uint8_t host_ctrl_cmd_checksum;
	static uint8_t current_checksum;

	if (host_ctrl_cmd_select == HOST_CTRL_CMD_ERR)
		return 0;

	if (host_ctrl_read_phase || i2c_read_byte_num)
		goto error;

	/* The write phase reads incoming data and ensures checksums match. */
	switch (i2c_write_byte_num) {
	case 0:
		if (val != PROTOCOL_WBMC_HOST_CTRL_BYTE)
			goto error;
		current_checksum = 0;
		i2c_write_byte_num++;
		return 0;

	case 1:
		host_ctrl_cmd_checksum = val;
		i2c_write_byte_num++;
		return 0;

	case 2:
		host_ctrl_cmd_seq = val;
		current_checksum ^= val;
		i2c_write_byte_num++;
		return 0;

	case 3:
		if (host_ctrl_cmd_select != HOST_CTRL_CMD_NONE)
			goto error;
		host_ctrl_cmd_select = val;
		current_checksum ^= val;
		i2c_write_byte_num++;
		break;

	case 4 ... 4 + HOST_CTRL_CMD_DATA_LEN_MAX - 1:
		host_ctrl_cmd_data[i2c_write_byte_num - 4] = val;
		current_checksum ^= val;
		i2c_write_byte_num++;
		break;

	default:
		goto error;
	}

	switch(host_ctrl_cmd_select) {
	case HOST_CTRL_CMD_STATUS:
		host_cmd_len = 0;
		break;
	case HOST_CTRL_CMD_HELLO:
	case HOST_CTRL_CMD_NOTIFY:
	case HOST_CTRL_CMD_POWER:
		host_cmd_len = 1;
		break;
	default:
		goto error;
	}

	if (i2c_write_byte_num > 4 + host_cmd_len - 1) {
		if (current_checksum != host_ctrl_cmd_checksum)
			goto error;
		host_ctrl_read_phase = true;
	}

	return 0;

error:
	LOG_ERR("target write 0x%02x at byte %d (read %d) cmd select 0x%02x checksum 0x%02x (current 0x%02x)",
			val, i2c_write_byte_num, i2c_read_byte_num, host_ctrl_cmd_select,
			host_ctrl_cmd_checksum, current_checksum);
	host_ctrl_cmd_select = HOST_CTRL_CMD_ERR;
	return 0;
}

/*
 * @brief Callback which is called when a read request is received from the master.
 * @param config Pointer to the target configuration.
 * @param val Pointer to the byte to be sent to the master.
 */
static int target_read_requested_cb(struct i2c_target_config *config, uint8_t *val)
{
	static uint8_t host_ctrl_read_phase_rsp;
	static bool host_ctrl_read_phase_crc;
	static uint8_t current_checksum;

	if (host_ctrl_cmd_select == HOST_CTRL_CMD_ERR) {
		*val = HOST_CTRL_RSP_ERROR;
		return 0;
	}

	if (!host_ctrl_read_phase)
		goto error;

	if (i2c_read_byte_num == 0) {
		/* Command in progress, STATUS is the only new command permitted */
		if (atomic_get(&host_ctrl_last_cmd_status) == HOST_CTRL_RSP_INPROGRESS &&
		    host_ctrl_cmd_select != HOST_CTRL_CMD_STATUS)
			goto error;

		current_checksum = 0;
		host_ctrl_read_phase_rsp = 0;
		host_ctrl_read_phase_crc = false;
		*val = host_ctrl_cmd_seq;
		goto out;
	}

	if (host_ctrl_read_phase_crc) {
		*val = current_checksum;
		host_ctrl_read_phase_crc = false;
		host_ctrl_cmd_select = HOST_CTRL_CMD_FINISHED;
		goto out;
	}

	if (host_ctrl_read_phase_rsp) {
		*val = host_ctrl_read_phase_rsp;
		host_ctrl_read_phase_rsp = 0;
		host_ctrl_read_phase_crc = true;
		goto out;
	}

	switch (host_ctrl_cmd_select) {
	case HOST_CTRL_CMD_HELLO:
		if (i2c_read_byte_num != 1)
			goto error;
		/* A new boot discards requests made to the previous one */
		host_notify_get_update(0, 0xff);
		/*
		 * The data byte is host flags and the reply is BMC capabilities,
		 * both bitmaps with no bits defined yet: unknown flags are ignored.
		 */
		*val = 0;
		host_ctrl_read_phase_rsp = HOST_CTRL_RSP_SUCCESS;
		/* STATUS command does not report previous HELLO command result */
		break;

	case HOST_CTRL_CMD_STATUS:
		if (i2c_read_byte_num == 1) {
			*val = host_ctrl_last_cmd_seq;
		} else if (i2c_read_byte_num == 2) {
			*val = atomic_get(&host_ctrl_last_cmd_status);
			host_ctrl_read_phase_rsp = HOST_CTRL_RSP_SUCCESS;
		} else {
			goto error;
		}
		/* STATUS command does not report previous STATUS command result */
		break;

	case HOST_CTRL_CMD_NOTIFY:
		if (i2c_read_byte_num != 1)
			goto error;
		/* Write one to clear bit */
		*val = host_notify_get_update(0, host_ctrl_cmd_data[0]);
		host_ctrl_read_phase_rsp = HOST_CTRL_RSP_SUCCESS;
		host_ctrl_last_cmd_seq = host_ctrl_cmd_seq;
		atomic_set(&host_ctrl_last_cmd_status, host_ctrl_read_phase_rsp);
		break;

	case HOST_CTRL_CMD_POWER:
		if (i2c_read_byte_num != 1)
			goto error;
		/* Response code is sent here with no payload, checksum follows */
		if (do_power_op(host_ctrl_cmd_data[0]) == 0)
			*val = HOST_CTRL_RSP_INPROGRESS;
		else
			*val = HOST_CTRL_RSP_FAILED;
		host_ctrl_last_cmd_seq = host_ctrl_cmd_seq;
		atomic_set(&host_ctrl_last_cmd_status, *val);
		host_ctrl_read_phase_crc = true;
		break;

	default:
		goto error;
		break;
	}

out:
	current_checksum ^= *val;
	i2c_read_byte_num++;

	return 0;

error:
	host_ctrl_cmd_select = HOST_CTRL_CMD_ERR;
	*val = HOST_CTRL_RSP_ERROR;

	return 0;
}

/*
 * @brief Callback which is called when a read is processed from the master.
 * @param config Pointer to the target configuration.
 * @param val Pointer to the next byte to be sent to the master.
 */
static int target_read_processed_cb(struct i2c_target_config *config, uint8_t *val)
{
	return target_read_requested_cb(config, val);
}

/*
 * @brief Callback which is called when the master sends a stop condition.
 * @param config Pointer to the target configuration.
 */
static int target_stop_cb(struct i2c_target_config *config)
{
	if (host_ctrl_cmd_select == HOST_CTRL_CMD_FINISHED)
		host_ctrl_cmd_select = HOST_CTRL_CMD_NONE; /* Reset cmd for next request */
	reset_state_machine(config);

	return 0;
}

static struct i2c_target_callbacks target_callbacks = {
	.write_requested = target_write_requested_cb,
	.write_received = target_write_received_cb,
	.read_requested = target_read_requested_cb,
	.read_processed = target_read_processed_cb,
	.stop = target_stop_cb,
};

int host_ctrl_i2c_init(void)
{
	static struct i2c_target_config target_cfg;
	int ret;

	if (!device_is_ready(host_i2c)) {
		LOG_WRN("No host I2C bus");
		return -ENODEV;
	}

	if (!i2c_is_ready_dt(&host_ctrl_i2c)) {
		LOG_ERR("I2C host-ctrl-i2c target not ready");
		return -ENODEV;
	}

	if (host_alert_gpio.port != NULL) {
		if (!gpio_is_ready_dt(&host_alert_gpio)) {
			LOG_ERR("Host alert GPIO not ready, not using");
		} else {
			ret = gpio_pin_configure_dt(&host_alert_gpio, GPIO_OUTPUT_INACTIVE);
			if (ret < 0) {
				LOG_ERR("Host alert GPIO configure failed %d, not using", ret);
			} else {
				LOG_INF("Host control I2C using GPIO alert");
				use_host_alert_gpio = true;
			}
		}
	}

	target_cfg.address = host_ctrl_i2c.addr;
	target_cfg.callbacks = &target_callbacks;

	ret = i2c_target_register(host_i2c, &target_cfg);
	if (ret < 0) {
		LOG_ERR("Failed to register host control i2c target %d", ret);
		return ret;
	}
	host_ctrl_registered = true;
	LOG_INF("Host control I2C target registered");

	return 0;
}
