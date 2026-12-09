/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * OpenOCD remote_bitbang servers, one per wallabmc,jtag-gpio node. Each
 * chain has its own thread and TCP port: JTAG_PORT for the first node in
 * the devicetree, the next port for the next node. Its pins float until
 * a client connects, and the board mux, when the node names one, is held
 * on its route to the MCU only for the length of the connection.
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_jtag, LOG_LEVEL_INF);

#include <zephyr/posix/fcntl.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/sys/barrier.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>

#include "jtag.h"
#include "jtag_server_tcp.h"
#include "jtag_server_ws.h"
#include "muxes.h"

#define NODE_NAME(node) DT_PROP(node, label)
#define JTAG_MUX_LABEL(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (DT_PROP(DT_PHANDLE(node, mux), label)), (NULL))

/* wallabmc,jtag-gpio nodes; jtag_init() gives each its port */
#define JTAG_DEFINE(node)							\
	{									\
		.name = NODE_NAME(node),					\
		.tck = GPIO_DT_SPEC_GET(node, tck_gpios),			\
		.tms = GPIO_DT_SPEC_GET(node, tms_gpios),			\
		.tdi = GPIO_DT_SPEC_GET(node, tdi_gpios),			\
		.tdo = GPIO_DT_SPEC_GET(node, tdo_gpios),			\
		.trst = GPIO_DT_SPEC_GET_OR(node, trst_gpios, { 0 }),		\
		.mux_label = JTAG_MUX_LABEL(node),				\
		.mux_route = DT_PROP_OR(node, mux_route, NULL),			\
	},

#define JTAG_CHECK(node)							\
	BUILD_ASSERT(DT_NODE_HAS_PROP(node, mux) ==				\
		     DT_NODE_HAS_PROP(node, mux_route),				\
		     DT_NODE_PATH(node) ": mux and mux-route go together");	\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (BUILD_ASSERT(DT_NODE_HAS_COMPAT(DT_PHANDLE(node, mux),	\
						     wallabmc_mux),		\
				  DT_NODE_PATH(node) ": mux is not a wallabmc,mux");), \
		    ())

DT_FOREACH_STATUS_OKAY(wallabmc_jtag_gpio, JTAG_CHECK)

static struct jtag jtags[] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_jtag_gpio, JTAG_DEFINE)
};

/* The enabled chains in the order of their poll entries */
static struct jtag *jtags_enabled[NJTAG];
static int nr_jtag_enabled;

int jtag_get_nr_enabled(void)
{
	return nr_jtag_enabled;
}

/* The nth served chain */
struct jtag *jtag_get_port(unsigned n)
{
	if (n >= nr_jtag_enabled)
		return NULL;
	return jtags_enabled[n];
}

/* The nth node in the devicetree, served or not */
struct jtag *jtag_get_node(unsigned n)
{
	if (n >= NJTAG)
		return NULL;
	return &jtags[n];
}

/* The chain's place among the devicetree nodes */
unsigned jtag_node_nr(const struct jtag *jtag)
{
	return jtag - jtags;
}

/*
 * The TCP server's thread and the HTTP server's each claim a chain for
 * their client, so the test and the set are one operation.
 */
bool jtag_port_claim(struct jtag *jtag)
{
	return atomic_cas(&jtag->claimed, 0, 1);
}

void jtag_port_release(struct jtag *jtag)
{
	atomic_clear(&jtag->claimed);
}

/*
 * Hold the board mux on its route to the MCU for a client, the chain's
 * name as the owner: false when it could not be, another holder say.
 */
bool jtag_mux_claim(struct jtag *jtag)
{
	int rc;

	if (!jtag->mux)
		return true;
	rc = mux_claim(jtag->mux, jtag->mux_route, jtag->name);
	if (rc) {
		LOG_ERR("%s: mux %s could not be held: %d", jtag->name,
			jtag->mux_label, rc);
		return false;
	}

	return true;
}

/* Let the mux go back to the route chosen for it */
void jtag_mux_release(struct jtag *jtag)
{
	if (jtag->mux)
		mux_release(jtag->mux, jtag->name);
}

/* Make the JTAG pins high impedance */
void jtag_pins_disable(struct jtag *jtag)
{
	gpio_pin_configure_dt(&jtag->tck, GPIO_INPUT);
	gpio_pin_configure_dt(&jtag->tms, GPIO_INPUT);
	gpio_pin_configure_dt(&jtag->tdi, GPIO_INPUT);
	gpio_pin_configure_dt(&jtag->tdo, GPIO_INPUT);
	if (jtag->trst.port != NULL) {
		gpio_pin_configure_dt(&jtag->trst, GPIO_INPUT);
	}
}

/* Drive TCK and TDI low, TMS high and release TRST */
void jtag_pins_enable(struct jtag *jtag)
{
	gpio_pin_configure_dt(&jtag->tck, GPIO_OUTPUT_INACTIVE);
	gpio_pin_configure_dt(&jtag->tms, GPIO_OUTPUT_ACTIVE);
	gpio_pin_configure_dt(&jtag->tdi, GPIO_OUTPUT_INACTIVE);
	gpio_pin_configure_dt(&jtag->tdo, GPIO_INPUT);
	if (jtag->trst.port != NULL) {
		gpio_pin_configure_dt(&jtag->trst, GPIO_OUTPUT_INACTIVE);
	}

	/* Reset cached pin states */
	jtag->tck_prev = -1;
	jtag->srst_warned = false;
	jtag->swd_warned = false;
}

static bool jtag_pins_ready(struct jtag *jtag)
{
	bool ready = device_is_ready(jtag->tck.port) &&
		     device_is_ready(jtag->tms.port) &&
		     device_is_ready(jtag->tdi.port) &&
		     device_is_ready(jtag->tdo.port) &&
		     (jtag->trst.port == NULL || device_is_ready(jtag->trst.port));

	return ready;
}

static inline int jtag_get_tdo(struct jtag *jtag)
{
	return gpio_pin_get_dt(&jtag->tdo);
}

static void jtag_set_pins(struct jtag *jtag, uint8_t pins)
{
	int tdi = !!(pins & 0x01);
	int tms = !!(pins & 0x02);
	int tck = !!(pins & 0x04);

	/*
	 * If JTAG pins are on the same GPIO port, they are written together:
	 * the ones to set with one write, the ones to clear with another. Not
	 * with gpio_port_set_masked_raw(): on STM32 that reads the port's
	 * output register and writes it back, which undoes what another thread
	 * or an interrupt has changed on a neighbouring pin in between (the
	 * P550 has ATXPSON on the port of TMS and TDI).
	 * It seems TCK should probably not be set at the same time though.
	 */
	if (jtag->tms.port == jtag->tdi.port) {
		gpio_port_pins_t mask = BIT(jtag->tms.pin) | BIT(jtag->tdi.pin);
		gpio_port_value_t val = 0;

		/* Respect GPIO_ACTIVE_LOW flags from devicetree */
		if (jtag->tms.dt_flags & GPIO_ACTIVE_LOW)
			tms = !tms;
		if (jtag->tdi.dt_flags & GPIO_ACTIVE_LOW)
			tdi = !tdi;

		if (tms)
			val |= BIT(jtag->tms.pin);
		if (tdi)
			val |= BIT(jtag->tdi.pin);

		gpio_port_set_bits_raw(jtag->tms.port, val);
		gpio_port_clear_bits_raw(jtag->tms.port, mask & ~val);
	} else {
		gpio_pin_set_dt(&jtag->tms, tms);
		gpio_pin_set_dt(&jtag->tdi, tdi);
	}

	if (tck != jtag->tck_prev) {
		if (tck == 1) {
			/*
			 * Ensure rising edge is not seen before other pins.
			 * May be important for JTAG pins on different GPIO ports.
			 */
			barrier_dmem_fence_full();
		}
		gpio_pin_set_dt(&jtag->tck, tck);
		jtag->tck_prev = tck;
		if (tck == 0) {
			/*
			 * Ensure edge falls before other pins are subsequently
			 * programmed.
			 */
			barrier_dmem_fence_full();
		}
	}
}

/*
 * Perform an OpenOCD remote_bitbang command.
 * Returns false on quit.
 */
bool jtag_remote_bitbang(struct jtag *jtag, char cmd, bool *has_reply, char *reply)
{
	*has_reply = false;

	switch (cmd) {
	/* Blink, ignore */
	case 'b':
	case 'B':
		break;

	/* Write: bit 2 TCK, bit 1 TMS, bit 0 TDI */
	case '0':
	case '1':
	case '2':
	case '3':
	case '4':
	case '5':
	case '6':
	case '7':
		jtag_set_pins(jtag, cmd & 0x7);
		break;

	/* Read */
	case 'R':
		*reply = jtag_get_tdo(jtag) ? '1' : '0';
		*has_reply = true;
		break;

	/* Quit */
	case 'Q':
		LOG_INF("%s: client quit", jtag->name);
		return false;

	/* Reset: bit 1 TRST, bit 0 SRST, 1 = asserted */
	case 'r':
	case 's':
	case 't':
	case 'u': {
		int trst = (cmd - 'r') & 0x02;
		int srst = (cmd - 'r') & 0x01;

		if (jtag->trst.port != NULL) {
			gpio_pin_set_dt(&jtag->trst, trst ? 1 : 0);
		}
		if (srst && !jtag->srst_warned) {
			LOG_WRN("%s: SRST unsupported, use the power and reset commands",
				jtag->name);
			jtag->srst_warned = true;
		}
		break;
	}

	/* Sleep, only with "remote_bitbang use_remote_sleep on" */
	case 'Z':
	case 'D': /* pre-release spelling of 'Z' */
		k_busy_wait(1000);
		break;
	case 'z':
		k_busy_wait(1);
		break;

	/* SWD: answer its read so OpenOCD fails instead of hanging */
	case 'c':
		*reply = '0';
		*has_reply = true;
		__fallthrough;
	case 'O':
	case 'o':
	case 'd':
	case 'e':
	case 'f':
	case 'g':
		if (!jtag->swd_warned) {
			LOG_WRN("%s: SWD unsupported", jtag->name);
			jtag->swd_warned = true;
		}
		break;

	default:
		LOG_WRN("%s: unknown command: 0x%02x", jtag->name, cmd);
		break; /* Unknown command, don't disconnect */
	}

	return true;
}

int jtag_init(void)
{
	for (size_t i = 0; i < NJTAG; i++) {
		struct jtag *jtag = &jtags[i];

		if (!jtag_pins_ready(jtag)) {
			LOG_ERR("%s: JTAG GPIO devices not ready, chain not served", jtag->name);
			continue;
		}

		/* The mux is the mux subsystem's, which routed it before this */
		if (jtag->mux_label) {
			if (!IS_ENABLED(CONFIG_APP_MUXES)) {
				LOG_WRN("%s: behind mux %s, and APP_MUXES is not built: chain not served",
					jtag->name, jtag->mux_label);
				continue;
			}
			jtag->mux = mux_find(jtag->mux_label);
			if (!jtag->mux || !mux_has_route(jtag->mux, jtag->mux_route)) {
				LOG_ERR("%s: no mux %s with route %s, chain not served",
					jtag->name, jtag->mux_label, jtag->mux_route);
				continue;
			}
		}

		/* Pins float until someone connects */
		jtag_pins_disable(jtag);

		jtag->enabled = true;
		jtags_enabled[nr_jtag_enabled] = jtag;
		nr_jtag_enabled++;
	}

	if (!nr_jtag_enabled)
		LOG_INF("No JTAG interfaces.");

	jtag_server_tcp_init();
	jtag_server_ws_init();

	return 0;
}
