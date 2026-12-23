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

static uint8_t host_ctrl_fn_select = 0;

static uint8_t host_notify = 0;
static struct k_spinlock host_notify_lock;

#define HOST_CTRL_FN_NONE		0
#define HOST_CTRL_FN_FINISHED		1

#define HOST_CTRL_FN_NOTIFY		2 /* BMC to host notification status */
#define   NOTIFY_SHUTDOWN		0x01 /* BMC asks for graceful poweroff */
#define   NOTIFY_REBOOT			0x02 /* BMC asks for graceful reboot */

#define HOST_CTRL_FN_POWER		3 /* Host to BMC power control */
#define   POWER_OFF			1 /* Host asks for power off */
#define   POWER_CYCLE			2 /* Host asks for power cycle */


/*
 * Set and clear notification bits, then drive the alert GPIO from what
 * remains, asserted while any bit is pending. Doing both under one lock
 * means the line can never be left asserted with nothing pending, or
 * released with something pending, whatever the interleaving of the
 * I2C ISR and requests from threads.
 */
static void host_notify_update(uint8_t set_bits, uint8_t clear_bits)
{
	k_spinlock_key_t key;

	key = k_spin_lock(&host_notify_lock);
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
}

static uint8_t host_notify_get(void)
{
	k_spinlock_key_t key;
	uint8_t ret;

	key = k_spin_lock(&host_notify_lock);
	ret = host_notify;
	k_spin_unlock(&host_notify_lock, key);

	return ret;
}

/*
 * @brief Callback which is called when a write request is received from the master.
 * @param config Pointer to the target configuration.
 */
static int target_write_requested_cb(struct i2c_target_config *config)
{
	if (host_ctrl_fn_select != HOST_CTRL_FN_NONE) {
		LOG_WRN("target write with stale fn %d selected", host_ctrl_fn_select);
		host_ctrl_fn_select = HOST_CTRL_FN_NONE;
	}
	return 0;
}

static void power_op(uint8_t op)
{
	/*
	 * These can fail with -EBUSY if power rails are locked, but that should not
	 * happen while the host is on, so since these are driven by the host,
	 * effectively they should not fail.
	 */
	switch (op) {
	case POWER_OFF:
		power_force_off(true);
		break;
	case POWER_CYCLE:
		power_cycle(true);
		break;
	default:
		LOG_ERR("power op %d requested", op);
		break;
	}
}

static atomic_t power_op_val;

static void power_work_fn(struct k_work *work)
{
	power_op(atomic_get(&power_op_val));
	atomic_set(&power_op_val, 0);
}

static K_WORK_DELAYABLE_DEFINE(power_work, power_work_fn);

static void do_power_op(uint8_t val)
{
	/*
	 * Zero marks no operation pending, so a zero op would schedule the
	 * worker without claiming the slot, and its clear could then wipe a
	 * real op that arrived meanwhile. Refuse unknown ops here.
	 */
	if (val != POWER_OFF && val != POWER_CYCLE) {
		LOG_ERR("power op %d requested", val);
		return;
	}

	/* power operations can sleep, so use the blocking work queue */
	if (atomic_cas(&power_op_val, 0, val))
		k_work_schedule_for_queue(&blocking_work_q, &power_work, K_NO_WAIT);
}

/*
 * @brief Callback which is called when a write is received from the master.
 * @param config Pointer to the target configuration.
 * @param val The byte received from the master.
 */
static int target_write_received_cb(struct i2c_target_config *config, uint8_t val)
{
	if (host_ctrl_fn_select == HOST_CTRL_FN_NONE) {
		if (val == 0) {
			LOG_ERR("target write received zero with no function");
			return 0;
		}
		host_ctrl_fn_select = val;
		return 0;
	}
	switch (host_ctrl_fn_select) {
	case HOST_CTRL_FN_NOTIFY:
		/* Write one to clear */
		host_notify_update(0, val);
		break;
	case HOST_CTRL_FN_POWER:
		do_power_op(val);
		break;
	default:
		LOG_ERR("target write received %d with fn %d selected", val, host_ctrl_fn_select);
		break;
	}
	host_ctrl_fn_select = HOST_CTRL_FN_FINISHED;

	return 0;
}

/*
 * @brief Callback which is called when a read request is received from the master.
 * @param config Pointer to the target configuration.
 * @param val Pointer to the byte to be sent to the master.
 */
static int target_read_requested_cb(struct i2c_target_config *config, uint8_t *val)
{
	switch (host_ctrl_fn_select) {
	case HOST_CTRL_FN_NOTIFY:
		*val = host_notify_get();
		break;
	default:
		LOG_ERR("target read requested with fn %d selected", host_ctrl_fn_select);
		*val = 0;
		break;
	}
	host_ctrl_fn_select = HOST_CTRL_FN_FINISHED;

	return 0;
}

/* Request graceful shutdown */
int host_ctrl_request_shutdown(void)
{
	host_notify_update(NOTIFY_SHUTDOWN, 0);
	return 0;
}

/* Request graceful reboot */
int host_ctrl_request_reboot(void)
{
	host_notify_update(NOTIFY_REBOOT, 0);
	return 0;
}

/*
 * @brief Callback which is called when a read is processed from the master.
 * @param config Pointer to the target configuration.
 * @param val Pointer to the next byte to be sent to the master.
 */
static int target_read_processed_cb(struct i2c_target_config *config, uint8_t *val)
{
	/* Nothing requires multi-byte reads yet */
	*val = 0;
	return 0;
}

/*
 * @brief Callback which is called when the master sends a stop condition.
 * @param config Pointer to the target configuration.
 */
static int target_stop_cb(struct i2c_target_config *config)
{
	if (host_ctrl_fn_select == HOST_CTRL_FN_FINISHED)
		host_ctrl_fn_select = HOST_CTRL_FN_NONE; /* Reset fn for next request */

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
			if (ret < 0)
				return ret;
			LOG_INF("Host control I2C using GPIO alert");
			use_host_alert_gpio = true;
		}
	}

	target_cfg.address = host_ctrl_i2c.addr;
	target_cfg.callbacks = &target_callbacks;

	ret = i2c_target_register(host_i2c, &target_cfg);
	if (ret < 0) {
		LOG_ERR("Failed to register host control i2c target %d", ret);
		return ret;
	}
	LOG_INF("Host control I2C target registered");

	return 0;
}

