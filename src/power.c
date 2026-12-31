/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/shell/shell.h>
#include <stdlib.h>
#include <ctype.h>
#include <errno.h>
#include <zephyr/sys/util.h>
#include <string.h>
#include <zephyr/kernel.h>
#include <zephyr/drivers/gpio.h>

/* The board validation checks read each step of a power on from the log */
#ifdef CONFIG_APP_BOARD_TEST
#define LOG_LEVEL LOG_LEVEL_DBG
#else
#define LOG_LEVEL CONFIG_LOG_DEFAULT_LEVEL
#endif
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_power);

#include "config.h"
#include "main.h"
#include "muxes.h"
#include "power.h"
#include "host_ctrl_i2c.h"

#define GPIO_POWER_1 DT_ALIAS(power_gpio_1)
#define GPIO_POWER_2 DT_ALIAS(power_gpio_2)
#define GPIO_POWER_GOOD DT_ALIAS(host_power_good)
#define GPIO_RESET DT_ALIAS(reset_gpio_1)
#define GPIO_POWER_LED  DT_ALIAS(power_led)

/* Momentary power button(s) of a CONFIG_APP_HOST_POWER_PULSE board */
static const struct gpio_dt_spec power_gpios[] = {
#if DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_1)
	GPIO_DT_SPEC_GET(GPIO_POWER_1, gpios),
#endif
#if DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_2)
	GPIO_DT_SPEC_GET(GPIO_POWER_2, gpios),
#endif
};

/*
 * A power-good input of a rail: it must read inactive before the enable
 * is asserted and active afterwards.
 */
struct power_good {
	struct gpio_dt_spec gpio;
	const char *name;
};

/*
 * A host power rail: an enable to drive, the power-good inputs to wait for
 * and a settle time before the next rail comes up. Power off pauses
 * off_delay_ms before a rail that the rails switched off earlier need
 * while they shut down. The times are 16 bits of milliseconds, so at most
 * 65535 ms (65.5 s): the binding gives each property that max, and
 * RAIL_MS_ASSERT() checks it again here, next to the type.
 */
struct power_rail {
	struct gpio_dt_spec enable;
	const struct power_good *good;
	uint8_t ngood;
	uint16_t good_timeout_ms;
	uint16_t settle_ms;
	uint16_t off_delay_ms;
	const char *name;
};

/*
 * An input the host asserts to demand an immediate power off, such as a
 * junction over-temperature line. Armed only while the host runs.
 */
struct power_fault {
	struct gpio_dt_spec gpio;
	const char *name;
	struct gpio_callback cb;
};

#define GPIO_NAME(node) DT_PROP_OR(node, label, DT_NODE_FULL_NAME(node))

#define RAIL(node) POWER_RAIL(node)
#define RAIL_GOOD(node) UTIL_CAT(power_good_, DT_DEP_ORD(node))

#define POWER_GOOD(node, prop, idx)						\
	{ .gpio = GPIO_DT_SPEC_GET(DT_PHANDLE_BY_IDX(node, prop, idx), gpios),	\
	  .name = GPIO_NAME(DT_PHANDLE_BY_IDX(node, prop, idx)) },

#define RAIL_GOOD_ARRAY(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, power_good),				\
		(static const struct power_good RAIL_GOOD(node)[] = {		\
			DT_FOREACH_PROP_ELEM(node, power_good, POWER_GOOD)	\
		};), ())

/* A time that does not fit struct power_rail would silently wrap */
#define RAIL_MS_ASSERT(node, prop)						\
	BUILD_ASSERT(DT_PROP(node, prop) <= UINT16_MAX,				\
		     DT_NODE_FULL_NAME(node) ": " #prop				\
		     " is more than 65535 ms");

/*
 * wallabmc,power-rail nodes. The binding gives the timeout, settle and
 * off delay a default, so DT_PROP() is defined for every rail.
 */
#define RAIL_DEFINE(node)							\
	RAIL_MS_ASSERT(node, power_good_timeout_ms)				\
	RAIL_MS_ASSERT(node, settle_ms)						\
	RAIL_MS_ASSERT(node, off_delay_ms)					\
	RAIL_GOOD_ARRAY(node)							\
	const struct power_rail RAIL(node) = {					\
		.enable = GPIO_DT_SPEC_GET(DT_PHANDLE(node, enable), gpios),	\
		.good = COND_CODE_1(DT_NODE_HAS_PROP(node, power_good),		\
				    (RAIL_GOOD(node)), (NULL)),			\
		.ngood = DT_PROP_LEN_OR(node, power_good, 0),			\
		.good_timeout_ms = DT_PROP(node, power_good_timeout_ms),	\
		.settle_ms = DT_PROP(node, settle_ms),				\
		.off_delay_ms = DT_PROP(node, off_delay_ms),			\
		.name = DT_PROP_OR(DT_PHANDLE(node, enable), label,		\
				   DT_NODE_FULL_NAME(node)),			\
	};

DT_FOREACH_STATUS_OKAY(wallabmc_power_rail, RAIL_DEFINE)

#define SEQUENCE_RAIL(node, prop, idx) &RAIL(DT_PHANDLE_BY_IDX(node, prop, idx)),

#define FAULT_DEFINE(node, prop, idx)						\
	{ .gpio = GPIO_DT_SPEC_GET(DT_PHANDLE_BY_IDX(node, prop, idx), gpios),	\
	  .name = GPIO_NAME(DT_PHANDLE_BY_IDX(node, prop, idx)) },

#define POWER_SEQUENCE(node, prop) DT_FOREACH_PROP_ELEM(node, prop, SEQUENCE_RAIL)
#define POWER_FAULTS(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, fault),				\
		(DT_FOREACH_PROP_ELEM(node, fault, FAULT_DEFINE)), ())

/* Both lists are empty on a board without a sequencer */
static const struct power_rail *const power_on_sequence[] = {
	DT_FOREACH_STATUS_OKAY_VARGS(wallabmc_power_sequencer, POWER_SEQUENCE,
				     power_on_sequence)
};

static struct power_fault power_faults[] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_power_sequencer, POWER_FAULTS)
};

BUILD_ASSERT(ARRAY_SIZE(power_faults) <= 32, "too many fault inputs");

/* Faults seen by the interrupt handler and not yet acted on, by index */
static atomic_t fault_pending;

static const struct gpio_dt_spec power_led_gpio =
#if DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_LED)
	GPIO_DT_SPEC_GET(GPIO_POWER_LED, gpios);
#else
	{ 0 };
#endif

static const struct gpio_dt_spec gpio_reset =
#if DT_NODE_HAS_STATUS_OKAY(GPIO_RESET)
	GPIO_DT_SPEC_GET(GPIO_RESET, gpios);
#else
	{ 0 };
#endif

/*
 * Optional host power-good (PWROK) input, read only with a momentary
 * power button: the button gives no feedback, so without this input
 * the BMC cannot tell what the host is doing and must never press the
 * button on its own. A level-driven board drives the host power level
 * itself and never reads the input.
 */
#if defined(CONFIG_APP_HOST_POWER_PULSE) && DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_GOOD)
#define HAVE_POWER_GOOD 1
static const struct gpio_dt_spec power_good_gpio = GPIO_DT_SPEC_GET(GPIO_POWER_GOOD, gpios);
#else
#define HAVE_POWER_GOOD 0
static const struct gpio_dt_spec power_good_gpio = { 0 };
#endif

/*
 * One host power operation at a time. The power button is shared by
 * the shell, Redfish and auto power-on, on different threads, and a
 * momentary-button press is an assert / sleep / release sequence on
 * the caller's thread: a second caller releasing the pin after 200 ms
 * cuts a 6 s force-off short while both report success. A late caller
 * is told -EBUSY rather than queued, because a press that lands
 * seconds later arrives at a host whose state the first operation has
 * already changed; the operator is better told to look and try again.
 * The thread that asked sleeps through the hold itself rather than
 * queueing it: an item on the system workqueue must not sleep, and the
 * blocking workqueue runs one item at a time at low priority, so a
 * press queued there could sit behind an NTP attempt for seconds.
 * Callers are threads (shell, HTTP server, main) and must stay so; a
 * mutex cannot be taken from an ISR.
 *
 * Taken by the public entry points. The static power_on(),
 * power_off(), force_off() and power_pulse() workers assume it is
 * held. host_power_state() is deliberately lock-free. The fault work
 * queue waits for the lock: a power off the host demanded must not be
 * refused because the shell is busy. power_hold_rails() waits for it
 * too, on its borrower's thread.
 */
static K_MUTEX_DEFINE(host_power_mutex);

static int host_power_lock(bool wait)
{
	int ret = k_mutex_lock(&host_power_mutex, wait ? K_FOREVER : K_NO_WAIT);

	if (ret < 0)
		LOG_WRN("Host power operation already in progress");

	return ret;	/* -EBUSY */
}

/*
 * Level-driven boards only: the level last written to the power GPIOs,
 * inactive at every BMC boot. A momentary button tells the BMC nothing,
 * so pulse mode never writes it and host_power_state() answers before
 * reaching it.
 */
static bool system_power_state = false;

/*
 * A power off that failed leaves the host neither on nor off: rails are
 * down and reset is asserted only as far as the writes got, whatever
 * system_power_state says. Power on and reset are refused until a power
 * off succeeds.
 */
static bool power_off_failed;

/*
 * A borrower has locked out host power on, see host_power_lockout().
 * Set under host_power_mutex, cleared without it.
 */
static bool power_locked_out;

/* 1 if the power-good input reads on, 0 if off, -errno if the read failed */
static int power_good_read(void)
{
	int ret = gpio_pin_get_dt(&power_good_gpio);

	if (ret < 0)
		LOG_ERR("Could not read power-good GPIO: %d", ret);

	return ret;
}

/*
 * See power.h. A level-driven board drives the host power level
 * itself, so the level it last wrote is the answer. A momentary
 * button gives no feedback: a press tells the BMC nothing about what
 * the host did with it, and the host can shut itself down or be
 * switched at the front panel, so without the input the state is
 * unknown, and a failed read is reported as unknown, not guessed.
 *
 * Lock-free: one GPIO read or one word, so Redfish GETs never wait
 * behind a press.
 */
int host_power_state(void)
{
	if (HAVE_POWER_GOOD)
		return power_good_read();

	if (IS_ENABLED(CONFIG_APP_HOST_POWER_PULSE))
		return -ENODATA;

	return system_power_state;
}

static const char *power_state_name(int state)
{
	if (state < 0)
		return "unknown";

	return state ? "on" : "off";
}

static int reset_set(int value)
{
	int ret;

	/* A board without a reset line has nothing to drive */
	if (!DT_NODE_HAS_STATUS_OKAY(GPIO_RESET))
		return 0;

	/* Still reachable after reset_init() failed: main() carries on */
	if (!gpio_is_ready_dt(&gpio_reset)) {
		LOG_ERR("Reset GPIO not ready");
		return -ENODEV;
	}

	ret = gpio_pin_set_dt(&gpio_reset, value);
	if (ret < 0)
		LOG_ERR("Could not %s reset GPIO: %d",
			value ? "assert" : "deassert", ret);

	return ret;
}

static int power_off(void);

/*
 * The power off runs on its own queue: the blocking workqueue can be
 * busy with NTP for seconds, and a hot host cannot wait that long.
 */
static void fault_work_fn(struct k_work *work)
{
	uint32_t pending;
	int ret, i;

	k_mutex_lock(&host_power_mutex, K_FOREVER);

	/* Nothing pending means the host was powered off since the edge */
	pending = atomic_clear(&fault_pending);
	for (i = 0; i < ARRAY_SIZE(power_faults); i++) {
		if (pending & BIT(i))
			LOG_ERR("%s asserted, powering off", power_faults[i].name);
	}

	if (pending) {
		ret = power_off();
		if (ret < 0)
			LOG_ERR("Failed to set power state: %d", ret);
	}

	k_mutex_unlock(&host_power_mutex);
}

static K_WORK_DEFINE(fault_work, fault_work_fn);
static struct k_work_q fault_workq;
static K_KERNEL_STACK_DEFINE(fault_stack, 1024);
/* Set once power_init() has registered every callback and started the queue */
static bool faults_ready;

static void fault_isr(const struct device *dev, struct gpio_callback *cb,
		      uint32_t pins)
{
	struct power_fault *fault = CONTAINER_OF(cb, struct power_fault, cb);

	atomic_or(&fault_pending, BIT(fault - power_faults));
	k_work_submit_to_queue(&fault_workq, &fault_work);
}

/*
 * The fault inputs are undriven or meaningless while the host is off or
 * in reset, so they are armed only in between. Callers hold
 * host_power_mutex. An edge during the few instructions of a disarm can
 * stay pending in the interrupt controller and fire at the next arm.
 */
static int faults_arm(bool arm)
{
	int ret = 0;
	int i;

	for (i = 0; i < ARRAY_SIZE(power_faults); i++) {
		const struct power_fault *fault = &power_faults[i];
		int rc;

		rc = gpio_pin_interrupt_configure_dt(&fault->gpio,
				arm ? GPIO_INT_EDGE_TO_ACTIVE : GPIO_INT_DISABLE);
		if (rc < 0) {
			LOG_ERR("Could not %s %s: %d", arm ? "arm" : "disarm",
				fault->name, rc);
			ret = rc;
		}

		if (arm) {
			rc = gpio_pin_get_dt(&fault->gpio);
			if (rc < 0) {
				LOG_ERR("Could not read %s: %d", fault->name, rc);
				ret = rc;
			} else if (rc > 0) {
				LOG_WRN("%s asserted at reset release", fault->name);
			}
		}
	}

	/* Not the errno: -EBUSY from the driver is not a busy sequencer */
	return ret < 0 ? -EIO : 0;
}

#ifdef CONFIG_APP_HOST_POWER_PULSE
BUILD_ASSERT(ARRAY_SIZE(power_on_sequence) == 0 && ARRAY_SIZE(power_faults) == 0,
	     "a momentary power button cannot drive a wallabmc,power-sequencer");

/* Drive every power GPIO to val; try them all so one failure cannot leave another asserted */
static int power_button_set(int val)
{
	int i, ret = 0;

	for (i = 0; i < ARRAY_SIZE(power_gpios); i++) {
		if (gpio_pin_set_dt(&power_gpios[i], val) < 0) {
			LOG_ERR("Could not %s power GPIO %d",
				val ? "assert" : "release", i);
			ret = -1;
		}
	}

	return ret;
}

/* Hold the power button for ms on the caller's thread. host_power_mutex held. */
static int power_pulse(int ms)
{
	int ret, err;

	ret = power_button_set(1);
	if (ret == 0)
		k_msleep(ms);

	/*
	 * Release even after a failed assert: a GPIO that did assert would
	 * otherwise stay pressed, and a held button is a force-off.
	 */
	err = power_button_set(0);
	if (err < 0)
		LOG_ERR("Power button may still be held");

	return ret ? ret : err;
}

static int power_on(void)
{
	int state = host_power_state();

	if (state == 1) {
		LOG_INF("Host already on; skipping press");
		return 0;
	}

	/* A short press toggles: with the state unknown this may be a shutdown request */
	if (state < 0)
		LOG_WRN("Host power state unknown; pressing anyway "
			"(a running host is asked to shut down)");

	return power_pulse(CONFIG_APP_HOST_POWER_PULSE_MS);
}

static int power_off(void)
{
	int state = host_power_state();

	if (state == 0) {
		LOG_INF("Host already off; skipping press");
		return 0;
	}

	/* A short press toggles: with the state unknown this may turn an off host on */
	if (state < 0)
		LOG_WRN("Host power state unknown; pressing anyway "
			"(an off host is turned on)");

	return power_pulse(CONFIG_APP_HOST_POWER_PULSE_MS);
}

static int force_off(void)
{
	/*
	 * Skip only on a confirmed "off": force-off is the operator's last
	 * resort, so an unknown state must not disarm it.
	 */
	if (host_power_state() == 0) {
		LOG_INF("Host already off; skipping long press");
		return 0;
	}

	LOG_WRN("Forcing host off (long press)");
	return power_pulse(CONFIG_APP_HOST_POWER_FORCE_OFF_MS);
}

/* The short press itself, for a caller that has already decided it is right */
static int power_press(void)
{
	return power_pulse(CONFIG_APP_HOST_POWER_PULSE_MS);
}

/*
 * A momentary-button board has no rails, and host_power_lockout()
 * always fails on it.
 */
static int hold_rails(const struct power_rail *const *rails, unsigned int count)
{
	ARG_UNUSED(rails);
	ARG_UNUSED(count);

	return -ENOTSUP;
}
#else /* !CONFIG_APP_HOST_POWER_PULSE */
BUILD_ASSERT(ARRAY_SIZE(power_gpios) == 0,
	     "power-gpio-N is a momentary button (CONFIG_APP_HOST_POWER_PULSE); "
	     "describe a level-driven rail as a wallabmc,power-rail node");

/*
 * Host rails are held for a borrower, see power_hold_rails(). Written
 * under host_power_mutex.
 */
static bool rails_held;

static int power_led_set(int value)
{
	int ret;

	if (!DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_LED) ||
	    !gpio_is_ready_dt(&power_led_gpio))
		return 0;

	ret = gpio_pin_set_dt(&power_led_gpio, value);
	if (ret < 0)
		LOG_ERR("Could not %s power LED",
			value ? "assert" : "deassert");

	return ret;
}

/* Drive a rail's enable inactive */
static int rail_off(const struct power_rail *rail)
{
	int ret;

	if (rail->off_delay_ms)
		k_msleep(rail->off_delay_ms);

	ret = gpio_pin_set_dt(&rail->enable, 0);
	if (ret < 0)
		LOG_ERR("Could not deassert %s: %d", rail->name, ret);

	return ret;
}

/* Power off every rail, in the reverse of power-on-sequence order */
static int rails_off(void)
{
	int ret = 0;
	int i;

	for (i = (int)ARRAY_SIZE(power_on_sequence) - 1; i >= 0; i--) {
		int rc = rail_off(power_on_sequence[i]);

		if (rc < 0)
			ret = rc;
	}

	return ret;
}

/* Wait until the power-good inputs of a rail read level */
static int rail_wait_good(const struct power_rail *rail, int level)
{
	k_timepoint_t deadline = sys_timepoint_calc(K_MSEC(rail->good_timeout_ms));

	for (;;) {
		const struct power_good *late = NULL;
		int i;

		for (i = 0; i < rail->ngood; i++) {
			const struct power_good *good = &rail->good[i];
			int val;

			val = gpio_pin_get_dt(&good->gpio);
			if (val < 0) {
				LOG_ERR("%s: could not read %s: %d", rail->name,
					good->name, val);
				return val;
			}

			if (val != level) {
				late = good;
				break;
			}
		}

		if (!late)
			return 0;

		if (sys_timepoint_expired(deadline)) {
			LOG_ERR("%s: %s %s after %u ms", rail->name, late->name,
				level ? "not good" : "still good",
				rail->good_timeout_ms);
			return -ETIMEDOUT;
		}

		k_msleep(1);
	}
}

static int rail_on(const struct power_rail *rail)
{
	int ret;

	/* A power good that is up before its enable cannot be trusted */
	ret = rail_wait_good(rail, 0);
	if (ret < 0)
		return ret;

	ret = gpio_pin_set_dt(&rail->enable, 1);
	if (ret < 0) {
		LOG_ERR("Could not assert %s: %d", rail->name, ret);
		return ret;
	}

	ret = rail_wait_good(rail, 1);
	if (ret < 0)
		return ret;

	LOG_DBG("%s on", rail->name);

	if (rail->settle_ms)
		k_msleep(rail->settle_ms);

	return 0;
}

/*
 * Bring up seq[0] to seq[count - 1] in that order, with the host held
 * in reset. If a rail fails, take every rail down again.
 */
static int rails_on(const struct power_rail *const *seq, unsigned int count)
{
	unsigned int i;
	int ret;

	/* Hold the host in reset while its rails come up */
	ret = reset_set(1);
	if (ret < 0)
		return ret;

	for (i = 0; i < count; i++) {
		const struct power_rail *rail = seq[i];

		ret = rail_on(rail);
		if (ret < 0) {
			LOG_ERR("Power on failed at %s, powering off", rail->name);
			/* An enable may be left on: count it as a failed power off */
			if (rails_off() < 0)
				power_off_failed = true;
			return ret;
		}
	}

	return 0;
}

/* True if rail is in power-on-sequence, so rails_off() takes it down */
static bool rail_sequenced(const struct power_rail *rail)
{
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(power_on_sequence); i++) {
		if (power_on_sequence[i] == rail)
			return true;
	}

	return false;
}

/* The work of power_hold_rails(). host_power_mutex held. */
static int hold_rails(const struct power_rail *const *rails, unsigned int count)
{
	unsigned int i;
	int ret;

	if (count == 0) {
		if (!rails_held)
			return 0;

		ret = rails_off();
		rails_held = false;
		/* An enable may be left on: count it as a failed power off */
		if (ret < 0)
			power_off_failed = true;
		else
			LOG_INF("Host rails released");

		return ret;
	}

	if (!power_locked_out || rails_held || power_off_failed)
		return -EPERM;

	/* Nothing would hold the host in reset while these rails are up */
	if (!DT_NODE_HAS_STATUS_OKAY(GPIO_RESET)) {
		LOG_ERR("No host reset line; rails not held");
		return -ENOTSUP;
	}

	for (i = 0; i < count; i++) {
		if (!rail_sequenced(rails[i])) {
			LOG_ERR("%s is not in power-on-sequence; not held",
				rails[i]->name);
			return -EINVAL;
		}
	}

	/*
	 * Set before the first enable and cleared after the last is off. A
	 * fatal error in between then finds it set, and power_panic() takes
	 * the rails down.
	 */
	rails_held = true;
	ret = rails_on(rails, count);
	if (ret < 0) {
		rails_held = false;
		return ret;
	}

	LOG_INF("Host rails held up to %s, host in reset",
		rails[count - 1]->name);

	return 0;
}

static int power_on(void)
{
	int ret;

	if (power_locked_out) {
		LOG_WRN("Host power on locked out");
		return -EBUSY;
	}

	/* Neither on nor off: nothing to skip, nothing safe to sequence */
	if (power_off_failed) {
		LOG_ERR("Power off did not complete; power off before power on");
		return -EIO;
	}

	/* Idempotent: a repeated power on must not reset a running host */
	if (system_power_state) {
		LOG_INF("System Power State already: ON");
		return 0;
	}

	/* A mux the host needs, held elsewhere: the holder would lose it */
	ret = muxes_host_power_check();
	if (ret < 0) {
		return ret;
	}

	/* Still reachable after power_init() failed: main() carries on */
	if (ARRAY_SIZE(power_faults) > 0 && !faults_ready) {
		LOG_ERR("Fault inputs not set up; not powering on");
		return -ENODEV;
	}

	ret = rails_on(power_on_sequence, ARRAY_SIZE(power_on_sequence));
	if (ret < 0)
		return ret;

	ret = reset_set(0);
	if (ret < 0) {
		/* An enable may be left on: count it as a failed power off */
		if (rails_off() < 0)
			power_off_failed = true;
		return ret;
	}

	/* An input left armed by a failed disarm may have fired while off */
	atomic_clear(&fault_pending);

	/* A host that cannot be watched is not left running */
	ret = faults_arm(true);
	if (ret < 0) {
		power_off();
		return ret;
	}

	/* Don't fail the operation on LED failure */
	(void)power_led_set(1);
	system_power_state = true;
	LOG_INF("System Power State changed to: ON");

	return 0;
}

static int power_off(void)
{
	int ret, rc;

	/* Power off would cut the borrower's power, and the host is off already */
	if (rails_held) {
		LOG_WRN("Host rails held for a borrower; power off refused");
		return -EBUSY;
	}

	/*
	 * Not skipped when the host is already off: a failed power off or
	 * power-on back-out can leave an enable asserted, and this is the
	 * retry.
	 */

	/*
	 * Rails going away would look like faults, and whatever fired before
	 * now is about the host that is going. A reset disarms too but keeps
	 * what is pending: that host stays on.
	 */
	faults_arm(false);
	atomic_clear(&fault_pending);

	/* Assert reset before the rails go away */
	ret = reset_set(1);

	rc = rails_off();
	if (rc < 0)
		ret = rc;

	/* Still on as far as anyone can tell */
	if (ret < 0) {
		power_off_failed = true;
		return ret;
	}

	/* Don't fail the operation on LED failure */
	(void)power_led_set(0);
	if (system_power_state)
		LOG_INF("System Power State changed to: OFF");
	system_power_state = false;
	power_off_failed = false;

	return 0;
}

static int force_off(void)
{
	return power_off();
}

static int power_press(void)
{
	return power_on();
}
#endif /* CONFIG_APP_HOST_POWER_PULSE */

int power_force_off(bool wait)
{
	int ret;

	ret = host_power_lock(wait);
	if (ret < 0)
		return ret;

	ret = force_off();

	k_mutex_unlock(&host_power_mutex);

	return ret;
}

int power_cycle(bool wait)
{
	int ret;

	ret = host_power_lock(wait);
	if (ret < 0)
		return ret;

	/*
	 * Force off unless the host is known to be off. On a
	 * momentary-button board the long press is the only thing that
	 * takes down a host whose state is unknown; a short press would
	 * only ask it to shut down.
	 */
	if (host_power_state() != 0) {
		ret = force_off();
		if (ret < 0)
			goto out;
	}

	k_msleep(2000);

	/*
	 * Only a power-good input can say this. Pressing now would be a
	 * shutdown request to a host that survived the force-off.
	 */
	if (host_power_state() == 1) {
		LOG_ERR("Host still on after force-off; not pressing power button");
		ret = -1;
		goto out;
	}

	/* Not through power_on(): its unknown-state warning is wrong after a force-off */
	ret = power_press();
out:
	k_mutex_unlock(&host_power_mutex);
	return ret;
}

int power_set_state(bool on, bool wait)
{
	int ret;

	ret = host_power_lock(wait);
	if (ret < 0)
		return ret;

	if (on)
		ret = power_on();
	else
		ret = power_off();

	k_mutex_unlock(&host_power_mutex);

	if (ret < 0) {
		LOG_ERR("Failed to set power state: %d", ret);
		return ret;
	}

	if (IS_ENABLED(CONFIG_APP_HOST_POWER_PULSE))
		/*
		 * A reading, not a change: a power-good input lags the press,
		 * and the press may have been skipped.
		 */
		LOG_INF("Host power state: %s",
			power_state_name(host_power_state()));
	return 0;
}

int host_power_lockout(bool lockout)
{
	int ret;

	if (!lockout) {
		power_locked_out = false;
		return 0;
	}

	/* A momentary button can be pressed behind the BMC's back */
	if (IS_ENABLED(CONFIG_APP_HOST_POWER_PULSE))
		return -ENOTSUP;

	/* A power on in progress still reads as off, so check under the lock */
	ret = host_power_lock(false);
	if (ret < 0)
		return ret;

	/*
	 * A failed power off has left rails up, so the host is not off. Only
	 * one borrower at a time: a second borrower's release would end the
	 * first one's lockout.
	 */
	if (host_power_state() != 0 || power_off_failed)
		ret = -EPERM;
	else if (power_locked_out)
		ret = -EBUSY;
	else
		power_locked_out = true;

	k_mutex_unlock(&host_power_mutex);

	return ret;
}

int power_hold_rails(const struct power_rail *const *rails, unsigned int count)
{
	int ret;

	/* A borrower's thread can wait for another power operation to finish */
	k_mutex_lock(&host_power_mutex, K_FOREVER);
	ret = hold_rails(rails, count);
	k_mutex_unlock(&host_power_mutex);

	return ret;
}

void power_panic(void)
{
#ifndef CONFIG_APP_HOST_POWER_PULSE
	int i;

	/* Nothing to take down unless rails are held for a borrower */
	if (!rails_held)
		return;

	for (i = (int)ARRAY_SIZE(power_on_sequence) - 1; i >= 0; i--) {
		const struct power_rail *rail = power_on_sequence[i];
		unsigned int ms;

		/* k_busy_wait() counts cycles in 32 bits: wait 1 ms at a time */
		for (ms = 0; ms < rail->off_delay_ms; ms++)
			k_busy_wait(USEC_PER_MSEC);
		(void)gpio_pin_set_dt(&rail->enable, 0);
	}
	/* Log last: the rails must come down even if the log never gets out */
	LOG_ERR("Took down the rails held for a borrower");
#endif
}

int power_init(void)
{
	int i, j;

	/*
	 * There is no support for host power state to persist over BMC
	 * reboots yet. Power GPIOs are always initialised inactive and
	 * system_power_state is false at boot. On a momentary-button
	 * board that wires a host-power-good input, host_power_state()
	 * reads the real host state from it instead; a level-driven board
	 * drives the level itself and never reads the input.
	 */
	for (i = 0; i < ARRAY_SIZE(power_gpios); i++) {
		if (!gpio_is_ready_dt(&power_gpios[i])) {
			LOG_INF("Power GPIO %d not ready\n", i);
			return -1;
		}

		if (gpio_pin_configure_dt(&power_gpios[i], GPIO_OUTPUT_INACTIVE) < 0) {
			LOG_INF("Could not configure power GPIO %d\n", i);
			return -1;
		}
	}

	for (i = 0; i < ARRAY_SIZE(power_on_sequence); i++) {
		const struct power_rail *rail = power_on_sequence[i];

		if (!gpio_is_ready_dt(&rail->enable)) {
			LOG_INF("Power GPIO %s not ready\n", rail->name);
			return -1;
		}

		if (gpio_pin_configure_dt(&rail->enable, GPIO_OUTPUT_INACTIVE) < 0) {
			LOG_INF("Could not configure power GPIO %s\n", rail->name);
			return -1;
		}

		for (j = 0; j < rail->ngood; j++) {
			const struct power_good *good = &rail->good[j];

			if (!gpio_is_ready_dt(&good->gpio)) {
				LOG_INF("Power good GPIO %s not ready\n", good->name);
				return -1;
			}

			if (gpio_pin_configure_dt(&good->gpio, GPIO_INPUT) < 0) {
				LOG_INF("Could not configure power good GPIO %s\n",
					good->name);
				return -1;
			}
		}
	}

	for (i = 0; i < ARRAY_SIZE(power_faults); i++) {
		struct power_fault *fault = &power_faults[i];

		if (!gpio_is_ready_dt(&fault->gpio)) {
			LOG_INF("Fault GPIO %s not ready\n", fault->name);
			return -1;
		}

		if (gpio_pin_configure_dt(&fault->gpio, GPIO_INPUT) < 0 ||
		    gpio_pin_interrupt_configure_dt(&fault->gpio, GPIO_INT_DISABLE) < 0) {
			LOG_INF("Could not configure fault GPIO %s\n", fault->name);
			return -1;
		}

		gpio_init_callback(&fault->cb, fault_isr, BIT(fault->gpio.pin));
		if (gpio_add_callback_dt(&fault->gpio, &fault->cb) < 0) {
			LOG_INF("Could not watch fault GPIO %s\n", fault->name);
			return -1;
		}
	}

	if (ARRAY_SIZE(power_faults) > 0) {
		k_work_queue_start(&fault_workq, fault_stack,
				   K_KERNEL_STACK_SIZEOF(fault_stack),
				   CONFIG_SYSTEM_WORKQUEUE_PRIORITY - 1, NULL);
		k_thread_name_set(k_work_queue_thread_get(&fault_workq),
				  "power_fault");
		faults_ready = true;
	}

	if (DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_LED) &&
	    gpio_is_ready_dt(&power_led_gpio)) {
		if (gpio_pin_configure_dt(&power_led_gpio, GPIO_OUTPUT_INACTIVE) < 0)
			LOG_INF("Could not configure power LED\n");
	}

	if (HAVE_POWER_GOOD) {
		int ret;

		if (!gpio_is_ready_dt(&power_good_gpio)) {
			LOG_INF("Power-good GPIO not ready\n");
			return -1;
		}

		if (gpio_pin_configure_dt(&power_good_gpio, GPIO_INPUT) < 0) {
			LOG_INF("Could not configure power-good GPIO\n");
			return -1;
		}

		ret = power_good_read();
		if (ret >= 0)
			LOG_INF("Host power-good input reads %s\n", ret ? "on" : "off");
	} else if (IS_ENABLED(CONFIG_APP_HOST_POWER_PULSE)) {
		LOG_WRN("No power-good input: host power state unknown; "
			"power on/off always press");
	}

	return 0;
}

int power_auto_poweron(bool wait)
{
	int ret, state;

	if (!config_host_auto_poweron())
		return 0;

	ret = host_power_lock(wait);
	if (ret < 0)
		return ret;

	state = host_power_state();
	if (state == 1) {
		LOG_INF("Host already on; skipping auto power-on");
		ret = 0;
		goto out;
	}

	/*
	 * Auto power-on is the one press the BMC sends on its own,
	 * unattended, so on a momentary button it needs a confirmed "off":
	 * a BMC-only restart (reboot, firmware update, power glitch) with
	 * the host running would otherwise send it a shutdown press. A
	 * level-driven board is never unknown: it drives the level.
	 */
	if (state < 0) {
		if (state == -ENODATA) {
			LOG_WRN("Host auto power-on ignored: no power-good input "
				"to tell whether the host is already on");
			ret = 0;
		} else {
			LOG_ERR("Not auto powering on: host power state unknown");
			ret = state;
		}
		goto out;
	}

	/* Decided on the read above: press directly rather than re-read in power_on() */
	ret = power_press();
	if (ret < 0)
		LOG_ERR("Auto power-on failed: %d", ret);
out:
	k_mutex_unlock(&host_power_mutex);
	return ret;
}

static int cmd_power_on(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = power_set_state(true, false);
	if (rc)
		shell_error(sh, "power on failed (err=%d)", rc);

	return rc;
}

static int cmd_power_off(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = power_set_state(false, false);
	if (rc)
		shell_error(sh, "power off failed (err=%d)", rc);

	return rc;
}

static int cmd_power_force_off(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = power_force_off(false);
	if (rc)
		shell_error(sh, "power force-off failed (err=%d)", rc);

	return rc;
}

#ifdef CONFIG_APP_BOARD_TEST
/*
 * power hold <rail>: the rails up to it, the host in reset, as a
 * borrower has them, for a bench check that needs a rail up with the
 * host off; power release takes them down. Only in the test build.
 */
static bool shell_holds;
/*
 * The UART and websocket shells run their handlers on two threads: one
 * command at a time, so that a release cannot pass the check of
 * shell_holds twice and end a borrower's lockout that is not its own.
 */
static K_MUTEX_DEFINE(shell_hold_lock);

static int power_hold_locked(const struct shell *sh, size_t argc, char **argv)
{
	unsigned int i;
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}
	for (i = 0; i < ARRAY_SIZE(power_on_sequence); i++) {
		if (!strcmp(power_on_sequence[i]->name, argv[1]))
			break;
	}
	if (i == ARRAY_SIZE(power_on_sequence)) {
		shell_error(sh, "No rail %s in the power-on sequence", argv[1]);
		return -ENOENT;
	}
	if (shell_holds) {
		shell_error(sh, "rails are held: power release first");
		return -EBUSY;
	}
	rc = host_power_lockout(true);
	if (rc) {
		shell_error(sh, "host power could not be locked out (err=%d)", rc);
		return rc;
	}
	rc = power_hold_rails(power_on_sequence, i + 1);
	if (rc) {
		host_power_lockout(false);
		shell_error(sh, "the rails could not be held (err=%d)", rc);
		return rc;
	}
	shell_holds = true;

	return 0;
}

static int power_release_locked(const struct shell *sh)
{
	int rc;

	if (!shell_holds) {
		shell_error(sh, "no rails are held by the shell");
		return -EPERM;
	}
	rc = power_hold_rails(NULL, 0);
	shell_holds = false;
	host_power_lockout(false);
	/* An enable left on: as after a failed power off, power off is the retry */
	if (rc)
		shell_error(sh, "the rails could not be taken down (err=%d): power off to retry", rc);

	return rc;
}

static int cmd_power_hold(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	k_mutex_lock(&shell_hold_lock, K_FOREVER);
	rc = power_hold_locked(sh, argc, argv);
	k_mutex_unlock(&shell_hold_lock);

	return rc;
}

static int cmd_power_release(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	k_mutex_lock(&shell_hold_lock, K_FOREVER);
	rc = power_release_locked(sh);
	k_mutex_unlock(&shell_hold_lock);

	return rc;
}
#endif /* CONFIG_APP_BOARD_TEST */

static int cmd_power_state(const struct shell *sh, size_t argc, char **argv)
{
	int state;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	state = host_power_state();
	if (state == -ENODATA)
		shell_print(sh, "Host power state: unknown (no power-good input)");
	else if (state < 0)
		shell_print(sh, "Host power state: unknown (power-good read failed, err=%d)",
			    state);
	else
		shell_print(sh, "Host power state: %s", power_state_name(state));

	return 0;
}

#ifdef CONFIG_APP_HOST_CTRL_I2C
static int power_shell_request(const struct shell *sh, int (*request)(void),
			       const char *what)
{
	int rc;

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = request();
	if (rc == -EHOSTDOWN)
		shell_error(sh, "host is off");
	else if (rc == -ENODEV)
		shell_error(sh, "host control is not available");
	else if (rc)
		shell_error(sh, "%s request failed (err=%d)", what, rc);
	else
		shell_print(sh, "host asked to %s", what);

	return rc;
}

static int cmd_power_shutdown(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	return power_shell_request(sh, host_ctrl_request_shutdown, "shut down");
}

static int cmd_power_reboot(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	return power_shell_request(sh, host_ctrl_request_reboot, "reboot");
}
#endif /* CONFIG_APP_HOST_CTRL_I2C */

SHELL_STATIC_SUBCMD_SET_CREATE(sub_power_cmds,
	SHELL_CMD(on,        NULL, "Power on (short press).",  cmd_power_on),
	SHELL_CMD(off,       NULL, "Power off (short press).", cmd_power_off),
	SHELL_CMD(force-off, NULL, "Force off (long press).",  cmd_power_force_off),
#ifdef CONFIG_APP_HOST_CTRL_I2C
	SHELL_CMD(shutdown,  NULL, "Ask the host to shut down gracefully.", cmd_power_shutdown),
	SHELL_CMD(reboot,    NULL, "Ask the host to reboot gracefully.",    cmd_power_reboot),
#endif
	SHELL_CMD(state,     NULL, "Show host power state.",   cmd_power_state),
#ifdef CONFIG_APP_BOARD_TEST
	SHELL_CMD_ARG(hold,  NULL, "<rail>: the rails up to it, the host in reset.", cmd_power_hold, 2, 0),
	SHELL_CMD(release,   NULL, "Take down the rails held.", cmd_power_release),
#endif
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(power, &sub_power_cmds, "Power commands", NULL);

int reset_init(void)
{
	int ret;

	if (!DT_NODE_HAS_STATUS_OKAY(GPIO_RESET)) {
		/* No reset GPIO */
		return 0;
	}

	if (!gpio_is_ready_dt(&gpio_reset)) {
		LOG_INF("Reset GPIO not ready\n");
		return -1;
	}

	/*
	 * Start as power_off() leaves it: the host is off at BMC boot
	 * (power_init()) and stays in reset until power_on() releases it.
	 * A momentary button may belong to a host that is already running:
	 * start inactive so the pin is hi-Z (open-drain) / driven inactive
	 * at boot, since GPIO_OUTPUT_ACTIVE would assert reset to the host
	 * every time the BMC starts up.
	 */
	ret = gpio_pin_configure_dt(&gpio_reset,
				    IS_ENABLED(CONFIG_APP_HOST_POWER_PULSE) ?
				    GPIO_OUTPUT_INACTIVE : GPIO_OUTPUT_ACTIVE);
	if (ret < 0) {
		LOG_INF("Could not configure reset GPIO\n");
		return -1;
	}

	return 0;
}

/*
 * If there is no reset GPIO, return -ENOTSUP so the caller can fall back
 * to power_cycle() to implement roughly equivalent behaviour.
 */
int power_reset(bool wait)
{
	int ret, state;

	if (!DT_NODE_HAS_STATUS_OKAY(GPIO_RESET)) {
		/*
		 * Special case if there are also no power GPIOs.
		 * We are faking power and reset control with the
		 * power LED, so continue and blink the LED for reset.
		 */
		if (ARRAY_SIZE(power_gpios) > 0 || ARRAY_SIZE(power_on_sequence) > 0) {
			LOG_INF("No reset GPIO");
			return -ENOTSUP;
		}
	}

	ret = host_power_lock(wait);
	if (ret < 0)
		return ret;

	state = host_power_state();
	if (state == 0) {
		LOG_ERR("Host reset requested with power off\n");
		ret = -1;
		goto out;
	}

	/* Neither on nor off: leave reset as the failed power off left it */
	if (power_off_failed) {
		LOG_ERR("Power off did not complete; power off before reset");
		ret = -EIO;
		goto out;
	}

	/* A reset pulse does nothing to a host that is off, so send it blind */
	if (state < 0)
		LOG_WRN("Host power state unknown; pulsing reset anyway");

	/* The host does not drive its fault outputs in reset */
	ret = faults_arm(false);
	if (ret == 0)
		ret = reset_set(1);
	if (ret < 0) {
		if (faults_arm(true) < 0)
			power_off();
		goto out;
	}

	if (DT_NODE_HAS_STATUS_OKAY(GPIO_POWER_LED) &&
	    gpio_is_ready_dt(&power_led_gpio)) {
		for (int i = 0; i < 10; i++) {
			gpio_pin_set_dt(&power_led_gpio, 0);
			k_msleep(50);
			gpio_pin_set_dt(&power_led_gpio, 1);
			k_msleep(50);
		}
	} else {
		k_msleep(1000);
	}

	ret = reset_set(0);
	if (ret < 0)
		goto out;

	ret = faults_arm(true);
	if (ret < 0)
		power_off();
out:
	k_mutex_unlock(&host_power_mutex);
	return ret;
}

static int cmd_reset(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = power_reset(false);
	if (rc)
		shell_error(sh, "reset failed (err=%d)", rc);

	return rc;
}

SHELL_CMD_REGISTER(reset, NULL, "Reset.", cmd_reset);
