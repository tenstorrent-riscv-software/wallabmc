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

/*
 * Host power operations. Each holds the host power lock for its whole
 * duration on the caller's thread (on a momentary-button board a press
 * is 200 ms, a force-off 6 s, a power cycle up to ~8 s).
 *
 * When another operation is in progress, a call with @wait true blocks
 * until it finishes; with @wait false it returns -EBUSY at once without
 * touching the host, and the caller should tell the operator to retry.
 *
 * Other failures return -1 or a negative errno. power_reset() returns
 * -ENOTSUP when the board has power GPIOs but no reset line so callers
 * can fall back to power_cycle().
 *
 * A power on also returns -EBUSY while host power is locked out, see
 * host_power_lockout().
 * A power off also returns -EBUSY while host rails are held, see
 * power_hold_rails().
 */
int power_auto_poweron(bool wait);
int power_set_state(bool on, bool wait);
int power_cycle(bool wait);
int power_reset(bool wait);
int power_force_off(bool wait);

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
 * Refuse host power on while a borrower holds host hardware. A borrower
 * is code that uses host hardware while the host is off.
 *
 * host_power_lockout(true) takes the lockout. Every power on then
 * returns -EBUSY until host_power_lockout(false), which never fails
 * and may be called from another thread.
 *
 * Returns 0, -EBUSY if a power operation is in progress or another
 * borrower has the lockout, -EPERM if the host is not off, -ENOTSUP on
 * a momentary-button board. That board's button can be pressed behind
 * the BMC's back and its power-good input lags the press.
 */
int host_power_lockout(bool lockout);

/*
 * POWER_RAIL(node) names the struct power_rail of a wallabmc,power-rail
 * node. power.c defines one per node. A caller of power_hold_rails()
 * builds its list from their addresses.
 */
struct power_rail;
#define POWER_RAIL(node) UTIL_CAT(power_rail_, DT_DEP_ORD(node))
#define POWER_RAIL_DECLARE(node) extern const struct power_rail POWER_RAIL(node);
DT_FOREACH_STATUS_OKAY(wallabmc_power_rail, POWER_RAIL_DECLARE)

/*
 * Power a borrower's hardware from host rails while the host is off.
 * Call it between host_power_lockout(true) and
 * host_power_lockout(false).
 *
 * With count > 0, bring up rails[0] to rails[count - 1] in that order,
 * with the host held in reset. If a rail does not come up, every rail
 * is taken down again and the call fails. With count 0, take the held
 * rails down, or do nothing if none are held. Take the rails down
 * before host_power_lockout(false). The call waits for a power
 * operation in progress.
 *
 * The host still reads as off while rails are held. A power off
 * returns -EBUSY then, because it would cut the borrower's power.
 *
 * Returns 0, -EPERM without the lockout, if rails are already held or
 * after a power off that failed, -EINVAL if a rail is not in the
 * power-on sequence (only that sequence's power off takes rails down),
 * -ENOTSUP on a momentary-button board or a board without a reset
 * line, where nothing would hold the host in reset, or the negative
 * errno of a rail that did not come up or could not be taken down.
 */
int power_hold_rails(const struct power_rail *const *rails, unsigned int count);

/*
 * Take down the rails held for a borrower. The fatal error handler
 * calls it, so it must not sleep or take a lock. The borrower has
 * stopped with everything else. A host that is on is left as it is.
 */
void power_panic(void);

#endif
