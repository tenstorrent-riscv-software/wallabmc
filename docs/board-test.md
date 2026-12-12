## Board validation

Bringing up a board means finding out whether each of the MCU's pins and
buses reaches what the schematic says, before any firmware feature is
blamed. WallaBMC has a test build for that, the `board-test` snippet,
and a script that drives it, `scripts/bringup/board-test.py`. The build adds
Zephyr's `gpio`, `i2c`, `spi` and `flash` shell commands to the BMC
shell, which reach any pin and bus by name, and the script runs through a
board's pins and buses with those commands, checking what the MCU can see
by itself and asking for hands where the other end of a signal is a
switch, a test point or a cable. The groups follow the Atlantis SLT
board bring-up plan's list, as far as the MCU reaches: what needs a
stand-in for the SoC at the socket, the FTDI paths to the SoC with one
fitted and the rails' voltages are not here.

The MCU's side is what this covers. A signal that ends at the SoC is
measured at the SoC's pads or socket pins, or driven there with a J-Link
or another probe, by whoever is at the bench; the script says where to
look and waits.

### The test build

```
west build --sysbuild -p -b atlantis_slt_mcu -- -Dwallabmc_SNIPPET=board-test
```

The snippet goes to the application image alone, named `wallabmc`: given
to every image, by `-S board-test` or `SNIPPET=board-test` in the
environment, it reaches MCUboot, which does not look under the
application for snippets and has no shell for it, and the build stops
there. CI builds it for the SLT as `atlantis_slt_mcu_test`.

What it adds, from `snippets/board-test/`:

- Every board: the `gpio` shell, and devices by their devicetree node
  labels, so `gpio get gpiod 15` reads PD15 and `i2c scan i2c2` scans
  the second I2C controller; the `kernel` shell, whose `kernel uptime`
  shows the `reset` check that the BMC booted again; and commands of WallaBMC's own,
  `CONFIG_APP_BOARD_TEST`: `jtag loop`, which drives a chain's line as
  the bit-bang does and reads it back on TDO, and `console loop`, which
  sends a pattern out of a host console's UART at any baud rate and
  reads it back on that UART or on another, each through a jumper or a
  wire at the far end of the link; `nor id`, a flash chip's JEDEC ID,
  size and sector; `nor fill` and `nor verify`, which erase a span of
  it, write a pattern and read it back, listing the sectors that fail;
  and `nor read`, which reads a SPI NOR at any clock rate and gives the
  CRC-32 of what came.
- The Atlantis boards: the `i2c` shell, with the PMIC bus controller
  `i2c4` enabled, and the `flash` shell with the boot flash
  MX25L12833F on the MCU's QUADSPI as `mx25l12833f`. The flash driver
  reads the chip's SFDP when it starts, before `main()` routes the
  muxes, so in this build the `BootFlash` hogs give the flash to the
  MCU from boot and `bmc` is its default route. **The SoC cannot boot
  from NOR under the test image** unless `BootFlash` is routed to
  `soc`, and `power on` logs a warning that it is off its host route;
  use the production image for a board with a SoC on it. The
  EVB's flash has not been checked against its schematic; the driver
  takes any chip whose SFDP it can read. A
  `board-test` partition, the flash's top 256 KiB, is where the check
  erases and writes: **the SoC's image must not reach it**. The host
  power sequencer logs each step at debug level, for the `power`
  check's order and timing.
- The Nucleo as Atlantis: the `flash` shell and the variant's SPI NOR
  on `spi1`, which its board document describes, its parameters read
  from the chip, with a `board-test` partition in its top 256 KiB above
  the DFU partitions. A Nucleo without the chip has no `nor_flash`
  device, which the `flash` and `spi` checks report. The `spi` shell is
  there too, for a transfer by hand.
- The Nucleo boards: the `i2c` shell, for the Arduino header's `i2c1`.

The shells drive pins behind the firmware's back. A pin reconfigured by
`gpio conf` loses the polarity and pull its driver gave it until that
driver configures it again, which for most is a reboot, and the mux
subsystem does not know when a select line has been made an input. The
script puts back what it changes; after working by hand, reboot the BMC.

### The script

```
scripts/bringup/board-test.py -k 192.168.1.5
scripts/bringup/board-test.py -k --only i2c,mux 192.168.1.5
scripts/bringup/board-test.py -k --batch 192.168.1.5
scripts/bringup/board-test.py --tty /dev/ttyUSB2
scripts/bringup/board-test.py --tty /dev/ttyUSB2 --only uart --far-tty usb/Host=/dev/ttyUSB6 --far-tty usb/RCPU=/dev/ttyUSB5
scripts/bringup/board-test.py --list --board atlantis_slt
```

It drives the BMC shell over the network, on the shell's websocket, or
over the BMC's console UART, given with `--tty` as `test-sd.py` takes
it: the SLT's MCU console is
FT4232 U42 channel C, the third `/dev/ttyUSB` the bridge makes, and a
Nucleo's is its ST-Link, `/dev/ttyACM0`. The tty needs no network, no
password and nothing beyond Python; `--baud` sets its rate when it is
not 115200, and a terminal left open on it will fight the script for the
shell's answers. Over the network it needs the `websockets` package, as
the other scripts do, the password from `-p`, `$WALLABMC_PASSWORD` or a
prompt, and `-k` to skip the certificate check.

The board is read from the BMC board target that `vpd show` prints, or
given with `--board` when that is not one the script knows. `--far-tty`
names a tty on the PC at the far end of a console's mux route, as
`usb/Host=/dev/ttyUSB6`: the SoC-side bridge on J71 makes four, its
channels C and D, the third and fourth, carrying the RCPU and Host
consoles, and a 3.3 V USB serial cable on J77 or J78 is the header
route's.

The checks come in groups, `--only` and `--skip` taking a comma
separated list of them:

| Group | What it does | Hands |
| --- | --- | --- |
| `read` | Reads each input and compares it with what an idle board shows: ID straps, power goods with the host off, the alert line, the button released. A line that depends on the host rails is reported, not judged. | The button, when asked |
| `sensor` | Reads the MCU's die temperature with `sensors show` and expects a bench's range. | None |
| `mux` | Routes each mux to every route it has and reads its select lines back as the firmware sees them, then puts the chosen route back. A mux a subsystem holds is skipped. | None |
| `switch` | Makes a DIP switch's select lines inputs and reads them while the operator sets the sections all ON, all OFF and one at a time, then drives them again and reapplies the route. | The switch |
| `drive` | Drives an output high and low, asking each time whether the other end shows it: the spare pins at their test points, the SoC reset at the slot's PERST#, which it inverts, a Nucleo's LED. Asks whether the SLT's status LED DS4 blinks as the firmware drives it. | A meter |
| `loop` | With two pins jumpered, drives one and reads the other, both ways. | A jumper |
| `external` | Reads an input, asks for it to be driven from the far end, the USB bridge's spare lines from a host PC with pyftdi, and reads it again. | A host PC on the bridge |
| `i2c` | Scans each bus and compares the addresses that answer with the devices the schematic puts there, then reads them: the TMP117's device ID and temperature, the EEPROM's first bytes, and on the PMIC bus, when the jumpers put the MCU on it, the MPM54304's vendor ID, MTP code and status, with no buck good with the host off, and the TPS62868s' fault flags. Then scans and reads again at 100 kHz, 400 kHz and 1 MHz, the speeds the STM32 takes: a device lost at or below the devicetree's speed fails, above it is reported, the devices not all being rated for it. The devicetree's speed is put back. Then takes the TMP117's high limit to 0 °C, which must assert its alert line within a conversion, and puts it back, which must clear it. | The jumpers, when asked |
| `flash` | Routes the boot flash to the MCU and reads its JEDEC ID, size and sector with `nor id`, against the ID the table expects. Then, once told to, erases, writes and reads back the first 4 KiB of its `board-test` partition with the flash shell's own test. | Enter, for the write |
| `spi` | Once told to, reads the first 4 KiB of the SPI NOR's `board-test` partition with `nor read`, 16 times at each of rising clock rates, 0.84 to 54 MHz on the STM32, whose SPI goes no faster, and expects the same CRC-32 throughout: the bus at rates the flash driver's fixed one never tries, and the first rate it fails at; a closing line says the highest rate it held. All ones or all zeros at the slowest rate, an erased partition or a chip not answering, is no sweep: the `flash` write or the fill below puts data there. Then, once told to, erases the whole chip with `nor fill`, writes a pattern of each word's address and a random seed, reads it all back with `nor verify`, and lists the sectors that failed to erase or write and those that read back wrong, with the first wrong byte. **Everything on the chip is lost**, the SoC's boot image included on the SLT, whose boot flash this is. | Enter, for each |
| `jtag` | With a chain's output jumpered to TDO at the socket pads, one line at a time, has `jtag loop` drive a pattern as the bit-bang does and read it back, and reports the rate. Then, with TDI jumpered to TDO and the chain's mux on `usb`, asks for TDI to be driven from the SoC-side bridge with pyftdi, as the table's comment shows, and whether TDO followed: the bridge's half of the mux. | A jumper, moved four times, then the bridge on J71 |
| `uart` | With a host console's UART looped at the socket pads, TX to RX, has `console loop` send 4 KiB, as 16 patterns of 256 bytes, and read it back at each baud rate from 9600 or 115200 to 6 Mbaud: the devicetree's rate must work, the rest say where the path gives out, and a closing line says the highest rate it held. Then, with the two consoles wired to each other, TX to the other's RX, sends from each and reads back on the other at each rate: a receiver against the other transmitter's clock, which a loopback never is, so a baud rate off on one UART shows. Skipped when a loopback failed. Then, with the same jumper and the `Uart` mux on `usb` and on `header`, sends 4 KiB out of a tty on the PC, the SoC-side bridge's channel or a serial cable on the header, and reads it back there at each rate up to 3 Mbaud: the halves of the mux a loopback through the BMC never crosses. Each tty is named with `--far-tty`, and the loop is skipped without it. | A jumper, then two wires, then the bridge on J71 and a serial cable |
| `reset` | Has the operator press the MCU's reset button while it watches the uptime: the shell must go away, and come back, over the console or the network alike, with an uptime shorter than the wait. Runs after the rest, the shell being lost and found again. | The button |
| `power` | Reads the host reset, the power goods and the handshakes with the host off, then runs `power on`: the sequencer's step log must name every rail in order, and is timed; the pins are read again, and the PMICs' status registers, the MPM54304's power good a buck and the TPS62868s' fault flags; the operator grounds TJ_MAX at its SoC side, where the shifter's pull-up holds it high with no SoC, and then drives it high, the rising edge of which must power the host off, or `power off` runs; the pins and PMICs are read once more, and the host is powered off at the end whichever stage fails. Needs 12 V, J17 at 2-5 and the socket empty, or a SoC meant to run. | The confirmation, the PMIC jumpers, a 1.8 V drive on TJ_MAX |

Each check starts with a line saying what it tests and what the operator
does, and each of its steps ends with a `PASS`, `FAIL`, `SKIP` or `INFO`
line saying what it saw. A step that needs hands says what to do and
waits for Enter, or asks what the meter or the LED shows and takes `y`
or `n`, as pressed; `s` skips the step, and `--batch` skips them all,
for a run with nobody at the bench. A step that fails does not stop the
check: the next step says more, a pin that moves the wrong way being
inverted and one that does not move being the wrong pin. The exit
status is 1 when any step failed.

```
Testing GPIO PA0: driven high and low. Probe test point M24.
  >> PA0 is driven high: is test point M24 high? [y/n, or s to skip] y
PASS: GPIO PA0 driven high, test point M24 is high.
  >> PA0 is driven low: is test point M24 low? [y/n, or s to skip] y
PASS: GPIO PA0 driven low, test point M24 is low.
Testing input PC13: user button B1, high while pressed, pull-down on the board.
  >> Do not press B1 while you press Enter [Enter, or s to skip]
PASS: input PC13 reads 0 while B1 is released.
  >> Hold B1 while you press Enter [Enter, or s to skip]
PASS: input PC13 reads 1 while B1 is held.
```

What it does not cover: the rails' voltages, which the `power` group
sees only through the power goods and the PMICs' status registers (the
bring-up checklist in the board's `doc/hardware.rst` has the meter
steps); the SD slots, being brought up
separately; the straps and jumpers with no path to the MCU, the SLT's
J42 boot mode among them; the Ethernet, which the BMC being reachable
shows; and anything past the MCU's pins.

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
mux BootFlash bmc
flash read mx25l12833f 0 32
flash_map list                     # the partitions, board-test among them
flash test mx25l12833f fc0000 1000 1   # erase, write and verify 4 KiB there
nor id mx25l12833f                 # JEDEC ID c2 20 18, 16777216 bytes in sectors of 4096
nor fill mx25l12833f 0 16777216 0x1234   # erase it all and write the pattern of seed 0x1234: minutes, a line a MiB
nor verify mx25l12833f 0 16777216 0x1234 # read it all back: the sectors wrong, and the first wrong byte
jtag loop Ascalon tdi 1000         # TDI jumpered to TDO: bits, wrong ones, time
console loop Host 3000000 256 Host 16   # TX jumpered to RX: 16 x 256 bytes sent and back at 3 Mbaud
console loop Host 115200 64 RCPU   # Host TX wired to RCPU RX: read back on the RCPU console
power on                           # the step log follows, at debug level
i2c read i2c4 68 12 1              # MPM54304 status: a power good a buck in the top nibble
gpio get gpiog 0                   # TJ_MAX_3V3
nor read nor_flash 54000000 0xfc0000 4096 16   # the NOR's test partition at 54 MHz, 16 times: CRC-32 of 4 KiB
spi transceive nor_flash 9f 00 00 00   # its JEDEC ID in RX bytes 1 to 3, by hand
```

`gpio conf` takes `i` or `o`, then `u` or `d` for a pull, `l` for active
low and `0` or `1` for an output's first value. `i2c read` takes the
address and register in hex and the count in hex too.
