# Board validation

Bringing up a board means finding out whether each of the MCU's pins and
buses reaches what the schematic says, before any firmware feature is
blamed. WallaBMC has a test build for that, the `test` variant of each
board, and a script that drives it, `scripts/bringup/board-test.py`. The
build adds Zephyr's `gpio` and `i2c` shells, which reach any pin and bus
by name, and commands of its own for the links to the host; the script
runs through a board's pins and buses with them,
checking what the MCU can see by itself and asking for hands where the
other end of a signal is a switch, a test point or a cable. The groups
follow the Atlantis SLT
board bring-up plan's list, as far as the MCU reaches: what needs a
stand-in for the SoC at the socket, the FTDI paths to the SoC with one
fitted and the rails' voltages are not here.

The MCU's side is what this covers. A signal that ends at the SoC is
measured or driven at its last pad before the socket, a level shifter's
1.8 V pin or a resistor, by whoever is at the bench, since the socket's
contacts are out of reach there; the script says where to look and
waits.

### The test build

```
west build --sysbuild -p -b atlantis_slt_mcu/stm32f746xx/test
```

Each board has a `test` variant, a board target of its own: the SLT's
above, `atlantis_evb_mcu/stm32f746xx/test`, whose shell is for typing commands
into, `board-test.py` having no profile for it, and
`nucleo_f767zi/stm32f767xx/atlantis/test`. Zephyr applies only the
files named for the target, the application's
`boards/<board>_test.conf` and `.overlay` and MCUboot's
`sysbuild/mcuboot/boards/<board>_test.*`, not the board's own, so each
test overlay includes its board's and each test conf repeats its board's
lines; MCUboot's are the board's alone, so the shells reach the
application image and no other. CI builds the three, as
`atlantis_slt_mcu_test`, `atlantis_evb_mcu_test` and
`nucleo_f767zi_atlantis_test`.

What the variants add, in `boards/*_test.conf`, `boards/*_test.overlay`
and `boards/tenstorrent/common/atlantis_test.dtsi`:

- Every board: the `gpio` shell, and devices by their devicetree node
  labels, so `gpio get gpiod 15` reads PD15 and `i2c scan i2c2` scans
  the second I2C controller; the `kernel` shell, whose `kernel uptime`
  shows the `reset` check that the BMC booted again; and commands of WallaBMC's own,
  `CONFIG_APP_BOARD_TEST`: `jtag loop`, which drives a chain's line as
  the bit-bang does and reads it back on TDO, and `console loop`, which
  sends a pattern out of a host console's UART at any baud rate and
  reads it back on that UART or on another, each through a jumper or a
  wire at the far end of the link; `console send` and `console recv`
  send the same pattern to, and await it from, a tty at the far end,
  one direction at a time. The writers' `sd hold` and `nor
  hold`, which keep the slot powered or the flash's mux at the BMC for
  a meter, are this build's too: the first step of the bring-up
  procedures [sd-slt.md](sd-slt.md) and [nor-slt.md](nor-slt.md), and
  the `interlock` test of their validation step, which the other build
  skips; their other steps run on either build.
- The Atlantis boards: the `i2c` shell, with the PMIC bus controller
  `i2c4` enabled, which on the EVB reaches its bus only after the
  R930-R933 rework its `doc/hardware.rst` describes, and an EEPROM the
  BMC can answer as on the SoC link `i2c1`, 256 bytes at 0x50, for an
  I2C master at the far end of the link to write and read through: the
  `i2c` group registers it for its far-end check and unregisters it
  after, the bus being the BMC's to drive otherwise. `BootFlash` and `SD` are not held-only here, so that
  the `mux` check can route them by hand; the hogs and the default
  route stay the board's, and the SoC boots from NOR under the test
  image as under the production one. The host power sequencer logs
  each step at debug level, for the `power` check's order and timing.
- The Nucleo boards: the `i2c` shell, for the Arduino header's `i2c1`,
  and the same EEPROM on it, for a master on D14 and D15.

The shells drive pins behind the firmware's back. A pin reconfigured by
`gpio conf` loses the polarity and pull its driver gave it until that
driver configures it again, which for most is a reboot, and the mux
subsystem does not know when a select line has been made an input. The
script puts back what it changes; after working by hand, reboot the BMC.

### The script

```
scripts/bringup/board-test.py --insecure http://192.168.1.5
scripts/bringup/board-test.py --only i2c,mux --insecure http://192.168.1.5
scripts/bringup/board-test.py --batch --insecure http://192.168.1.5
scripts/bringup/board-test.py --tty /dev/ttyUSB2
scripts/bringup/board-test.py --tty /dev/ttyUSB2 --only uart --far-tty USB/Host=/dev/ttyUSB6 --far-tty USB/RCPU=/dev/ttyUSB5
scripts/bringup/board-test.py --tty /dev/ttyUSB2 --only uart --far-tty BMC/Host=/dev/ttyACM0
scripts/bringup/board-test.py --tty /dev/ttyUSB2 --only external,jtag --ftdi U73A=ftdi://ftdi:4232h:FT1ABCDE/1 --ftdi U73B=ftdi://ftdi:4232h:FT1ABCDE/2
scripts/bringup/board-test.py --tty /dev/ttyUSB2 --test "i2c1 (I2C2" --far-i2c i2c1=ftdi://ftdi:232h/1
scripts/bringup/board-test.py --status slt-7.json --insecure http://192.168.1.5
scripts/bringup/board-test.py --list
```

It drives the BMC shell over the network, on the shell's websocket, or
over the BMC's console UART, given with `--tty` as `test-sd.py` takes
it: the SLT's MCU console is
FT4232 U42 channel C, the third `/dev/ttyUSB` the bridge makes, and a
Nucleo's is its ST-Link, `/dev/ttyACM0`. The tty needs no network, no
password and nothing beyond Python; `--baud` sets its rate when it is
not 115200, and a terminal left open on it will fight the script for the
shell's answers. Over the network it needs the `websockets` package, as
the other scripts do, and the password from `-p`, `$WALLABMC_PASSWORD` or
a prompt. The test build serves plain HTTP, no TLS, the TLS heap and
sessions being RAM the build needs for its own, so a bare
address is taken as https when port 443 answers and as http when port
80 alone does, which needs `--insecure`: the password then crosses the
network in the clear, which the console UART, `--tty`, does not. A
build that serves HTTPS is taken as https, with `-k` to skip the
certificate check, but the script needs the test variant's `gpio` shell
and exits at the start without it.

The board is read from the BMC board target that `vpd show` prints, or
given with `--board` when that is not one the script knows. `--far-tty`
names a tty on the machine running the script at the far end of a console's mux route, as
`USB/Host=/dev/ttyUSB6`: the SoC-side bridge on J71 makes four, its
channels C and D, the third and fourth, carrying the RCPU and Host
consoles, and a 3.3 V USB serial cable on J77 or J78 is the header
route's. `BMC/Host=/dev/ttyACM0` is a tty at the console's own far
end, its shifter's 1.8 V pins, with the mux on the BMC: a J-Link's
VCOM port with VTref on DVDD_1V8, or a 1.8 V serial cable, which the
BMC sends to and receives from. `--ftdi NAME=URL` names a USB bridge
channel on the machine running the script with its pyftdi URL,
`U73A=ftdi://ftdi:4232h:SERIAL/1` for channel A of the SoC-side bridge
with that serial number, `/2` for channel B, `U42A` for the MCU-side
bridge's: the script then drives the channel's lines itself, in
pyftdi's bitbang mode with the chosen bit an output and no other, where
the prompts would ask for a one-liner, and reads TDO on it for the
`jtag` group. `--far-i2c i2c1=URL` names an I2C master on the machine
running the script at the far end of the SoC link, an FTDI in pyftdi's
I2C mode: AD0 to SCL, AD1 and AD2 to SDA, and AD7 to SCL as well, for
the clock stretching the STM32 does while its interrupt takes a byte,
at the link's own level, 1.8 V through U67 on the SLT, which an FT232H
gives with its VCCIO at 1.8 V. A check whose far end is a device named
this way runs without an operator, under `--batch` too, when nothing
else needs hands. `--scope-channels N` says how many channels the
oscilloscope has for the rails check, four unless said: the reference
rail and N-1 others a pass.

The checks come in groups, `--only` and `--skip` taking a comma
separated list of them:

| Group | What it does | Hands |
| --- | --- | --- |
| `read` | Reads each input and compares it with what an idle board shows: ID straps, power goods with the host off, the alert line, the button released. A line that depends on the host rails is reported, not judged. | The button, when asked |
| `sensor` | Reads the MCU's die temperature with `sensors show` and expects a bench's range. | None |
| `mux` | Routes each mux to every route it has and has the operator read its select lines with a meter where they reach the mux, the chip's select pins on the SLT, the active-low enables inverted, and the Arduino pins on a Nucleo, then puts the chosen route back; with nobody at the bench the lines are read back as the firmware sees them, which only says the MCU drives its own pins. The SLT's UART mux is not here: the `uart` checks drive it to each endpoint. A mux a subsystem holds is skipped, and the SD slot's, whose part runs on a host rail, is checked with the first three rails held (`power hold MPM54304_EN`, the host in reset), so the host stays off; see below. | A meter |
| `switch` | Makes a DIP switch's select lines inputs and reads them while the operator sets the sections all ON, all OFF and one at a time, then drives them again and reapplies the route. | The switch |
| `drive` | Drives an output high and low, asking each time whether the other end shows it: the spare pins at their test points, the SoC reset at the slot's PERST#, which it inverts, a Nucleo's LED. Asks whether the SLT's status LED DS4 blinks as the firmware drives it, and, with the reset released, for SYS_RSTN to be asserted from the SoC-side bridge's DTR# line, by the operator with pyftdi or by the script when `--ftdi U73A=URL` names the channel, and seen low at the socket. | A meter |
| `loop` | With two pins connected, drives one and reads the other, both ways. | A connection |
| `external` | Reads an input, asks for it to be driven from the far end, a USB bridge's spare line, with pyftdi, and reads it again; with the channel named by `--ftdi` it drives the line itself, and reads the input once more with the line released. | A computer on the bridge's USB |
| `i2c` | Scans each bus and compares the addresses that answer with the devices the schematic puts there, then reads them: the TMP117's device ID and temperature, the EEPROM's first bytes, and on the PMIC bus, when the jumpers put the MCU on it, the MPM54304's vendor ID, MTP code and status, with no buck good with the host off, and the TPS62868s' fault flags. Then scans and reads again at 100 kHz, 400 kHz and 1 MHz, the speeds the STM32 takes: a device lost at or below the devicetree's speed fails, above it is reported, the devices not all being rated for it. The devicetree's speed is put back. Then takes the TMP117's high limit to 0 °C, which must assert its alert line within a conversion, and puts it back, which must clear it. Then, with an I2C master on the machine running the script at the SoC side of the link's shifter, named with `--far-i2c i2c1=URL`, makes the BMC a 256-byte EEPROM on the link, `i2c target register`, and from the master scans the bus, which must find the BMC at 0x50 and nothing else, writes 16 bytes to it and reads them back, twice over and from an offset, at 100 kHz and at 400 kHz, then unregisters it: both lines, both directions, through the shifter. | The jumpers, when asked; a 1.8 V I2C master at U67 |
| `jtag` | With a chain's output connected to TDO at their shifters' 1.8 V pins, one line at a time, has `jtag loop` drive a pattern as the bit-bang does and read it back, and reports the rate. Through the same connection, with the chain's mux on `USB`, the SoC-side bridge's half of the mux: with its channel named by `--ftdi U73A=URL` or `U73B=URL`, the script drives the line from the bridge in pyftdi's bitbang mode and reads TDO there, high and low, for each of the four lines; without it, with TDI left on TDO, asks for TDI to be driven from the bridge with the one-liner in the table's comment, and whether TDO followed. | A connection, moved four times, the bridge on J71 driving through each, or the operator through the last |
| `uart` | With a host console's UART looped at its shifter's 1.8 V pins, TX connected to RX, has `console loop` send 4 KiB, as 16 patterns of 256 bytes, and read it back at each baud rate from 9600 or 115200 to 6 Mbaud: the devicetree's rate must work, the rest say where the path gives out, and a closing line says the highest rate it held. Then, with a tty on the machine running the script at the same pins in place of the loop, named with `--far-tty BMC/Host=DEV`, has `console send` send the 4 KiB to it and `console recv` await the 4 KiB sent from it, at each rate up to 3 Mbaud, each direction on its own, with a closing line each. Then, with the loop again and the `UART` mux on `USB` and on `Header`, sends 4 KiB out of a tty on the machine running the script, the SoC-side bridge's channel or a serial cable on the header, and reads it back there at each rate up to 3 Mbaud: the halves of the mux a loopback through the BMC never crosses. Then, with the mux put on `BMC`, nothing must come back: the mux switches. Each tty is named with `--far-tty`; without it the operator opens the tty in a terminal, with local echo off, and says whether typed characters come back, on the route and then off it. Last, with the two consoles connected to each other, TX to the other's RX, sends from each and reads back on the other at each rate: a receiver against the other transmitter's clock, which a loopback never is, so a baud rate off on one UART shows. | A connection, then a 1.8 V tty at the same pins, then the connection again with the bridge on J71 and a serial cable, then two connections |
| `reset` | Has the operator press the MCU's reset button while it watches the uptime: the shell must go away, and come back, over the console or the network alike, with an uptime shorter than the wait. Runs after the rest, the shell being lost and found again, and only with auto power-on off in the BMC's configuration, since a BMC that boots with it on powers the host on. | The button |
| `power` | Reads the host reset, the power goods and the handshakes with the host off, then runs `power on`: the sequencer's step log must name every rail in order, and is timed; the pins are read again, and the PMICs' status registers, the MPM54304's power good a buck and the TPS62868s' fault flags; the operator measures the handshakes at the SoC's balls and PG_PH1 at the MCU; the operator grounds TJ_MAX at its SoC side, where the shifter's pull-up holds it high with no SoC, and then drives it high, the rising edge of which must power the host off, or `power off` runs; the pins and PMICs are read once more, and the host is powered off at the end whichever stage fails. Needs 12 V, J17 at 2-5 and the socket empty, or a SoC meant to run. Then puts the rails themselves on an oscilloscope, the SLT's twelve, where the regulators' outputs can be reached: P5V, the first up and the last down, on channel 1 as the trigger in every pass, and the others on the scope's remaining channels, `--scope-channels` of them in all, a pass at a time. Each pass powers the host on, single shot on P5V rising, and asks for each rail's settled voltage, judged against its nominal to 5 %, and whether the rails rose in the sequencer's order with no dip or overshoot; powers off on P5V falling, and asks whether every rail fell, P5V last; and powers on again for the trip, channel 1 moved to TJ_MAX's far side as the trigger, which the operator grounds and drives high, and asks whether the rails fell within milliseconds of the edge. Whatever the operator notes of the timing is kept with the results, and the enables' own times from the log are printed beside them. | The confirmation, the PMIC jumpers, a 1.8 V drive on TJ_MAX; a scope, its probes moved a pass at a time |

A check that needs a host rail with the host off, the SoC-side level
shifters' DVDD_1V8 or the SD slot's DVDD_3V3, has the script hold the
power sequence up to step 3 with `power hold MPM54304_EN`, the host in
reset, as the SD writer borrows them; the rails are released before the
`power` and `reset` groups and at the end; a check that is all hands is
skipped by `--batch` before the rails are held for it. The host reads as
off meanwhile, and power on and off are refused, as for any borrower;
before the first hold the script exits unless `power state` says off, so
`power off` first, and a run begins by releasing rails a run that did
not finish left held, which the host reads as off through. The checks
run in that order in the table, the PMIC bus read before the hold, with
its bucks off.

Each check starts with a rule, a `Test:` line naming it, and a line
for each thing the operator does, in order; each of its steps ends with
a `PASS`, `FAIL`, `SKIP` or `INFO` line saying what it saw. A step that
needs hands says what to do and waits for Enter, or asks what the meter
or the LED shows and takes `y` or `n`, as pressed; `s` skips the step,
and `--batch` skips them all, for a run with nobody at the bench. A
step that fails does not stop the check: the next step says more, a pin
that moves the wrong way may have the wrong polarity in the devicetree,
and one that does not move may be the wrong pin. The exit status is 1
when any step failed. `--list` prints the checks' headings alone.

A board's validation is seldom one sitting, so the results are kept
across runs in a status file, `status.json` unless `--status FILE` says
otherwise. The file, JSON, is one board's, and one BMC's: it holds the
BMC UUID `vpd show` gives, which the firmware derives from the STM32's
unique device ID, and a run on another BMC is refused. It holds each
run, when, what it was asked to run, a note, and under each check's
title the result and lines the check gave. A run starts by saying what
it is on, the board, its target and UUID, the time, and the file's runs
so far, and where the checks stand: never run, passed in some run, or
never passed, with the last result a fail or a skip. Then it asks what
to do: `0` shows each check's standing, `1` runs every check again, `2`
the checks that have never passed, `3` those of them not skipped last
time, so a skipped hands-on check is not asked for again, `4` lists
every check numbered and takes numbers and ranges, as `3 5 8-10`, and
Enter repeats what the last run did, the same picks when it picked. `--all` and `--test PATTERN`
answer from the command line, as `--test "console Host"` is the three
Host console checks, and `--batch`, or no terminal, takes the
never-passed ones.

The run's results stay in memory until its end, which gives the counts,
asks whether to keep the run, `n` forgetting it, and for a note on it,
Enter for none. Ctrl-C at any point stops the run after the check in
hand, releases the rails, and makes the same offer for the results so
far, which the file then marks as a run stopped short; a second Ctrl-C,
at the offer or before it, quits with the file untouched. `--batch`
keeps without asking. `--list` shows the runs and where each check
stands, with its last result and when, or the checks' headings when
there is no file yet.

```
--------------------------------------------------------------------------------
Test: GPIO PE11 (D5) driven high and low.
* Put a meter on CN10 D5
  >> PE11 is driven high: is CN10 D5 high? [y/n, or s to skip] y
PASS: GPIO PE11 driven high, CN10 D5 is high.
  >> PE11 is driven low: is CN10 D5 low? [y/n, or s to skip] y
PASS: GPIO PE11 driven low, CN10 D5 is low.
--------------------------------------------------------------------------------
Test: input PC13 (user button B1), expected 0.
* Leave B1 released until asked
* Hold B1 when asked, and let it go once its reading prints (held ten seconds, it clears the BMC's settings and reboots it)
  >> Leave B1 released, then press Enter [Enter, or s to skip]
PASS: input PC13 reads 0 while B1 is released.
  >> Hold B1 and press Enter, then let it go [Enter, or s to skip]
PASS: input PC13 reads 1 while B1 is held.
--------------------------------------------------------------------------------
```

What it does not cover: the rails' voltages and ramps by any means but
the operator's reading of a scope, the `power` group's own view being
the power goods and the PMICs' status registers (the bring-up
checklist in the board's `doc/hardware.rst` has the meter steps); the
SD card path, which `scripts/bringup/test-sd.py` brings up
([docs/sd-slt.md](sd-slt.md)), though the slot's mux and the card
detects are read here; the boot flash, which `scripts/bringup/test-nor.py`
validates through the writer ([docs/nor-slt.md](nor-slt.md)); the
straps and jumpers with no path to the MCU, the SLT's J42 boot mode
among them; the Ethernet, which the BMC being reachable shows, but not
its speed, errors or MAC; a write to the EEPROM; and anything past the
MCU's pins.

### Adding a board

The tables are at the end of `scripts/bringup/board-test.py`, one list of checks
a board, keyed by the board name `--board` takes, with the start of the
board target that selects it in `TARGETS`. A check names pins as the MCU
calls
them, `PD15`, with the signal name from the schematic, and says what an
idle board should show. The polarity of a line follows the devicetree:
an input is configured as its node has it, so that it reads as the
firmware sees it and keeps its polarity afterwards, and a mux's select
lines are read as the firmware drives them, so each must read the bit of
the route's state. A switch section says whether its line is the
active-low one, so the line is made an output of that polarity again.

### By hand

The same commands from the BMC shell, for a look at one thing:

```
gpio devices                       # the ports and their labels
sensors show                       # the MCU's die temperature
kernel uptime                      # milliseconds since the BMC booted
gpio conf gpiod 10 i               # PD10 an input, no pull
gpio get gpiod 10
gpio conf gpioa 0 o                # PA0 an output, low
gpio set gpioa 0 1
i2c scan i2c2
i2c read i2c2 49 0f 2              # TMP117 device ID, two bytes
i2c speed i2c2 3                   # 1 MHz; 1 is 100 kHz, 2 is 400 kHz (the devicetree's for I2C6)
i2c write i2c2 49 02 00 00         # TMP117 high limit to 0 C: PD3 asserts within a second
i2c write i2c2 49 02 60 00         # and back to 192 C; i2c read i2c2 49 01 2 clears the flags
i2c target register i2c1_target    # the BMC answers at 0x50 on i2c1 as a 256-byte EEPROM, for a master at the far end
i2c target unregister i2c1_target  # and is the bus's controller again
nor hold 300                       # the flash's mux at the BMC for five minutes, for a meter: nor-slt.md's first step
jtag loop Ascalon tdi 1000         # TDI jumpered to TDO: bits, wrong ones, time
console loop Host 3000000 256 Host 16   # TX jumpered to RX: 16 x 256 bytes sent and back at 3 Mbaud
console loop Host 115200 64 RCPU   # Host TX connected to RCPU RX: read back on the RCPU console
console send Host 115200 256 16    # 16 x 256 bytes out of the Host console, for a tty at its far end to read
console recv Host 115200 256 16    # and awaited from that tty, 2 s and their wire time: back, wrong, errors
power hold MPM54304_EN             # steps 1 to 3 up, the host in reset: DVDD_1V8 and DVDD_3V3 for the links and the SD slot
power release                      # and down again
power on                           # the step log follows, at debug level
i2c read i2c4 68 12 1              # MPM54304 status: a power good a buck in the top nibble
gpio get gpiog 0                   # TJ_MAX_3V3
```

`gpio conf` takes `i` or `o`, then `u` or `d` for a pull, `l` for active
low and `0` or `1` for an output's first value. `i2c read` takes the
address and register in hex and the count in hex too.
