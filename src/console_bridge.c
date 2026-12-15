/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

 #include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(console_bridge, LOG_LEVEL_INF);

#include <zephyr/zvfs/eventfd.h>
#include <zephyr/posix/fcntl.h>
#include <zephyr/net/socket.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>
#include <sys/socket.h>
#include <string.h>

#include "console_logger.h"

/* The port of the first console in the devicetree; the next has the next */
#define CONSOLE_BRIDGE_PORT 22
#define CONSOLE_BRIDGE_BUF_SIZE 64
#define CONSOLE_BRIDGE_PRIORITY   CONFIG_CONSOLE_BRIDGE_PRIORITY

#ifdef CONFIG_SHELL_BACKEND_TELNET
/* The consoles take the ports from 22 up, and the telnet shell has 23 */
BUILD_ASSERT(CONFIG_SHELL_TELNET_PORT < CONSOLE_BRIDGE_PORT ||
	     CONFIG_SHELL_TELNET_PORT >= CONSOLE_BRIDGE_PORT + NCONSOLE,
	     "a host console has the TCP port of the telnet shell");
#endif

/* One raw TCP server per console, all served by the one polling thread */
struct bridge {
	struct console *c;
	uint16_t listen_port;
	int client_fd;
	int listen_fd;
	uint64_t pos;
};

static struct bridge bridges[NCONSOLE];

K_THREAD_STACK_DEFINE(console_thread_stack, CONFIG_CONSOLE_BRIDGE_STACK_SIZE);
static struct k_thread console_thread;
static int nr_consoles_enabled;

/* 1 for the listen-fd and 1 for the client-fd and 1 for the console eventfd, per console */
static struct zsock_pollfd poll_fds[NCONSOLE * 3];
static struct zsock_pollfd *poll_fds_client;
static struct zsock_pollfd *poll_fds_console;
static int nr_poll_fds = NCONSOLE * 3;

static void console_handle_listen(int i, short revents)
{
	struct bridge *b = &bridges[i];
	struct console *c = b->c;
	struct sockaddr_in addr;
	socklen_t addr_len = sizeof(addr);
	int client_fd;

	if (revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		/* What to do here? */
		LOG_ERR("%s: zsock_poll() failed listener revents=%x", c->name, revents);
		return;
	}

	if (!(revents & ZSOCK_POLLIN))
		return;

	client_fd = accept(b->listen_fd, (struct sockaddr *)&addr, &addr_len);
	if (client_fd < 0) {
		LOG_ERR("%s: accept() failed: %d", c->name, errno);
		return;
	}

	/* One client at a time: keep the one that has it, refuse the new one */
	if (b->client_fd >= 0) {
		LOG_INF("%s: busy, refusing a second TCP client", c->name);
		close(client_fd);
		return;
	}

	/* Without the eventfd nothing would wake the daemon for output */
	if (c->tcp_out_eventfd < 0) {
		LOG_ERR("%s: no eventfd, refusing the TCP client", c->name);
		close(client_fd);
		return;
	}

	int opt = 1;
	if (setsockopt(client_fd, IPPROTO_TCP, TCP_NODELAY, &opt, sizeof(opt)) < 0) {
		LOG_WRN("%s: failed to set TCP_NODELAY: %d", c->name, errno);
	}

	LOG_INF("%s: client connected on TCP port %u", c->name, b->listen_port);

	/* Set active client */
	console_seek_end(c, &b->pos);
	b->client_fd = client_fd;
	poll_fds_client[i].fd = client_fd;
	poll_fds_console[i].fd = c->tcp_out_eventfd;
}

/* send() may take less than it was given; the rest follows, as for JTAG */
static int console_send_all(int fd, const uint8_t *buf, size_t len)
{
	while (len > 0) {
		ssize_t rc = send(fd, buf, len, 0);

		if (rc <= 0)
			return -1;
		buf += rc;
		len -= rc;
	}

	return 0;
}

static void console_handle_client(int i, short revents)
{
	uint8_t buf[CONSOLE_BRIDGE_BUF_SIZE];
	/* i indexes the client half (< NCONSOLE) or the console half; bi is the bridge */
	int bi = (i < NCONSOLE) ? i : i - NCONSOLE;
	struct bridge *b = &bridges[bi];
	struct console *c = b->c;
	ssize_t rc;

	if (revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		LOG_INF("zsock_poll() console %d client error revents=%x, closing", i, revents);
disconnect:
		shutdown(b->client_fd, 2);
		close(b->client_fd);
		b->client_fd = -1;
		poll_fds_client[bi].fd = -1;
		poll_fds_console[bi].fd = -1;
		return;
	}

	if (!(revents & ZSOCK_POLLIN))
		return;

	if (i < NCONSOLE) { /* client send data to TCP */
		/*
		 * One read a pass: console_write() waits for the UART to take
		 * it, and what the client sent beyond it stays in the socket,
		 * which keeps that readable, so the other consoles get their
		 * turn rather than this one draining a flood until it ends.
		 */
		rc = recv(b->client_fd, buf, sizeof(buf), MSG_DONTWAIT);
		if (rc < 0) {
			if (errno != EAGAIN && errno != EWOULDBLOCK) {
				LOG_WRN("%s console: recv error: %d", c->name, errno);
				goto disconnect;
			}
			return;
		} else if (rc == 0) {
			LOG_INF("%s console: client disconnected", c->name);
			goto disconnect;
		}

		/* XXX: error handling */
		console_write(c, buf, rc);
	} else { /* Console has data */
		zvfs_eventfd_t data;
		ssize_t nr;

		zvfs_eventfd_read(c->tcp_out_eventfd, &data);

		/*
		 * One buffer a pass: send() waits for the client to take it,
		 * so a client slower than the host's output would keep this
		 * going, and the other consoles waiting, for as long as the
		 * output lasted. A full buffer means there may be more: poke
		 * the eventfd for another pass once the others have had theirs.
		 */
		nr = console_read_async(c, buf, sizeof(buf), &b->pos);
		if (nr < 0) {
			LOG_WRN("%s console: read error: %d", c->name, (int)nr);
			goto disconnect;
		} else if (nr == 0) {
			return;
		}

		if (console_send_all(b->client_fd, buf, nr) < 0) {
			LOG_WRN("%s console: send error: %d", c->name, errno);
			goto disconnect;
		}
		console_read_consume(c, nr, &b->pos);
		if (nr == sizeof(buf))
			zvfs_eventfd_write(c->tcp_out_eventfd, 1);
	}
}

static void console_daemon_thread(void *a, void *b, void *c)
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

			if (i < NCONSOLE)
				console_handle_listen(i, revents);
			else
				console_handle_client(i - NCONSOLE, revents);
		}
	}
}

uint16_t console_bridge_port(const struct console *c)
{
	return CONSOLE_BRIDGE_PORT + (c - consoles);
}

int console_bridge_init(void)
{
	for (size_t i = 0; i < NCONSOLE * 3; i++) {
		poll_fds[i].fd = -1;
		poll_fds[i].events = ZSOCK_POLLIN | ZSOCK_POLLPRI |
				     ZSOCK_POLLERR | ZSOCK_POLLHUP;
	}

	for (size_t i = 0; i < NCONSOLE; i++) {
		struct bridge *b = &bridges[i];
		struct console *c = &consoles[i];
		struct sockaddr_in server_addr;
		int listen_fd;

		b->c = c;
		b->listen_port = console_bridge_port(c);
		b->client_fd = -1;
		if (!c->ready)
			continue;

		listen_fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
		if (listen_fd < 0) {
			LOG_ERR("socket() failed: %d", errno);
			continue;
		}

		memset(&server_addr, 0, sizeof(server_addr));
		server_addr.sin_family = AF_INET;
		server_addr.sin_port = htons(b->listen_port);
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
		LOG_INF("Console interface: %s listening on port %u", c->name, b->listen_port);

		b->listen_fd = listen_fd;
		poll_fds[i].fd = listen_fd;

		nr_consoles_enabled++;
	}
	poll_fds_client = &poll_fds[NCONSOLE];
	poll_fds_console = &poll_fds[NCONSOLE * 2];

	if (!nr_consoles_enabled) {
		LOG_INF("No console interfaces.");
		return 0;
	}

	k_thread_create(&console_thread,
			console_thread_stack,
			CONFIG_CONSOLE_BRIDGE_STACK_SIZE,
			console_daemon_thread,
			NULL, NULL, NULL,
			CONSOLE_BRIDGE_PRIORITY, 0, K_NO_WAIT);
	k_thread_name_set(&console_thread, "Console TCP server");

	return 0;
}
