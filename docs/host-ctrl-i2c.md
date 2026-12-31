# Host control protocol

WallaBMC supports a simple host control protocol over I2C transport. The host
is the controller (master) and the BMC is the target (slave) I2C device. The
host can issue commands to the BMC, and the BMC can raise notifications with
the host that it may respond. A UART transport of the same protocol should
also be feasible.

The I2C based control channel is described with the `wallabmc,host-ctrl-i2c`
node under the I2C bus with the name or alias `host-i2c`. Its `reg` is the target
address. An optional `host-alert-gpios` line tells the host that a notification
is pending.

## Transactions

Each command is an I2C write followed by a read after a repeated start, eg. one
`i2c_transfer()` or `I2C_RDWR` with two messages. A STOP will drop the command.

The host writes:

| Byte | Value |
|---|---|
| 0 | 0x77, the host-ctrl-i2c protocol byte |
| 1 | checksum: XOR of bytes 2 to the end |
| 2 | sequence number, chosen by the host |
| 3 | command byte |
| 4..N | command data (optional, depending on command) |

then reads:

| Byte | Value |
|---|---|
| 0 | the sequence number, echoed |
| 1..N | response payload (optional, depending on command) |
| N+1 | response byte |
| N+2 | checksum: XOR of every byte before it |

The response codes are:

| Code | Meaning |
|---|---|
| 0xf0 | ERROR: the command wasn't accepted, nothing was done |
| 0xf1 | SUCCESS |
| 0xf2 | FAILED: the command was accepted but didn't succeed |
| 0xf3 | INPROGRESS: the command was started, see STATUS |

If the protocol state machine encounters an error in the sequence, checksum,
invalid command number, or anything else, then, all read bytes are 0xf0
(including the sequence number, payload, checksum, etc).

Each transaction is identified with the initial 0x77 protocol byte. This
allows other protocols to potentially co-exist on the same I2C transport.

## Commands

| Command | Data | Response | Recorded for STATUS |
|---|---|---|---|
| 0x01 HELLO | requested capabilities | negotiated capabilities (the subset supported by both) | no |
| 0x02 STATUS | none | last sequence number; last status | no |
| 0x03 NOTIFY | bits to clear | pending bits before the clear | yes |
| 0x04 POWER | operation (1: off, 2: cycle) | none | yes |

**HELLO.** The host should send HELLO once on boot, to negotiate capabilities
and signal it is receptive to notifications. The negotiated capabilities are a
subset (and) of the bits supported by the host and bits supported by the BMC.
So far no capability bits are defined.

HELLO may clear notifications (NOTIFY bits), since a request may apply to
the host system software instance to which it was made (e.g., graceful reboot).
Something that requires host attention over a reboot may not clear the
notification or may re-raise it after HELLO.

**STATUS.** It returns the sequence number and response code of the last
command received by the BMC, not including HELLO or STATUS commands. Use it
to wait for long running commands, or when a response is lost or fails its
checksum. HELLO and STATUS commands can just be executed again in case of
lost or bad response.

These values may survive host reboots, and may read zeroes or other non-sensical
data before any command has been recorded.

**NOTIFY.** Returns BMC notifications as a bitmask in a byte, and may be used
by the host to clear sticky notification bits by setting those bits in the
command data byte.

The alert GPIO, if there is one, is asserted while any bit is set, which enables
the host to take interrupts on notification bits. If a host does not take
interrupts, it should poll using NOTIFY command at a reasonable interval (e.g.,
1Hz).

| Bit | Request |
|---|---|
| 0x01 | shut down gracefully |
| 0x02 | reboot gracefully |

Recommend reading the bits with a NOTIFY that clears none (data 0x00), then
clear those bits that will be acted on, then acting. Doing an initial read-clear
can lose bits if the transport is not reliable.

**POWER.** Performs host power operation defined by the data byte.
The POWER operation responds with INPROGRESS status when the operation has
been accepted and started, or FAILED for an error or unknown operation.
STATUS must be polled after POWER until it is no longer INPROGRESS before
any other command is issued. Success generally should not be seen since the
host will have been powered off or cycled, but failure may be followed
by other commands.

## Examples

With Linux i2c-tools on host bus 1, the sequence numbers counting from 1:

```
# HELLO: capabilities 0x00, SUCCESS
i2ctransfer -y 1 w5@0x20 0x77 0x00 0x01 0x01 0x00 r4
0x01 0x00 0xf1 0xf0

# NOTIFY, clearing nothing: shutdown requested since HELLO (0x01)
i2ctransfer -y 1 w5@0x20 0x77 0x01 0x02 0x03 0x00 r4
0x02 0x01 0xf1 0xf2

# NOTIFY, clearing 0x01
i2ctransfer -y 1 w5@0x20 0x77 0x01 0x03 0x03 0x01 r4
0x03 0x01 0xf1 0xf3

# POWER off: INPROGRESS
i2ctransfer -y 1 w5@0x20 0x77 0x01 0x04 0x04 0x01 r3
0x04 0xf3 0xf7

# STATUS: command 0x04 INPROGRESS, SUCCESS
i2ctransfer -y 1 w4@0x20 0x77 0x07 0x05 0x02 r5
0x05 0x04 0xf3 0xf1 0x03
```

Zephyr's `i2c read` shell command writes at most 4 bytes before reading,
so from a Zephyr board only STATUS fits, eg.
`i2c read <i2c-device> 20 77070502 5`.

## On the BMC

`power shutdown` and `power reboot` in the BMC shell set the NOTIFY bits,
as do Redfish's `GracefulShutdown` and `GracefulRestart` reset types. A
request is refused while the host is known to be off (Redfish answers 409
Conflict), since the host's HELLO when it next boots would discard it
unseen. Redfish lists the two types only when the host control target is
registered. The BMC doesn't wait for the host, or force it off if it
ignores the request.
