/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * The board's signal muxes, the wallabmc,mux nodes of the devicetree.
 * Each is put on its saved route at boot, or its default when none is
 * saved, and the mux shell command and Redfish move it. The routes off
 * their default are saved together in the configuration as "<mux>=<route>"
 * lines, by the muxes' labels, so a saved route survives the nodes being
 * reordered, one for a mux the board no longer has is dropped, and a mux
 * left alone follows a change of its default.
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(muxes, LOG_LEVEL_INF);

#include <zephyr/drivers/mux.h>
#include <zephyr/shell/shell.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>

#include "muxes.h"
#include "config.h"
#include "main.h"

#define MUX_ROUTES(node)	UTIL_CAT(mux_routes_, DT_DEP_ORD(node))

#define MUX_ROUTE_DEFINE(node, prop, idx) {					\
	.name = DT_PROP_BY_IDX(node, mux_state_names, idx),			\
	.dev = MUX_STATE_DT_DEV_GET_BY_IDX(node, idx),				\
	.state = MUX_STATE_DT_GET_BY_IDX(node, idx),				\
},

/* Every route on the one controller: a change sets its lines, and no other's */
#define MUX_ROUTE_ASSERT(node, prop, idx)					\
BUILD_ASSERT(DT_SAME_NODE(DT_PHANDLE_BY_IDX(node, prop, idx), DT_PHANDLE_BY_IDX(node, prop, 0)), \
	     DT_NODE_PATH(node) ": the routes of a mux on one controller");

#define MUX_ROUTES_DEFINE(node)							\
BUILD_ASSERT(DT_PROP_LEN(node, mux_states) == DT_PROP_LEN(node, mux_state_names), \
	     DT_NODE_PATH(node) ": one name per route");			\
BUILD_ASSERT(DT_PROP_LEN(node, mux_states) + DT_PROP(node, off_state) <= MUX_ROUTES_MAX, \
	     DT_NODE_PATH(node) ": at most " STRINGIFY(MUX_ROUTES_MAX) " routes, off among them"); \
DT_FOREACH_PROP_ELEM(node, mux_states, MUX_ROUTE_ASSERT)			\
BUILD_ASSERT(!DT_PROP(node, off_state) ||					\
	     DT_NODE_HAS_PROP(DT_PHANDLE_BY_IDX(node, mux_states, 0), enable_gpios), \
	     DT_NODE_PATH(node) ": off-state needs enable-gpios on the controller"); \
MUX_STATE_DT_SPEC_DEFINE_ALL(node)						\
static const struct mux_route MUX_ROUTES(node)[] = {				\
	DT_FOREACH_PROP_ELEM(node, mux_states, MUX_ROUTE_DEFINE)		\
};

DT_FOREACH_STATUS_OKAY(wallabmc_mux, MUX_ROUTES_DEFINE)

#define MUX_DEFINE(node) {							\
	.name = DT_PROP(node, label),						\
	.routes = MUX_ROUTES(node),						\
	.nroutes = ARRAY_SIZE(MUX_ROUTES(node)),				\
	.default_route = DT_PROP_OR(node, default_route, NULL),			\
	.off = DT_PROP(node, off_state),						\
	.route = -1,								\
},

struct mux muxes[NMUX] = {
	DT_FOREACH_STATUS_OKAY(wallabmc_mux, MUX_DEFINE)
};

/* Over a route change and its saving */
static K_MUTEX_DEFINE(muxes_lock);

struct mux *mux_find(const char *name)
{
	for (int i = 0; i < NMUX; i++) {
		if (!strcmp(muxes[i].name, name))
			return &muxes[i];
	}
	return NULL;
}

int mux_route_count(const struct mux *m)
{
	return m->nroutes + (m->off ? 1 : 0);
}

const char *mux_route_name(const struct mux *m, int i)
{
	return i == m->nroutes ? "Off" : m->routes[i].name;
}

static int route_index(const struct mux *m, const char *name)
{
	for (int i = 0; i < mux_route_count(m); i++) {
		if (!strcmp(mux_route_name(m, i), name))
			return i;
	}
	return -1;
}

static int default_index(const struct mux *m)
{
	int i = m->default_route ? route_index(m, m->default_route) : 0;

	return i < 0 ? 0 : i;
}

const char *mux_route(const struct mux *m)
{
	return m->route < 0 ? NULL : mux_route_name(m, m->route);
}

const char *mux_default_route(const struct mux *m)
{
	return mux_route_name(m, default_index(m));
}

/*
 * Put the lines on route i, or open the mux for off. A mux with an off
 * state is opened first: the controller sets its lines one at a time,
 * and they would rest between two routes on their way. Not when it is
 * on the route already.
 */
static int mux_lines(struct mux *m, int i)
{
	const struct mux_route *r;
	int rc;

	if (m->off && m->route != i) {
		r = &m->routes[0];
		rc = mux_control_disconnect(r->dev, r->state->control);
		if (rc)
			return rc;
	}
	if (i == m->nroutes)
		return 0;
	r = &m->routes[i];
	return mux_state_apply(r->dev, r->state);
}

static int mux_apply(struct mux *m, int i)
{
	const char *route = mux_route_name(m, i);
	int rc;

	rc = mux_lines(m, i);
	if (rc) {
		/* The driver sets the lines one at a time: they may be on no route now */
		LOG_ERR("%s: route %s failed: %d", m->name, route, rc);
		m->route = -1;
		return rc;
	}
	m->route = i;
	LOG_INF("%s: %s", m->name, route);

	return 0;
}

/* Save the routes that are off their default, or nothing when none is */
static int muxes_save(void)
{
	char buf[MUX_SAVED_MAX];
	size_t len = 0;

	for (int i = 0; i < NMUX; i++) {
		const struct mux *m = &muxes[i];
		int n;

		if (m->route < 0 || m->route == default_index(m))
			continue;
		n = snprintf(buf + len, sizeof(buf) - len, "%s=%s\n",
			     m->name, mux_route_name(m, m->route));
		if (n < 0 || len + n >= sizeof(buf))
			return -ENOSPC;
		len += n;
	}
	if (len == 0)
		return config_blob_delete(CONFIG_BLOB_MUX_ROUTES);

	return config_blob_write(CONFIG_BLOB_MUX_ROUTES, buf, len);
}

/* The saved routes, into wanted[]: a mux without one keeps -1 */
static void muxes_load(int wanted[NMUX])
{
	char buf[MUX_SAVED_MAX + 1];
	char *line, *next;
	ssize_t len;

	len = config_blob_read(CONFIG_BLOB_MUX_ROUTES, buf, MUX_SAVED_MAX);
	if (len < 0) {
		if (len != -ENOENT && len != -ENODEV)
			LOG_WRN("Saved routes not read: %zd", len);
		return;
	}
	buf[len] = '\0';

	for (line = buf; line && *line; line = next) {
		struct mux *m;
		char *route;
		int i;

		next = strchr(line, '\n');
		if (next)
			*next++ = '\0';
		route = strchr(line, '=');
		if (!route)
			continue;
		*route++ = '\0';
		m = mux_find(line);
		if (!m) {
			LOG_WRN("Saved route for no mux %s", line);
			continue;
		}
		i = route_index(m, route);
		if (i < 0) {
			LOG_WRN("%s: saved route %s does not exist", m->name, route);
			continue;
		}
		wanted[m - muxes] = i;
	}
}

int muxes_init(void)
{
	int wanted[NMUX];
	int rc = 0;

	for (int i = 0; i < NMUX; i++)
		wanted[i] = -1;
	muxes_load(wanted);

	for (int i = 0; i < NMUX; i++) {
		struct mux *m = &muxes[i];

		m->ready = true;
		for (int r = 0; r < m->nroutes; r++) {
			if (!device_is_ready(m->routes[r].dev)) {
				LOG_ERR("%s: mux controller of route %s not ready",
					m->name, m->routes[r].name);
				m->ready = false;
			}
		}
		if (m->off && route_index(m, "Off") < m->nroutes) {
			LOG_ERR("%s: a route named off beside the off state", m->name);
			m->off = false;
		}
		if (m->default_route && route_index(m, m->default_route) < 0)
			LOG_ERR("%s: default route %s does not exist", m->name, m->default_route);
		if (!m->ready) {
			rc = -ENODEV;
			continue;
		}
		/*
		 * The lines rest on the default route, hogged there where the SoC
		 * depends on the mux: taking it does not open the mux first. A
		 * default of Off is applied, whatever a hog connected.
		 */
		if (m->off && wanted[i] < 0 && default_index(m) < m->nroutes)
			m->route = default_index(m);
		if (mux_apply(m, wanted[i] >= 0 ? wanted[i] : default_index(m)))
			rc = -EIO;
	}

	return rc;
}

int mux_route_set(struct mux *m, const char *route)
{
	int i = route_index(m, route);
	int rc;

	if (i < 0)
		return -EINVAL;
	if (!m->ready)
		return -ENODEV;

	k_mutex_lock(&muxes_lock, K_FOREVER);
	rc = mux_apply(m, i);
	if (!rc)
		rc = muxes_save();
	k_mutex_unlock(&muxes_lock);

	return rc;
}

/* One line: the route, and the routes */
static void mux_show(const struct shell *sh, const struct mux *m)
{
	int route;

	k_mutex_lock(&muxes_lock, K_FOREVER);
	route = m->route;
	k_mutex_unlock(&muxes_lock);
	shell_fprintf(sh, SHELL_NORMAL, "%-12s %-10s of", m->name,
		      route < 0 ? "no route" : mux_route_name(m, route));
	for (int i = 0; i < mux_route_count(m); i++)
		shell_fprintf(sh, SHELL_NORMAL, " %s", mux_route_name(m, i));
	shell_fprintf(sh, SHELL_NORMAL, "\n");
}

static int cmd_mux(const struct shell *sh, size_t argc, char **argv)
{
	struct mux *m;
	int rc;

	if (argc == 1) {
		for (int i = 0; i < NMUX; i++)
			mux_show(sh, &muxes[i]);
		return 0;
	}

	m = mux_find(argv[1]);
	if (!m) {
		shell_error(sh, "No mux %s", argv[1]);
		return -ENOENT;
	}
	if (argc == 2) {
		mux_show(sh, m);
		return 0;
	}
	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = mux_route_set(m, argv[2]);
	if (rc == -EINVAL) {
		shell_error(sh, "%s has no route %s", m->name, argv[2]);
		mux_show(sh, m);
		return rc;
	}
	if (rc) {
		shell_error(sh, "%s: could not route to %s (err=%d)", m->name, argv[2], rc);
		return rc;
	}
	shell_print(sh, "%s: %s", m->name, argv[2]);

	return 0;
}

SHELL_CMD_ARG_REGISTER(mux, NULL,
		       "Board muxes: mux lists them, mux <mux> shows one, mux <mux> <route> routes it",
		       cmd_mux, 1, 2);
