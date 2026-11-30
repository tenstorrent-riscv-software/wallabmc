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
	uint16_t listen_port;
	int listen_fd;
	int client_fd;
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

K_THREAD_STACK_DEFINE(jtag_thread_stack, CONFIG_JTAG_DAEMON_STACK_SIZE);
static struct k_thread jtag_thread;

static int nr_jtag_enabled;
/* The enabled chains in the order of their poll entries */
static struct jtag *jtags_enabled[NJTAG];

/* 1 for the listen-fd and 1 for the client-fd, per JTAG port */
static struct zsock_pollfd poll_fds[NJTAG*2];
static struct zsock_pollfd *poll_fds_client;
static int nr_poll_fds;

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

static void jtag_handle_listen(int i, short revents)
{
	struct jtag *jtag = jtags_enabled[i];
	struct sockaddr_in addr;
	socklen_t addr_len = sizeof(addr);
	int client_fd;

	if (revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		/* What to do here? */
		LOG_ERR("%s: zsock_poll() failed listener revents=%x", jtag->name, revents);
		return;
	}

	if (!(revents & ZSOCK_POLLIN))
		return;

	client_fd = accept(jtag->listen_fd, (struct sockaddr *)&addr, &addr_len);
	if (client_fd < 0) {
		LOG_ERR("%s: accept() failed: %d", jtag->name, errno);
		return;
	}

	if (jtag->client_fd != -1) {
		LOG_INF("%s: client already attached, closing connection", jtag->name);
		close(client_fd);
		return;
	}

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
	jtag->client_fd = client_fd;
	poll_fds_client[i].fd = client_fd;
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
 * Serve one client socket with data ready. OpenOCD writes commands in bursts
 * and reads the replies to its 'R' commands afterwards, so replies are
 * collected and sent once per received chunk. Every command is one byte and
 * the only bytes ever sent back are the '0' or '1' answers to 'R' and the '0'
 * that refuses an SWD read.
 */
static void jtag_handle_client(int i, short revents)
{
	struct jtag *jtag = jtags_enabled[i];

	if (revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		LOG_INF("zsock_poll() JTAG %d client error revents=%x, closing", i, revents);
disconnect:
		jtag_select(jtag, jtag->select_idle);
		jtag_pins_disable(jtag);
		close(jtag->client_fd);
		jtag->client_fd = -1;
		poll_fds_client[i].fd = -1;
		return;
	}

	if (!(revents & ZSOCK_POLLIN))
		return;

	unsigned char cmds[JTAG_CMD_BUF];
	char replies[JTAG_CMD_BUF];
	size_t nreplies = 0;
	bool quit = false;
	int rc;

	rc = recv(jtag->client_fd, cmds, sizeof(cmds), 0);
	if (rc <= 0) {
		if (rc == 0) {
			LOG_INF("%s: client disconnected", jtag->name);
		} else {
			LOG_WRN("%s: client recv() error: %d", jtag->name, errno);
		}
		goto disconnect;
	}

	for (int n = 0; n < rc && !quit; n++) {
		unsigned char cmd = cmds[n];
		unsigned char reply;
		bool has_reply;

		if (!jtag_remote_bitbang(jtag, cmd, &has_reply, &reply)) {
			LOG_INF("%s: client sent Quit.", jtag->name);
			quit = true; /* once the replies to what came before it have gone */
		} else if (has_reply)
			replies[nreplies++] = reply;

	}

	if (nreplies > 0 && jtag_send_all(jtag->client_fd, replies, nreplies) < 0) {
		LOG_WRN("%s: client send() error: %d", jtag->name, errno);
		goto disconnect;
	}
	if (quit)
		goto disconnect;
}

static void jtag_daemon_thread(void *a, void *b, void *c)
{
	while (1) {
		int ready;

		ready = zsock_poll(poll_fds, nr_poll_fds, -1);
		if (ready < 0) {
			LOG_ERR("zsock_poll() failed: %d", errno);
			continue;
		}

		for (int i = 0; i < nr_poll_fds; i++) {
			short revents = poll_fds[i].revents;

			if (poll_fds[i].fd == -1)
				continue;
			if (revents == 0)
				continue;
			poll_fds[i].revents = 0;

			if (i < nr_jtag_enabled)
				jtag_handle_listen(i, revents);
			else
				jtag_handle_client(i - nr_jtag_enabled, revents);
		}
	}
}

int jtag_init(void)
{
	for (size_t i = 0; i < NJTAG * 2; i++) {
		poll_fds[i].fd = -1;
		poll_fds[i].events = ZSOCK_POLLIN | ZSOCK_POLLPRI |
				     ZSOCK_POLLERR | ZSOCK_POLLHUP;
	}

	for (size_t i = 0; i < NJTAG; i++) {
		struct jtag *jtag = &jtags[i];
		int listen_fd;
		struct sockaddr_in server_addr;

		if (!jtag_pins_ready(jtag)) {
			LOG_ERR("%s: JTAG GPIO devices not ready, chain not served", jtag->name);
			continue;
		}

		/* Pins float and the mux idles until someone connects */
		jtag_pins_disable(jtag);
		jtag_select(jtag, jtag->select_idle);

		jtag->enabled = true;
		jtag->listen_port = JTAG_PORT + i;

		listen_fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
		if (listen_fd < 0) {
			LOG_ERR("socket() failed: %d", errno);
			continue;
		}

		memset(&server_addr, 0, sizeof(server_addr));
		server_addr.sin_family = AF_INET;
		server_addr.sin_port = htons(jtag->listen_port);
		server_addr.sin_addr.s_addr = INADDR_ANY;

		if (bind(listen_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
			LOG_ERR("bind() failed: %d", errno);
			close(listen_fd);
			continue;
		}

		if (listen(listen_fd, 1) < 0) {
			LOG_ERR("listen() failed: %d", errno);
			close(listen_fd);
			continue;
		}
		LOG_INF("JTAG interface: %s listening on port %u\n", jtag->name, jtag->listen_port);

		jtag->listen_fd = listen_fd;
		jtag->client_fd = -1;
		jtags_enabled[nr_jtag_enabled] = jtag;
		poll_fds[nr_jtag_enabled].fd = listen_fd;
		nr_jtag_enabled++;
	}
	nr_poll_fds = nr_jtag_enabled * 2;
	poll_fds_client = &poll_fds[nr_jtag_enabled];

	if (!nr_jtag_enabled) {
		LOG_INF("No JTAG interfaces.");
		return 0;
	}

	k_thread_create(&jtag_thread,
			jtag_thread_stack,
			CONFIG_JTAG_DAEMON_STACK_SIZE,
			jtag_daemon_thread,
			NULL, NULL, NULL,
			CONFIG_JTAG_DAEMON_PRIORITY, 0, K_NO_WAIT);
	k_thread_name_set(&jtag_thread, "JTAG server");

	return 0;
}
