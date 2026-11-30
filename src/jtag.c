/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * OpenOCD remote_bitbang servers, one per wallabmc,jtag-gpio node. Each
 * chain has its own thread and TCP port: JTAG_PORT for the first node in
 * the devicetree, the next port for the next node. Its pins float until
 * a client connects, and the board mux, when the node has one, points
 * the chain at the MCU only for the length of the connection.
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_jtag, LOG_LEVEL_INF);

#include <zephyr/posix/fcntl.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/net/socket.h>
#include <zephyr/sys/barrier.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>
#include <sys/socket.h>

#define JTAG_PORT 7777
#define JTAG_MAX_SELECT 4
#define JTAG_CMD_BUF 64

struct jtag {
	const char *name;
	uint16_t port;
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
	struct k_thread thread;
	char thread_name[24];
};

#define NODE_NAME(node) DT_PROP(node, label)
#define JTAG_SELECT(node, prop, idx)						\
	GPIO_DT_SPEC_GET(DT_PHANDLE_BY_IDX(node, prop, idx), gpios),
#define JTAG_SELECTS(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, select),				\
		    (DT_FOREACH_PROP_ELEM(node, select, JTAG_SELECT)), ())

/* wallabmc,jtag-gpio nodes; jtag_init() gives each its port */
#define JTAG_DEFINE(node)							\
	{									\
		.name = NODE_NAME(node),					\
		.tck = GPIO_DT_SPEC_GET(node, tck_gpios),			\
		.tms = GPIO_DT_SPEC_GET(node, tms_gpios),			\
		.tdi = GPIO_DT_SPEC_GET(node, tdi_gpios),			\
		.tdo = GPIO_DT_SPEC_GET(node, tdo_gpios),			\
		.trst = GPIO_DT_SPEC_GET_OR(node, trst_gpios, { 0 }),		\
		.select = { JTAG_SELECTS(node) },				\
		.nselect = DT_PROP_LEN_OR(node, select, 0),			\
		.select_mcu = DT_PROP_OR(node, select_mcu, 0),			\
		.select_idle = DT_PROP_OR(node, select_idle, -1),		\
	},

#define JTAG_CHECK(node)							\
	BUILD_ASSERT(DT_PROP_LEN_OR(node, select, 0) <= JTAG_MAX_SELECT,	\
		     "too many select lines");					\
	BUILD_ASSERT(!DT_NODE_HAS_PROP(node, select) ||				\
		     DT_NODE_HAS_PROP(node, select_mcu),			\
		     "select needs select-mcu");

DT_FOREACH_STATUS_OKAY(wallabmc_jtag_gpio, JTAG_CHECK)

static struct jtag jtags[] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_jtag_gpio, JTAG_DEFINE)
};

#define NJTAG DT_NUM_INST_STATUS_OKAY(wallabmc_jtag_gpio)
K_THREAD_STACK_ARRAY_DEFINE(jtag_stacks, NJTAG, CONFIG_JTAG_DAEMON_STACK_SIZE);

/*
 * Point the mux at the MCU (value = select_mcu) or back to its idle
 * source; a negative value leaves the lines as inputs.
 */
static void jtag_select(struct jtag *jtag, int value)
{
	for (int i = 0; i < jtag->nselect; i++) {
		gpio_flags_t flags = GPIO_INPUT;

		if (value >= 0) {
			flags = (value >> i) & 1 ? GPIO_OUTPUT_ACTIVE :
						   GPIO_OUTPUT_INACTIVE;
		}
		gpio_pin_configure_dt(&jtag->select[i], flags);
	}
}

/* Make the JTAG pins high impedance */
static void jtag_pins_disable(struct jtag *jtag)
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
static void jtag_pins_enable(struct jtag *jtag)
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

	for (int i = 0; i < jtag->nselect; i++) {
		ready = ready && device_is_ready(jtag->select[i].port);
	}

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
static bool jtag_remote_bitbang(struct jtag *jtag, char cmd, bool *has_reply, char *reply)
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

static int jtag_send_all(int fd, const char *buf, size_t len)
{
	while (len > 0) {
		int rc = send(fd, buf, len, 0);

		if (rc <= 0) {
			return -1;
		}
		buf += rc;
		len -= rc;
	}

	return 0;
}

/*
 * Serve one client. OpenOCD writes commands in bursts and reads the
 * replies to its 'R' commands afterwards, so replies are collected and
 * sent once per received chunk. Every command is one byte and the only
 * bytes ever sent back are the '0' or '1' answers to 'R' and the '0'
 * that refuses an SWD read.
 */
static void handle_client(struct jtag *jtag, int client_fd)
{
	/*
	 * Improve performance by enabling TCP_NODELAY (ie disabling Nagle)
	 */
	int opt = 1;
	if (setsockopt(client_fd, IPPROTO_TCP, TCP_NODELAY, &opt, sizeof(opt)) < 0) {
		LOG_WRN("%s: failed to set TCP_NODELAY: %d", jtag->name, errno);
	}

	/*
	 * A peer that vanishes without closing would otherwise hold the
	 * chain and the mux for ever. prj.conf has the probe times.
	 */
	if (setsockopt(client_fd, SOL_SOCKET, SO_KEEPALIVE, &opt, sizeof(opt)) < 0) {
		LOG_WRN("%s: failed to set SO_KEEPALIVE: %d", jtag->name, errno);
	}

	LOG_INF("%s: client connected", jtag->name);

	jtag_pins_enable(jtag);
	jtag_select(jtag, jtag->select_mcu);

	bool finished = false;
	while (!finished) {
		unsigned char cmds[JTAG_CMD_BUF];
		char replies[JTAG_CMD_BUF];
		size_t nreplies = 0;
		int rc;

		rc = recv(client_fd, cmds, sizeof(cmds), 0);
		if (rc <= 0) {
			if (rc == 0) {
				LOG_INF("%s: client disconnected", jtag->name);
			} else {
				LOG_WRN("%s: client recv() error: %d", jtag->name, errno);
			}
			break;
		}

		for (int n = 0; n < rc && !finished; n++) {
			unsigned char cmd = cmds[n];
			unsigned char reply;
			bool has_reply;

			if (!jtag_remote_bitbang(jtag, cmd, &has_reply, &reply)) {
				LOG_INF("JTAG Client sent Quit.");
				finished = true;
				break;
			}
			if (has_reply)
				replies[nreplies++] = reply;

		}

		if (nreplies > 0 && jtag_send_all(client_fd, replies, nreplies) < 0) {
			LOG_WRN("%s: client send() error: %d", jtag->name, errno);
			finished = true;
		}
	}

	jtag_select(jtag, jtag->select_idle);
	jtag_pins_disable(jtag);
}

static void jtag_daemon_thread(void *a, void *b, void *c)
{
	struct jtag *jtag = a;
	int server_fd;
	struct sockaddr_in server_addr;

	/* Pins float and the mux idles until someone connects */
	jtag_pins_disable(jtag);
	jtag_select(jtag, jtag->select_idle);

	server_fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (server_fd < 0) {
		LOG_ERR("%s: socket() failed: %d", jtag->name, errno);
		return;
	}

	memset(&server_addr, 0, sizeof(server_addr));
	server_addr.sin_family = AF_INET;
	server_addr.sin_port = htons(jtag->port);
	server_addr.sin_addr.s_addr = INADDR_ANY;

	if (bind(server_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
		LOG_ERR("%s: bind() failed: %d", jtag->name, errno);
		close(server_fd);
		return;
	}

	if (listen(server_fd, 1) < 0) {
		LOG_ERR("%s: listen() failed: %d", jtag->name, errno);
		close(server_fd);
		return;
	}

	LOG_INF("%s: JTAG daemon listening on port %u", jtag->name, jtag->port);

	while (1) {
		struct sockaddr_in client_addr;
		socklen_t client_addr_len = sizeof(client_addr);
		int client_fd;

		client_fd = accept(server_fd, (struct sockaddr *)&client_addr,
				   &client_addr_len);
		if (client_fd < 0) {
			LOG_ERR("%s: accept() failed: %d", jtag->name, errno);
			continue;
		}

		handle_client(jtag, client_fd);

		close(client_fd);
	}
}

int jtag_init(void)
{
	for (size_t i = 0; i < NJTAG; i++) {
		struct jtag *jtag = &jtags[i];

		jtag->port = JTAG_PORT + i;

		if (!jtag_pins_ready(jtag)) {
			LOG_ERR("%s: JTAG GPIO devices not ready, chain not served", jtag->name);
			continue;
		}

		snprintf(jtag->thread_name, sizeof(jtag->thread_name), "jtag %s", jtag->name);
		k_thread_create(&jtag->thread, jtag_stacks[i],
				K_THREAD_STACK_SIZEOF(jtag_stacks[i]),
				jtag_daemon_thread, jtag, NULL, NULL,
				CONFIG_JTAG_DAEMON_PRIORITY, 0, K_NO_WAIT);
		k_thread_name_set(&jtag->thread, jtag->thread_name);
	}

	return 0;
}
