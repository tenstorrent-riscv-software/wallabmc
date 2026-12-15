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

/*
 * One raw TCP server per console, all served by the one polling thread,
 * which neither waits for the UART nor for the client: what the client
 * sent that the console has no room for yet waits in in[], and the
 * client is not read again until it has gone; what the console said
 * that the client did not take is read again from the console's log.
 * pos is how far the client has read through the log.
 */
struct bridge {
	struct console *c;
	uint16_t listen_port;
	int client_fd;
	int listen_fd;
	uint64_t pos;
	uint8_t in[CONSOLE_BRIDGE_BUF_SIZE];
	uint8_t in_nr;
	uint8_t in_pos;
};

static struct bridge bridges[NCONSOLE];

K_THREAD_STACK_DEFINE(console_thread_stack, CONFIG_CONSOLE_BRIDGE_STACK_SIZE);
static struct k_thread console_thread;
static int nr_consoles_enabled;

/*
 * Per console: the listen fd, the client fd, the eventfd that wakes the
 * poll for console output, polled while the client has taken all there
 * was, and the eventfd that wakes it for room in the console, polled
 * while in[] holds input the console had no room for.
 */
#define POLL_GROUPS 4
static struct zsock_pollfd poll_fds[NCONSOLE * POLL_GROUPS];
static struct zsock_pollfd *poll_fds_client;
static struct zsock_pollfd *poll_fds_console;
static struct zsock_pollfd *poll_fds_room;
static int nr_poll_fds = NCONSOLE * POLL_GROUPS;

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

	/* Without the eventfds nothing would wake the daemon for output or room */
	if (c->tcp_out_eventfd < 0 || c->tcp_in_eventfd < 0) {
		LOG_ERR("%s: no eventfds, refusing the TCP client", c->name);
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
	b->in_nr = 0;
	b->client_fd = client_fd;
	poll_fds_client[i].fd = client_fd;
	poll_fds_client[i].events = ZSOCK_POLLIN | ZSOCK_POLLPRI | ZSOCK_POLLERR | ZSOCK_POLLHUP;
	poll_fds_console[i].fd = c->tcp_out_eventfd;
	poll_fds_room[i].fd = -1;
}

static void console_disconnect(int i)
{
	struct bridge *b = &bridges[i];

	shutdown(b->client_fd, 2);
	close(b->client_fd);
	b->client_fd = -1;
	b->in_nr = 0;
	poll_fds_client[i].fd = -1;
	poll_fds_console[i].fd = -1;
	poll_fds_room[i].fd = -1;
}

/*
 * What the client sent, into the console: one read of the client when
 * in[] is empty, then as much of in[] as the console has room for. The
 * client is polled for more once in[] has gone, the room eventfd while
 * some is left. -1 ends the client.
 */
static int console_write_client(int i)
{
	struct bridge *b = &bridges[i];
	struct console *c = b->c;
	ssize_t rc;

	poll_fds_client[i].events &= ~ZSOCK_POLLIN;
	poll_fds_room[i].fd = -1;

	if (b->in_nr == 0) {
		rc = recv(b->client_fd, b->in, sizeof(b->in), MSG_DONTWAIT);
		if (rc < 0) {
			if (errno != EAGAIN && errno != EWOULDBLOCK) {
				LOG_WRN("%s console: recv error: %d", c->name, errno);
				return -1;
			}
			poll_fds_client[i].events |= ZSOCK_POLLIN;
			return 0;
		}
		if (rc == 0) {
			LOG_INF("%s console: client disconnected", c->name);
			return -1;
		}
		b->in_pos = 0;
		b->in_nr = rc;
	}

	rc = console_write_async(c, b->in + b->in_pos, b->in_nr);
	if (rc < 0) {
		if (rc != -EAGAIN) {
			LOG_WRN("%s console: write error: %d", c->name, (int)rc);
			return -1;
		}
		poll_fds_room[i].fd = c->tcp_in_eventfd;
		return 0;
	}
	b->in_pos += rc;
	b->in_nr -= rc;
	if (b->in_nr)
		poll_fds_room[i].fd = c->tcp_in_eventfd;
	else
		poll_fds_client[i].events |= ZSOCK_POLLIN;

	return 0;
}

/*
 * What the console said, to the client: one buffer from the log, sent as
 * far as the client takes it, the rest left in the log to be read again
 * when the client is writable. The output eventfd is polled once the
 * client has it all; a full buffer means there may be more, so the
 * eventfd is poked for another pass once the other consoles have had
 * theirs. -1 ends the client.
 */
static int console_read_client(int i)
{
	struct bridge *b = &bridges[i];
	struct console *c = b->c;
	uint8_t buf[CONSOLE_BRIDGE_BUF_SIZE];
	ssize_t nr, rc;

	poll_fds_client[i].events &= ~ZSOCK_POLLOUT;
	poll_fds_console[i].fd = -1;

	nr = console_read_async(c, buf, sizeof(buf), &b->pos);
	if (nr < 0) {
		if (nr != -EAGAIN) {
			LOG_WRN("%s console: read error: %d", c->name, (int)nr);
			return -1;
		}
		poll_fds_console[i].fd = c->tcp_out_eventfd;
		return 0;
	}

	rc = send(b->client_fd, buf, nr, MSG_DONTWAIT);
	if (rc < 0) {
		if (errno != EAGAIN && errno != EWOULDBLOCK) {
			LOG_WRN("%s console: send error: %d", c->name, errno);
			return -1;
		}
		rc = 0;
	}
	console_read_consume(c, rc, &b->pos);
	if (rc < nr) {
		poll_fds_client[i].events |= ZSOCK_POLLOUT;
	} else {
		poll_fds_console[i].fd = c->tcp_out_eventfd;
		if (nr == sizeof(buf))
			zvfs_eventfd_write(c->tcp_out_eventfd, 1);
	}

	return 0;
}

static void console_handle_client(int i, short revents)
{
	struct bridge *b = &bridges[i];

	if (revents & (ZSOCK_POLLERR | ZSOCK_POLLHUP | ZSOCK_POLLNVAL)) {
		LOG_INF("zsock_poll() console %d client error revents=%x, closing", i, revents);
		console_disconnect(i);
		return;
	}

	if ((revents & ZSOCK_POLLIN) && console_write_client(i) < 0) {
		console_disconnect(i);
		return;
	}
	if ((revents & ZSOCK_POLLOUT) && b->client_fd >= 0 && console_read_client(i) < 0)
		console_disconnect(i);
}

/* The eventfd for console output: take the count and send what there is */
static void console_handle_console(int i)
{
	struct bridge *b = &bridges[i];
	zvfs_eventfd_t data;

	zvfs_eventfd_read(b->c->tcp_out_eventfd, &data);
	if (console_read_client(i) < 0)
		console_disconnect(i);
}

/* The eventfd for room in the console: take the count and write what waits */
static void console_handle_room(int i)
{
	struct bridge *b = &bridges[i];
	zvfs_eventfd_t data;

	zvfs_eventfd_read(b->c->tcp_in_eventfd, &data);
	if (console_write_client(i) < 0)
		console_disconnect(i);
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
			else if (i < NCONSOLE * 2)
				console_handle_client(i - NCONSOLE, revents);
			else if (i < NCONSOLE * 3)
				console_handle_console(i - NCONSOLE * 2);
			else
				console_handle_room(i - NCONSOLE * 3);
		}
	}
}

uint16_t console_bridge_port(const struct console *c)
{
	return CONSOLE_BRIDGE_PORT + (c - consoles);
}

int console_bridge_init(void)
{
	for (size_t i = 0; i < NCONSOLE * POLL_GROUPS; i++) {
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
	poll_fds_room = &poll_fds[NCONSOLE * 3];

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
