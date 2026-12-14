/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __MUXES_H__
#define __MUXES_H__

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
	int route;				/* index of the route applied, -1 before any */
	bool ready;				/* every route's controller is */
};

#ifdef CONFIG_APP_MUXES
extern struct mux muxes[NMUX];

int muxes_init(void);
struct mux *mux_find(const char *name);
/* The routes, and off where the mux opens: how many, and the name of the i'th */
int mux_route_count(const struct mux *m);
const char *mux_route_name(const struct mux *m, int i);
/* The route a mux is on, or NULL before one is applied */
const char *mux_route(const struct mux *m);
/* The route a mux takes at boot when none is saved */
const char *mux_default_route(const struct mux *m);
/*
 * Put a mux on the route of that name and save it: -EINVAL for no such
 * route, -ENODEV for a mux whose controller was not ready at boot.
 */
int mux_route_set(struct mux *m, const char *route);
#else
static inline int muxes_init(void)
{
	return 0;
}
#endif

#endif /* __MUXES_H__ */
