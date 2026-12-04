/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

 #include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(console_bridge, LOG_LEVEL_INF);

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

/* One raw TCP server per console: an accept loop and a sender thread */
struct bridge {
	struct console *c;
	uint16_t port;
	/*
	 * The client being served, or -1, and whether the sender has yet
	 * to start on it. The sender holds the lock from its look at the
	 * client to the end of its send(), and the accept loop takes it to
	 * retire a client before the descriptor is closed. A descriptor is
	 * reused as soon as it is closed: this way none is closed under a
	 * send, and the sender never has an old client's.
	 */
	struct k_mutex lock;
	int client_fd;
	bool new_client;
	struct k_thread daemon;
	struct k_thread sender;
};

static struct bridge bridges[NCONSOLE];

K_THREAD_STACK_ARRAY_DEFINE(daemon_stacks, NCONSOLE, CONFIG_CONSOLE_BRIDGE_STACK_SIZE);
K_THREAD_STACK_ARRAY_DEFINE(sender_stacks, NCONSOLE, CONFIG_CONSOLE_BRIDGE_STACK_SIZE);

/* Whether the client is still being served: the sender drops one it cannot send to */
static bool bridge_serving(struct bridge *b)
{
	bool serving;

	k_mutex_lock(&b->lock, K_FOREVER);
	serving = b->client_fd != -1;
	k_mutex_unlock(&b->lock);

	return serving;
}

static void socket_send_thread(void *a, void *unused1, void *unused2)
{
	struct bridge *b = a;
	struct console *c = b->c;
	uint64_t pos = 0;
	uint8_t buf[CONSOLE_BRIDGE_BUF_SIZE];

	while (1) {
		ssize_t ret;

		k_mutex_lock(&b->lock, K_FOREVER);
		if (b->client_fd == -1) {
			k_mutex_unlock(&b->lock);
			k_event_wait_safe(&c->events, CONSOLE_EVENT_CLIENT_TCP, false, K_FOREVER);
			continue;
		}

		if (b->new_client) {
			/*
			 * Whereas websocket clients get all history, TCP
			 * clients only see subsequent console output.
			 */
			console_seek_end(c, &pos);
			b->new_client = false;
		}

		ret = console_read(c, buf, sizeof(buf), &pos);
		if (ret < 0) {
			k_mutex_unlock(&b->lock);
			continue;
		}
		if (ret == 0) {
			k_mutex_unlock(&b->lock);
			k_event_wait_safe(&c->events, CONSOLE_EVENT_CLIENT_TCP, false, K_FOREVER);
			continue;
		}

		ret = send(b->client_fd, buf, ret, 0);
		if (ret <= 0) {
			LOG_WRN("%s console: send error: %d len: %zd", c->name, errno, ret);
			/* Drop the client: the accept loop closes it */
			shutdown(b->client_fd, 2);
			b->client_fd = -1;
		}
		k_mutex_unlock(&b->lock);
	}
}

static void handle_client(struct bridge *b, int client_fd)
{
	struct console *c = b->c;

	/*
	 * Improve performance by enabling TCP_NODELAY (ie disabling Nagle)
	 */
	int opt = 1;
	if (setsockopt(client_fd, IPPROTO_TCP, TCP_NODELAY, &opt, sizeof(opt)) < 0) {
		LOG_WRN("%s console: failed to set TCP_NODELAY: %d", c->name, errno);
	}

	LOG_INF("%s console: client connected on TCP port %u", c->name, b->port);

	/* Set active client */
	k_mutex_lock(&b->lock, K_FOREVER);
	b->client_fd = client_fd;
	b->new_client = true;
	k_mutex_unlock(&b->lock);
	k_event_post(&c->events, CONSOLE_EVENT_CLIENT_TCP);

	uint8_t socket_buf[CONSOLE_BRIDGE_BUF_SIZE];

	/* Until the client leaves or the sender drops it */
	while (bridge_serving(b)) {
		ssize_t rc = recv(client_fd, socket_buf, sizeof(socket_buf), 0);
		if (rc <= 0) {
			if (rc == 0) {
				LOG_INF("%s console: client disconnected", c->name);
			} else {
				LOG_WRN("%s console: recv error: %d", c->name, errno);
			}
			shutdown(client_fd, 2);
			break;
		}

		/* XXX: error handling */
		console_write(c, socket_buf, rc);
	}

	/*
	 * Retire the client before the caller closes its descriptor: the
	 * lock is free only when the sender is not in a send().
	 */
	k_mutex_lock(&b->lock, K_FOREVER);
	b->client_fd = -1;
	k_mutex_unlock(&b->lock);
}

static void console_bridge_daemon_thread(void *a, void *unused1, void *unused2)
{
	struct bridge *b = a;
	struct console *c = b->c;
	int server_fd;
	struct sockaddr_in server_addr;
	int opt;

	server_fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (server_fd < 0) {
		LOG_ERR("%s console: socket() failed: %d", c->name, errno);
		return;
	}

	/* Set SO_REUSEADDR to allow rebinding */
	opt = 1;
	if (setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) < 0) {
		LOG_WRN("%s console: failed to set SO_REUSEADDR: %d", c->name, errno);
	}

	memset(&server_addr, 0, sizeof(server_addr));
	server_addr.sin_family = AF_INET;
	server_addr.sin_port = htons(b->port);
	server_addr.sin_addr.s_addr = INADDR_ANY;

	if (bind(server_fd, (struct sockaddr *)&server_addr, sizeof(server_addr)) < 0) {
		LOG_ERR("%s console: bind() failed: %d", c->name, errno);
		close(server_fd);
		return;
	}

	if (listen(server_fd, 1) < 0) {
		LOG_ERR("%s console: listen() failed: %d", c->name, errno);
		close(server_fd);
		return;
	}

	LOG_INF("%s console: TCP bridge listening on port %u", c->name, b->port);

	while (1) {
		struct sockaddr_in client_addr;
		socklen_t client_addr_len = sizeof(client_addr);
		int client_fd;

		client_fd = accept(server_fd, (struct sockaddr *)&client_addr,
				   &client_addr_len);
		if (client_fd < 0) {
			LOG_ERR("%s console: accept() failed: %d", c->name, errno);
			continue;
		}

		handle_client(b, client_fd);

		close(client_fd);
	}

	/* Unreachable */
	close(server_fd);
}

uint16_t console_bridge_port(const struct console *c)
{
	return CONSOLE_BRIDGE_PORT + (c - consoles);
}

int console_bridge_init(void)
{
	int i;

	for (i = 0; i < NCONSOLE; i++) {
		struct bridge *b = &bridges[i];
		char name[24];

		b->c = &consoles[i];
		b->port = console_bridge_port(b->c);
		k_mutex_init(&b->lock);
		b->client_fd = -1;
		if (!b->c->ready)
			continue;

		k_thread_create(&b->daemon, daemon_stacks[i],
				K_THREAD_STACK_SIZEOF(daemon_stacks[i]),
				console_bridge_daemon_thread,
				b, NULL, NULL,
				CONSOLE_BRIDGE_PRIORITY, 0, K_NO_WAIT);

		snprintf(name, sizeof(name), "%s bridge", b->c->name);
		k_thread_name_set(&b->daemon, name);

		k_thread_create(&b->sender, sender_stacks[i],
				K_THREAD_STACK_SIZEOF(sender_stacks[i]),
				socket_send_thread,
				b, NULL, NULL,
				CONSOLE_BRIDGE_PRIORITY, 0, K_NO_WAIT);

		snprintf(name, sizeof(name), "%s send", b->c->name);
		k_thread_name_set(&b->sender, name);
	}

	return 0;
}
