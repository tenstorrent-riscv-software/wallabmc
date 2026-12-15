/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Serve JTAG remote bitbang over raw TCP sockets
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_jtag_server_tcp, LOG_LEVEL_INF);

#include <zephyr/posix/fcntl.h>
#include <zephyr/net/socket.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>
#include <sys/socket.h>

#include "jtag.h"
#include "jtag_server_tcp.h"

#define JTAG_PORT 7777
#define JTAG_CMD_BUF 64

K_THREAD_STACK_DEFINE(jtag_thread_stack, CONFIG_JTAG_DAEMON_STACK_SIZE);
static struct k_thread jtag_thread;

/* 1 for the listen-fd and 1 for the client-fd, per JTAG port */
static struct zsock_pollfd poll_fds[NJTAG * 2];
static struct zsock_pollfd *poll_fds_client;
static int nr_poll_fds;

static void jtag_handle_listen(int i, short revents)
{
	struct jtag *jtag = jtag_get_port(i);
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

	if (!jtag_port_claim(jtag)) {
		LOG_INF("%s: client already attached, closing connection", jtag->name);
		close(client_fd);
		return;
	}
	jtag_pins_enable(jtag);
	if (!jtag_mux_hold(jtag)) {
		jtag_pins_disable(jtag);
		close(client_fd);
		jtag_port_release(jtag);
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
	struct jtag *jtag = jtag_get_port(i);

	if (revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		LOG_INF("zsock_poll() JTAG %d client error revents=%x, closing", i, revents);
disconnect:
		jtag_mux_release(jtag);
		jtag_pins_disable(jtag);
		close(jtag->client_fd);
		jtag->client_fd = -1;
		poll_fds_client[i].fd = -1;
		jtag_port_release(jtag);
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

			if (i < jtag_get_nr_enabled())
				jtag_handle_listen(i, revents);
			else
				jtag_handle_client(i - jtag_get_nr_enabled(), revents);
		}
	}
}

int jtag_server_tcp_init(void)
{
	for (size_t i = 0; i < NJTAG * 2; i++) {
		poll_fds[i].fd = -1;
		poll_fds[i].events = ZSOCK_POLLIN | ZSOCK_POLLPRI |
				     ZSOCK_POLLERR | ZSOCK_POLLHUP;
	}

	for (size_t i = 0; i < jtag_get_nr_enabled(); i++) {
		struct jtag *jtag = jtag_get_port(i);
		int listen_fd;
		struct sockaddr_in server_addr;

		/*
		 * The port goes with the devicetree node, not the served
		 * chain: a chain whose GPIOs failed leaves its port unused
		 * rather than shifting the chains after it onto the ports
		 * OpenOCD configurations have for them.
		 */
		jtag->listen_port = JTAG_PORT + jtag_node_nr(jtag);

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
		LOG_INF("JTAG interface: %s listening on port %u", jtag->name, jtag->listen_port);

		jtag->listen_fd = listen_fd;
		jtag->client_fd = -1;
		poll_fds[i].fd = listen_fd;
	}
	nr_poll_fds = jtag_get_nr_enabled() * 2;
	poll_fds_client = &poll_fds[jtag_get_nr_enabled()];

	if (!jtag_get_nr_enabled()) {
		LOG_INF("No JTAG interfaces.");
		return 0;
	}

	k_thread_create(&jtag_thread,
			jtag_thread_stack,
			CONFIG_JTAG_DAEMON_STACK_SIZE,
			jtag_daemon_thread,
			NULL, NULL, NULL,
			CONFIG_JTAG_DAEMON_PRIORITY, 0, K_NO_WAIT);
	k_thread_name_set(&jtag_thread, "JTAG TCP server");

	return 0;
}
