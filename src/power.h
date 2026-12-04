/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __POWER_H__
#define __POWER_H__

#include <zephyr/devicetree.h>
#include <zephyr/sys/util.h>

int power_init(void);
int reset_init(void);
int power_auto_poweron(void);

/*
 * Host power operations. Each holds the host power lock for its whole
 * duration on the caller's thread (on a momentary-button board a press
 * is 200 ms, a force-off 6 s, a power cycle up to ~8 s) and returns
 * -EBUSY without touching the host when another operation is in
 * progress: tell the operator to retry rather than queue. Other
 * failures return -1 or a negative errno. power_reset() returns
 * -ENOTSUP when the board has power GPIOs but no reset line so callers
 * can fall back to power_cycle().
 */
int power_set_state(bool on);
int power_cycle(void);
int power_reset(void);
int power_force_off(void);

/*
 * What the BMC knows about host power: 1 on, 0 off, negative unknown
 * (-ENODATA on a momentary-button board with no host-power-good input,
 * otherwise the -errno of a failed read of that input). Level-driven
 * boards report the level they drive, inactive at every BMC boot;
 * momentary-button boards report the host-power-good input when the
 * board wires one. Callers treat every negative value as unknown.
 * Lock-free.
 */
int host_power_state(void);

/*
 * Lock host power on out while a borrower holds host hardware. Setting
 * it succeeds only when no power operation is in progress (-EBUSY) and
 * the host is off (-EPERM). Until it is cleared every power on returns
 * -EBUSY. Clearing never fails and may be done from another thread. Not
 * on a momentary-button board (-ENOTSUP): the button can be pressed
 * behind the BMC's back and its power-good input lags the press.
 */
int host_power_lockout(bool lockout);

/*
 * The rail of a wallabmc,power-rail node, which power.c defines, for a
 * list that is given to power_hold_rails()
 */
struct power_rail;
#define POWER_RAIL(node) UTIL_CAT(power_rail_, DT_DEP_ORD(node))
#define POWER_RAIL_DECLARE(node) extern const struct power_rail POWER_RAIL(node);
DT_FOREACH_STATUS_OKAY(wallabmc_power_rail, POWER_RAIL_DECLARE)

/*
 * For a borrower whose hardware is fed from host rails, which it lists
 * in the order they come up. Between host_power_lockout(true) and
 * host_power_lockout(false), bring up the count rails of the list with
 * the host held in reset, or take them down again (count 0, which does
 * nothing when none are held). Waits for a power operation in progress.
 * A rail that does not come up fails the call and takes every rail
 * down. While rails are held the host still reads as off and a power
 * off is refused with -EBUSY, so that it cannot cut the borrower's
 * power: release the rails before the lockout. -EPERM without the
 * lockout or with rails already held, -EINVAL for a rail that is not in
 * the power-on sequence, whose power off is what takes a rail down,
 * -ENOTSUP on a momentary-button board.
 */
int power_hold_rails(const struct power_rail *const *rails, unsigned int count);

/*
 * For the fatal error handler, where nothing may sleep or take a lock:
 * take down the rails that are held for a borrower, which has stopped
 * with everything else. A host that is on is left as it is.
 */
void power_panic(void);

#endif
