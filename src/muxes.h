/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __MUXES_H__
#define __MUXES_H__

#include <errno.h>
#include <stdbool.h>
#include <zephyr/device.h>
#include <zephyr/devicetree.h>

/* Routes of one mux, bounded for the Redfish array of them */
#define MUX_ROUTES_MAX 8
/* The saved routes, "<mux>=<route>\n" lines, at most this long */
#define MUX_SAVED_MAX 255

#define NMUX DT_NUM_INST_STATUS_OKAY(wallabmc_mux)

struct mux_state;

struct mux_route {
	const char *name;
	const struct device *dev;
	const struct mux_state *state;
};

struct mux {
	const char *name;			/* the node's label */
	const struct mux_route *routes;
	int nroutes;
	const char *default_route;		/* its name, NULL for the first */
	bool off;				/* opens: off is a choice beside the routes, and a change of route goes through it */
	const char *host_route;			/* the route the host needs, NULL when it needs none */
	bool held_only;				/* routed by its holders only: never by hand */
	int wanted;				/* index of the route chosen, saved or default; -1 before init */
	int route;				/* index of the route applied, -1 before any */
	const char *owner;			/* who holds the mux on a route of their own, NULL when nobody */
	bool ready;				/* every route's controller is */
};

#ifdef CONFIG_APP_MUXES
extern struct mux muxes[NMUX];

int muxes_init(void);
struct mux *mux_find(const char *name);
/* The routes, and off where the mux opens: how many, and the name of the i'th */
int mux_route_count(const struct mux *m);
const char *mux_route_name(const struct mux *m, int i);
bool mux_has_route(const struct mux *m, const char *route);
/* The route chosen for a mux, saved or default, or NULL before init */
const char *mux_route(const struct mux *m);
/* The route a mux's lines are on, or NULL before one is applied */
const char *mux_active_route(const struct mux *m);
/* Who holds the mux on a route of their own, or NULL */
const char *mux_owner(const struct mux *m);
/*
 * The route chosen, the one the lines are on and the holder, read together
 * under the one lock, so that a hold taken between them cannot show: NULL
 * where there is none.
 */
void mux_status(const struct mux *m, const char **route, const char **active, const char **owner);
/* The route a mux takes at boot when none is saved */
const char *mux_default_route(const struct mux *m);
/*
 * Whether the muxes let the host power on: -EBUSY while a subsystem
 * holds a mux with a host-route on another route; 0 otherwise, with a
 * warning logged for each such mux that the user has routed elsewhere.
 */
int muxes_host_power_check(void);
/*
 * Choose a route for a mux, put it on it and save it: -EINVAL for no such
 * route, -EBUSY while someone holds the mux, -EPERM for a mux routed by
 * its holders only, -ENODEV for a mux whose controller was not ready at
 * boot. A route made but not saved is logged, and 0 all the same: the mux
 * is where it was asked to be.
 */
int mux_route_set(struct mux *m, const char *route);
/*
 * Hold a mux on a route for a while, the owner being a name for the shell
 * and Redfish: -EINVAL for no such route, -EBUSY while another holds it,
 * -ENODEV for one whose controller was not ready at boot.
 * Not saved: the mux returns to the chosen route when released, and takes
 * it at boot. Release only a mux that is held: anything else is logged.
 */
int mux_hold(struct mux *m, const char *route, const char *owner);
void mux_release(struct mux *m);
#else
static inline int muxes_init(void)
{
	return 0;
}

static inline struct mux *mux_find(const char *name)
{
	return NULL;
}

static inline bool mux_has_route(const struct mux *m, const char *route)
{
	return false;
}

static inline const char *mux_active_route(const struct mux *m)
{
	return NULL;
}

static inline int muxes_host_power_check(void)
{
	return 0;
}

static inline int mux_hold(struct mux *m, const char *route, const char *owner)
{
	return -ENODEV;
}

static inline void mux_release(struct mux *m)
{
}
#endif

#endif /* __MUXES_H__ */
