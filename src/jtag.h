/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __JTAG_H__
#define __JTAG_H__

#include <zephyr/drivers/gpio.h>

#define JTAG_MAX_SELECT 4

#define NJTAG DT_NUM_INST_STATUS_OKAY(wallabmc_jtag_gpio)

struct jtag {
	const char *name;
	struct gpio_dt_spec tck;
	struct gpio_dt_spec tms;
	struct gpio_dt_spec tdi;
	struct gpio_dt_spec tdo;
	struct gpio_dt_spec trst;	/* port NULL without a trst line */
	struct gpio_dt_spec select[JTAG_MAX_SELECT];
	uint8_t nselect;
	uint8_t select_mcu;
	int8_t select_idle;		/* -1 leaves the lines as inputs */

	int tck_prev;
	bool srst_warned;
	bool swd_warned;
	bool enabled;
	atomic_t claimed;		/* a server has the chain: see jtag_port_claim() */

	/* For TCP bridge */
	uint16_t listen_port;
	int listen_fd;
	int client_fd;
};

int jtag_get_nr_enabled(void);
struct jtag *jtag_get_port(unsigned n);
struct jtag *jtag_get_node(unsigned n);
unsigned jtag_node_nr(const struct jtag *jtag);
bool jtag_port_claim(struct jtag *jtag);
void jtag_port_release(struct jtag *jtag);
void jtag_select(struct jtag *jtag, int value);
void jtag_pins_disable(struct jtag *jtag);
void jtag_pins_enable(struct jtag *jtag);
bool jtag_remote_bitbang(struct jtag *jtag, char cmd, bool *has_reply, char *reply);

#ifdef CONFIG_JTAG
int jtag_init(void);
#else
static inline int jtag_init(void) { return 0; }
#endif

#endif
