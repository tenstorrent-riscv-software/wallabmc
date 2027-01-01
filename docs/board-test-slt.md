# Atlantis SLT board tests: quick start

How to build and run the SLT's bring-up tests. The details are in
[board-test.md](board-test.md), [eeprom-slt.md](eeprom-slt.md),
[sd-slt.md](sd-slt.md) and [nor-slt.md](nor-slt.md).

Quick reference tables for jumpers, switches, ports, etc. are under "Controls,
connectors and test points" in the
[hardware reference](../boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst).
Lots of other AI slop in there can be safely ignored.

## What you need

- Python 3 with `pyserial` and `websockets`.
- SoC socket unpopulated.
- J31 jumper connected to enable `+12V_ATX`.
- STM32 ethernet connected (optional, tests can run without network).
- J17 jumper at 2-5 to give STM32 control of VCORE regulator enable.
- A USB-C cable on J39 (STM32 FTDI) to laptop for UART and SWD.
- For `sd` tests, a scratch card 64 MiB or larger in slot S2.

## Build and flash

Flash from the machine connected to FTDI.

```
west build --sysbuild -p -b atlantis_slt_mcu/stm32f746xx/test
west flash --runner openocd
```

This is the board test build. It adds the shell commands that the tests use,
and leaves some things out to save space, notably HTTPS.

## Network only operation

If the network comes up, subsequent firmware updates and board tests can be run
from the network (without USB-C connected). STM32 SWD debugging is not possible.

Without the J39 cable nothing pulls up the BMC console's receive line, and the
shell may take noise on it as typing. Until that has been measured on a board
(the bring-up checklist in
[bringup.rst](../boards/tenstorrent/atlantis_slt_mcu/doc/bringup.rst)), keep
J39 connected.

## Attach and setup

- When running board tests, no other clients should attach to or access the BMC
  tty, redfish, web UI, wallabmctl, firmware update scripts, etc.

- The BMC shell used to drive the tests is the third tty of the J39
  FTDI bridge, on Linux this may appear at `/dev/ttyUSB2`.

## Run

- Run scripts from the wallabmc repository root.

The test scripts drive tests by using the BMC's shell commands. The BMC shell is
accessed via FTDI tty or over a network websocket.

board-test.py is the main test script. It runs a sequence of tests and may
prompt for manual steps to set up a test or verify its results.

board-test.py maintains results in the status file that `--status` names
(`status.json` without it). A later run adds to the results. Skipped or
failing tests can be re-run without re-running everything (prompted when
the script starts). Each status file belongs to one BMC, checked by its UUID.
Give each board its own status file, `slt-7.json` in the examples.

To run over the console tty, `TTY` (e.g., `/dev/ttyUSB2` above):

```
scripts/bringup/board-test.py --status slt-7.json --tty TTY
```

To run over the network, `BMC` (e.g., BMC's network IP address),
and `PASS` (BMC's admin password):

```
scripts/bringup/board-test.py --status slt-7.json -p PASS -k BMC
```

The steps below use `--tty TTY`; `-p PASS -k BMC` works in its place. A run
over the network shows that the BMC's Ethernet works; if it gets no network,
see [Troubleshooting](#troubleshooting).

**1. Non-destructive tests.**

```
scripts/bringup/board-test.py --status slt-7.json --tty TTY --skip eeprom,sd,nor
```

This skips the tests of the EEPROM, the SD card and the NOR flash, which can be
long-running and overwrite data on those devices.

It starts by measuring the BMC's 8 MHz clock against this computer's, which
takes up to five minutes; run it with this computer's clock NTP-synchronised.

Optional, to test the SoC side of the links with no SoC (needs
`pyftdi`; the options are in [board-test.md](board-test.md)):

- `--ftdi U73A=URL --ftdi U73B=URL` lets the script drive the SoC-side
  USB bridge's lines itself.
- `--far-tty BMC/Host=DEV` puts a 1.8 V serial adapter at the Host
  console's pads, for both directions.
- `--far-i2c i2c1=URL` puts a 1.8 V FTDI I2C master at U67, for the
  SoC I2C link.

**2. EEPROM, SD card, NOR flash.**

These run the tests skipped in step 1. Data on the SD card in slot S2, the whole
NOR flash, and 4 bytes at the end of the EEPROM will be overwritten. The flash is
left blank: keep the host off until the boot images are written again.

Before first running these tests on a new board, read "Questions to ask first"
in [sd-slt.md](sd-slt.md) and [nor-slt.md](nor-slt.md).

```
scripts/bringup/board-test.py --status slt-7.json --tty TTY --only eeprom,sd,nor
```

**Test status.** `--list` shows each test and where it stands, from the status
file alone, with no tty or network. If the status file does not exist yet,
`--list` needs the board name, and just lists the tests:

```
scripts/bringup/board-test.py --status slt-7.json --list
scripts/bringup/board-test.py --status slt-7.json --list --board atlantis_slt
```

For holding the slot or the flash for a meter, and for the full SD and flash
validation in one run, use `scripts/bringup/test-sd.py` and
`scripts/bringup/test-nor.py` as [sd-slt.md](sd-slt.md) and
[nor-slt.md](nor-slt.md) describe.

## Troubleshooting

**No network.** The BMC's boot log on the console names the PHY address it
uses. `PHY (1) ID ...` is the PHY answering; `PHY (1) is down` after it is no
link: check the cable on J20. `No PHY found at address 1` is nothing answering:
older revisions of the DP83826E datasheet give its default address as 0. Set
`reg = <0x00>` on `eth_phy` (and name it `ethernet-phy@0`) in
`boards/tenstorrent/common/atlantis_mcu.dtsi`, then build and flash again. If
nothing answers at 0 either, check the PHY's supply, its reset (PE3) and its
MDIO lines (PA2 and PC1).
