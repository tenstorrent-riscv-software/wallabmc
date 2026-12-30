# A NUCLEO-F756ZG as the Atlantis SLT boot flash: wiring, build, test and measurements

The BMC can write an image to the host's boot flash while the host is
off ([Writing the boot flash](../README.md#writing-the-boot-flash) in
the README). On the SLT that flash is on the board, behind a mux. On a
NUCLEO-F756ZG standing in for the SLT there is no flash and no mux. So
a W25Q128 SPI NOR module is jumper-wired to the same MCU pins: six
leads and a second ground, and no soldering. The flash's node needs no
overlay for that. The writer and its test,
[scripts/bringup/test-nor.py](../scripts/bringup/test-nor.py), ran on
this bench on 2026-12-11, when the writer still drove the mux lines
itself, and earlier forms of both in November 2026.

This page is about that bench. To validate the boot flash path of an
Atlantis SLT board, see [nor-slt.md](nor-slt.md). The Nucleo's own
builds have no boot flash writer:
[nucleo_f7.md](../boards/nucleo_f7.md).

Contents:

1. [Wiring table](#1-wiring-table)
2. [Rules](#2-rules)
3. [Build and flash the stand-in](#3-build-and-flash-the-stand-in)
4. [First use](#4-first-use)
5. [The hardware test](#5-the-hardware-test)
6. [What it measured](#6-what-it-measured)
7. [What the stand-in does not cover](#7-what-the-stand-in-does-not-cover)
8. [Where the pin numbers come from](#8-where-the-pin-numbers-come-from)

## 1. Wiring table

The module on the bench held a W25Q128. Wire by the names printed on
the module, not by the order of its header, which differs from module
to module. DI is the flash's input (MOSI) and DO its output (MISO).
All leads go to the Zio sockets, the female headers on top of the
board.

| Module pin | Signal | MCU pin | Zio socket, pin, name |
| --- | --- | --- | --- |
| VCC | 3.3 V supply, about 25 mA at most | - | CN8 pin 7, "+3V3" |
| GND | ground | - | CN9 pin 23, "GND" |
| GND, second lead | ground beside the clock | - | CN10 pin 17, "GND" |
| CS | QUADSPI_BK1_NCS | PB6 | CN10 pin 13, D26 "QSPI_CS" |
| CLK | QUADSPI_CLK | PB2 | CN10 pin 15, D27 "QSPI_CLK" |
| DI (IO0) | QUADSPI_BK1_IO0 | PF8 | CN9 pin 24, D61 "SAI_B_SCK" |
| DO (IO1) | QUADSPI_BK1_IO1 | PF9 | CN9 pin 28, D63 "SAI_B_FS" |
| WP (IO2) | QUADSPI_BK1_IO2 | PF7 | **do not wire** (it is CN9 pin 26, D62) |
| HOLD (IO3) | QUADSPI_BK1_IO3 | PF6 | **do not wire** (it is on no Zio socket) |

Seen from above with the ST-LINK at the top, pin 1 of every Zio socket
is at the ST-LINK end, the odd pins are its left column and the even
pins its right. Two traps:

- **+5V is the next hole below +3V3 in the same column of CN8**, pin 9
  under pin 7. One row off destroys the flash. Before the module is
  connected, check with a meter: with the board powered, CN8 pin 7
  reads 3.3 V to ground and the hole below it 5 V. With the board
  unpowered, CN9 pin 23 and CN10 pin 17 must read as ground: that
  checks the count on the two sockets that carry the signals.
- The Nucleo's manual names CN10 pins 19, 21, 23 and 25 QSPI_BK1_IO3,
  IO1, IO0 and IO2. They are not the pins of the Atlantis boards,
  whose IO0 and IO1 are on CN9, under the manual's name SAI_B.

Not wired, useful as probe points. They are the three mux controls of
the SLT, which have nothing to drive on the Nucleo:

| Signal | MCU pin | Zio socket, pin, name | Level |
| --- | --- | --- | --- |
| QSPI_MUX_EN | PE5 | CN9 pin 18, D58 | low, high for a moment around each change of IN1 and IN2 |
| QSPI_MUX_IN1 | PE6 | CN9 pin 20, D59 | low, high during a write, a probe or a hold |
| QSPI_MUX_IN2 | PE7 | CN10 pin 20, D41 | low, high during a write, a probe or a hold |

The card breakout of [sd-nucleo.md](sd-nucleo.md#1-wiring-table) is on
other pins of the MCU. Its table and this one share one hole: both
take 3.3 V from CN8 pin 7. A hole takes one lead: on a stand-in with
both benches, the two VCC leads must be joined and go to that pin as
one. The bench of [section 6](#6-what-it-measured) carried both on
2026-12-11. How its two VCC leads were joined is not recorded here.

## 2. Rules

1. **3V3 only.** VCC goes to CN8 pin 7, never to +5V (CN8 pin 9), VIN,
   IOREF or AVDD: the flash is a 2.7 to 3.6 V part. A module with a
   regulator or a level shifter will not do.
2. **CS needs a 10 kΩ pull-up to 3V3**, unless the module has one:
   4.7 to 10 kΩ from its CS pin to VCC says that it has. The QUADSPI
   does not drive PB6 until the first probe or write after a reset,
   and a CS that floats can select the flash at random. The BMC pulls
   PB6 up itself once it runs, but weakly, and not while it is in
   reset.
3. **PF7 and PF6 stay off the module**, and CN9 pin 26 stays empty.
   Single-line transfers need neither pin. Once the BMC has used the
   flash the QUADSPI drives both, PF7 low and PF6 high
   ([section 6](#6-what-it-measured)): PF7 on a WP pin that the module
   ties to VCC would be a short.
4. **WP and HOLD must be high at the module**, tied to VCC or pulled
   up on its PCB: pins 3 and 7 of the chip, whose pin 8 is VCC. Where
   they float, fit 10 kΩ from each to VCC, or the chip may sit in hold.
5. **Leads of 10 cm or less, all of one length**, and the second
   ground lead beside the clock lead. CN9 and CN10 are on opposite
   sides of the board: the module goes between them, over the MCU.
6. **Wire with the board unpowered**, GND first and VCC last. Never
   leave signal leads on a module without its VCC while the board has
   power: after the first probe or write the BMC drives CS, CLK and
   DI, and would feed the chip through its inputs.
7. **Nothing else changes on the Nucleo**: no solder bridge and no
   jumper. The overlays of section 3 use none of the pins in the two
   tables.

`nor_slow.overlay` is for leads that are still too long: section 3 has
it. If a module on longer leads fails its read-back at places that
vary, try shorter leads of one length and the second ground first,
then that overlay, then 33 to 100 Ω in series with CLK at the Nucleo's
end, CN10 pin 15.

## 3. Build and flash the stand-in

The stand-in runs the `atlantis_slt_mcu` image, with the SLT's pins:
the Nucleo's STM32F756ZG is the SLT's STM32F746ZG with a crypto
processor that WallaBMC does not use. It is not the `nucleo_f756zg`
build, which is WallaBMC for the Nucleo itself.

The image needs a few devicetree changes to run on the Nucleo, none of
them for the flash. `nucleo_f756zg_test.overlay`, for the application
and MCUboot, puts the console on the ST-LINK's serial port, takes the
clock the ST-LINK supplies and describes the Nucleo's RMII PHY. It
also turns off the Ascalon JTAG chain, two of whose pins are RMII
lines on the Nucleo, and moves the Host console from USART3, which is
that serial port on a Nucleo, to UART8. The SLT's image has the SD
card writer as well, and `nucleo_f756zg_sd.overlay`, for the
application only, fits its card slot to the stand-in:
[sd-nucleo.md](sd-nucleo.md#3-build-and-flash-the-stand-in) says how.
Both are in `boards/tenstorrent/atlantis_slt_mcu/support`:

```
cd wallabmc
S=$PWD/boards/tenstorrent/atlantis_slt_mcu/support
west build -p --sysbuild -b atlantis_slt_mcu -- \
    "-DEXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay;$S/nucleo_f756zg_sd.overlay" \
    -Dmcuboot_EXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay
```

That is the build of [sd-nucleo.md](sd-nucleo.md): one image serves
both benches. The runs of 2026-12-10 that sd-nucleo.md reports were on
that image as it was before the boot flash writer was in it. The flash
writer does not need the card breakout: on a stand-in without it, a
probe or a write of the card writer fails with `card init failed`, as
with an empty socket.

Flash MCUboot and the signed application with the on-board ST-LINK:

```
openocd -f board/st_nucleo_f7.cfg \
  -c 'init; reset halt; flash write_image erase build/mcuboot/zephyr/zephyr.hex; flash write_image erase build/wallabmc/zephyr/zephyr.signed.hex; reset run; exit'
```

The boot log has one line about the flash's mux, the mux subsystem's
`BootFlash: SoC`, and nothing about the flash: the BMC does not touch
it until a job starts.

`nor_slow.overlay`, in the same directory, is for leads that are too
long: the flash at 1 MHz, where the board has 8 MHz, and softer edges
on CLK, CS and IO0. If that build writes the flash and the other does
not, the leads are the problem and not the firmware: 8 MHz is what the
SLT's image has. Only the application takes it, last in its list: this
line in place of the first `-D` line above.

```
    "-DEXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay;$S/nucleo_f756zg_sd.overlay;$S/nor_slow.overlay" \
```

## 4. First use

The BMC's console is the ST-LINK's serial port, at 115200 baud, 8N1.
It prints the Nucleo's address when the network gives it one:
`New lease`, then `Address: a.b.c.d`. The build above gives the image
a random admin password: type `config bmc password NEW` on the
console to set your own, and put it in a file, `pw.txt` below.

`BMC` below is the Nucleo's address. The host must be off, and on the
stand-in it always is: the power-good inputs of its rails are not
wired, so `power on` fails. The BMC takes `nor` commands once it has
printed `BMC boot complete`. `nor probe` takes the flash and reads its
ID, without writing anything, and `nor status` shows the writer's
state and the last job:

```
uart:~$ nor probe
uart:~$ nor status
```

The probe prints one line: the flash's ID, its number of 4 KiB sectors
and its size. A W25Q128 answers `ef 40 18` or `ef 70 18`, the second
where its marking ends in JVSM, with 4096 sectors and 16 MiB.
[Flash parts](nor.md#flash-parts) says what else is served. The first
line of the status must end in `host off`: no job starts otherwise.

`nor hold` leaves the flash alone and turns the mux lines for a
minute: PE5 low, PE6 and PE7 high.

Then write a megabyte of random data, twice, from the top of this
tree:

```
$ head -c 1048576 /dev/urandom > /tmp/nor-test.bin
$ scripts/nor-write.py --insecure --password-file pw.txt --offset 0x400000 BMC /tmp/nor-test.bin
$ scripts/nor-write.py --insecure --password-file pw.txt --offset 0x400000 BMC /tmp/nor-test.bin
```

The tool prints the image's size, its CRC-32 and its offset, how far
the upload is, and `ok, crc32` with the same CRC-32 once the BMC has
written the last sector. In brackets behind that are the sectors that
were written and those that were found unchanged. A megabyte is 256
sectors. The first run writes them: a blank module is only programmed,
and one that holds other data is erased as well, which takes longer.
The second run writes none and finds 256 unchanged. So must a third,
after the board's power has been off and on: the data is in the flash.

A job that fails names its error in the shell, in the BMC's log and in
the last line of `nor-write.py`. After `no flash`, the error line
before it says what the data line read. Where the flash driver
has not started since the BMC booted, the line is the driver's:
`SFDP magic ... invalid`. Once it has, the line is `the ID reads ...`,
and `flash_id` in `GET /nor` has the same bytes
(`curl -k -u admin https://BMC/nor`). After `verify mismatch` the log
has the address.

| Symptom | Where to look |
| --- | --- |
| `no flash`, and what was read is zeroes | Nothing drives DO. Measure 3.3 V across the module's VCC and GND. Check CS at CN10 pin 13, CLK at CN10 pin 15, DI at CN9 pin 24 and DO at CN9 pin 28 (not pin 26, not CN10), and that HOLD is high at the chip. A part without SFDP tables looks the same |
| `no flash`, and what was read is ones (`ff`) | DO is held high: look at where its lead goes |
| `no flash` at the first probe after a boot of the BMC, and the next probe finds the flash | CS is not held high until the BMC first drives it: fit the pull-up of rule 2 |
| `unsupported flash` | The last byte of the ID is not `18`, which is 16 MiB, or the part has no 4 KiB erase. The BMC's log says which, in two lines before the error: the size and the sectors that the flash driver reported beside the writer's sectors, and the ID. `flash_id` in `GET /nor` has the ID too: compare it with the chip's marking |
| `verify mismatch` in the first sector of every write | The flash takes commands and keeps no data: block protection bits are set in its status register, as on a used chip. The BMC never writes that register. Clear them with a programmer, or use another module |
| `verify mismatch` at the same addresses in every run, while other sectors take data | Cells of the module that no longer program, as the module of [section 6](#6-what-it-measured) has. Use another module, or keep clear of those sectors |
| `verify mismatch` at addresses that vary, `unstable read`, or an ID that changes from probe to probe | The leads. In this order: shorter leads of one length and the second ground; `nor_slow.overlay`; 33 to 100 Ω in series with CLK at the Nucleo's end, CN10 pin 15 |

[When a write fails or stalls](nor.md#when-a-write-fails-or-stalls)
has every error, and what a failed write leaves in the flash.

## 5. The hardware test

`scripts/bringup/test-nor.py` uploads images over HTTPS, types the
shell's `nor` commands on the BMC's console and compares what the BMC
reports with what it sent. **It overwrites the whole flash.**
[nor-slt.md](nor-slt.md) describes the test and how to read its
result. What is different on this bench:

- `--nucleo` says that the board is this stand-in. The run then takes
  whatever flash the BMC can write, where a run for an SLT takes only
  the SLT's part, and its explanations name this wiring.
- `TTY` below is the ST-LINK's serial port, which is the BMC's
  console: `/dev/ttyACM0` on most Linux computers.

```
$ scripts/bringup/test-nor.py --list
$ scripts/bringup/test-nor.py -k --nucleo --password-file pw.txt --tty TTY BMC
$ scripts/bringup/test-nor.py -k --nucleo --password-file pw.txt --tty TTY --log-dir logs BMC firmware
$ scripts/bringup/test-nor.py -k --nucleo --password-file pw.txt --tty TTY --log-dir logs BMC all
$ scripts/bringup/test-nor.py -k --nucleo --password-file pw.txt --tty TTY BMC soak:1800
```

| Line | What it runs |
| --- | --- |
| 1 | Names the tests and the sets |
| 2 | The validation of a board, as for an SLT |
| 3 | The set `firmware`, for a change to `src/nor.c` |
| 4 | Every test but `hold`. `reboot` resets the BMC in the middle of a write |
| 5 | One-sector writes for half an hour, beside requests on new connections |

The tests of every line ran on this bench on 2026-12-11:
[section 6](#6-what-it-measured) has what they took.

The console is read as well, for the BMC's errors, its resets and
`Failed to obtain RX buffer`. Nothing else may hold the serial port
while a run has it.

Two tests skip on the plain stand-in and need another build:

- `hoston`, a write refused while the host is on, needs a host that
  powers on. It ran on a build whose rails had their `power-good`
  inputs deleted from the devicetree.
- `stacks`, the stack use of every thread, needs
  `-DCONFIG_THREAD_NAME=y -DCONFIG_THREAD_ANALYZER=y -DCONFIG_THREAD_ANALYZER_RUN_UNLOCKED=y -DCONFIG_KERNEL_SHELL=y`.

`hold` is in no set: it turns the mux lines for a minute and leaves
the flash alone, for a meter or a scope on those lines. A job that the
BMC reports as stalled is waited for, up to 30 s (`--stall-wait`): the
flash driver has no time limit of its own, so a job that still stands
then is taken for stuck.

`scripts/bringup/nor_sim.py --nucleo` simulates this bench:
[Try it without a board](nor-slt.md#try-it-without-a-board) in
nor-slt.md.

## 6. What it measured

On 2026-12-11 the writer and the test ran on this bench in the form
of that day, in which the writer drove the mux lines itself, on the
image of section 3: a module that
answers `ef 40 18`, the flash at 8 MHz, the CPU caches on, and images
over HTTPS, in one request or in pieces, in the 3 KiB records that the
tools send. The probe, the hold and the abort are typed on the
console. The card breakout of [sd-nucleo.md](sd-nucleo.md) was on the
bench as well.

Since then the writer holds the board's mux through the BMC's mux
subsystem, which drives PE5, PE6 and PE7 in its place. In that form
the writer has not run on this bench.

The module is the one of the earlier runs, and 64 of its sectors have
cells that do not program: four in every eight from 0x184000 to
0x1fffff. A sector that does not read back as written ends its job,
and the test goes on behind it with a new request. So `zero`, `unique`
and `reread` fail on this bench, each with those 64 sectors and the
explanation `cells`, and the three take about three minutes more than
they would on a flash without such sectors.

| What | Result |
| --- | --- |
| `hold`, for a minute, as the first job after a boot of the BMC | passes |
| `probe` behind it, the first job that reaches the flash | passes: the look and three more probes find `ef 40 18` and 16 MiB, in 0.3 s each |
| The validation, with the question answered on a terminal | 14 min 49 s: `probe`, `interlock`, `client` and `erase` pass, and `zero`, `unique` and `reread` fail as said above |
| The set `firmware` | 1 min 27 s: the 12 tests pass |
| The set `all`, on a build for `hoston` and `stacks` | 22 min 6 s: 18 tests pass, those two among them, and the same three fail |
| The whole flash | zeroes in 160 to 163 s, data of its own in every page in 338 and 343 s, the same data again in 118 s, erased in 239 to 240 s |
| One 4 KiB sector in those passes, by the BMC's log | found unchanged in 10 ms, programmed onto blank in 26 ms, erased in 58 ms, erased and programmed in 70 ms |
| Pings to the BMC meanwhile | one lost of about 780 in one pass of zeroes, none in the seven other passes. 0.5 to 7 ms on average, 98 ms at most |
| `GET /nor` meanwhile, once a second | 20 to 41 ms on average, 144 ms at most |
| A megabyte with `nor-write.py` | programmed onto blank sectors in 7.9 s, found unchanged in 3.6 s, erased and programmed in 19.0 s, erased by a megabyte of `ff` in 15.8 s |
| The same megabyte as the first job after a reset of the BMC | found unchanged, in 3.6 s |
| A megabyte in pieces of 64 KiB, and 200 KiB in pieces of 3072 bytes | 7.9 s and 4.8 s: `ok` |
| With curl over HTTP/2: 9000 bytes in three pieces, and 3000 bytes in one request | 204 for each, and the CRC-32 agrees. A request of 9000 bytes, which curl sends as one TLS record, gets no answer and starts no job |
| 20 writes of four sectors in a row | 1.2 s each. Every one takes the flash and reads its ID again |
| `soak` | in five minutes 675 one-sector writes beside 675 requests on new connections, the slowest write 0.4 s. In half an hour 4170 writes beside 3843 requests, the slowest 0.6 s. No write failed |
| `stall` and `reboot` | pass: the upload ends after 31 s of silence, and the BMC is back 15 s after a reset in mid-write |
| A second request sent before the first has its answer, on one connection over TLS | 400, or the web server's 404 where the first request has no `?offset=`. The write ends, and the flash has nothing of the second image |
| A job of one writer while the other has one | refused both ways, in the shell and with 409, and each tool names the other writer's job. The card test passes on this image: [sd-nucleo.md](sd-nucleo.md#6-what-it-measured) |
| The mux lines, read at the MCU | PE5, PE6 and PE7 are low, high and high during a hold and during a write, and low otherwise |
| The chip select, PB6, read at the MCU | an input with its pull-up after a boot and during a hold. From the first probe on it is the QUADSPI's, and high between transfers |
| PF7 and PF6, the QUADSPI's IO2 and IO3, read at the MCU | until the first probe each follows its pull resistor: nothing drives it. From then on the MCU drives PF7 low and PF6 high, during a write and between jobs |
| Stacks after every test but `reboot`, on the build that counts them | nor 720 of 2048 bytes, http_server_tid 3456 of 4096, blocking_workq 1396 of 2048, rx_q 1208 of 1792, tcp_work 660 of 1024 |
| With `nor_slow.overlay`, the flash at 1 MHz | the set `firmware` passes in 2 min 45 s. A megabyte is programmed in 30 s, found unchanged in 11 s, erased and programmed in 41 s |
| `Failed to obtain RX buffer` on the console | never |

The test's estimate of its own time goes by the times of one sector,
so it is about three minutes short for the validation on this module.

Not run on this bench: step 4 of [nor-slt.md](nor-slt.md), which needs
the board's power off and on.

Everything below was measured with an earlier form of the writer and
of the test: the same per-sector logic behind another interface, with
the image on a TCP port of its own and not over HTTPS. That form ran
on this bench on 2026-11-27 and 2026-11-30, with the CPU caches on,
the flash at 8 MHz, the same module, and a TCP window of 20480 bytes
where an upload now has 4096. The times are those of 2026-11-30.

| What | Result |
| --- | --- |
| One 4 KiB sector, the BMC's time | unchanged 6 ms, programmed onto blank 22 ms, programmed over data 21 ms, erased 54 ms, erased and programmed 66 ms |
| A megabyte from the client of that form | programmed in 5.8 s, found unchanged in 1.6 s, erased and programmed in 17.0 s |
| The whole flash | zeroes 136 s, data derived from the address 314 s, the same data again 69 s, erased 232 s |
| One-sector writes for five minutes while the web UI was fetched | 17 passes over a megabyte, 706 fetches, the slowest write answered after 0.2 s. On 2026-11-27, on an image without the MPU region over the QUADSPI memory-mapped window, the same test failed in four runs of four, within a minute, and a write of 768 sectors failed in 15 runs of 20 while curl sent HTTPS requests in a loop; with the region, in none of 8. [nor.md](nor.md#known-issues-and-open-questions) has the cause |
| The module of that bench | 64 sectors have cells that do not program: four in every eight from 0x184000 to 0x1fffff. Data that wants a 0 in such a cell failed its read-back every time. The whole-flash times include these sectors |

The test of the fourth row is `soak` now.

## 7. What the stand-in does not cover

The SLT bring-up must check what the Nucleo does not have, and
[nor-slt.md](nor-slt.md) is how:

- the mux: PE5, PE6 and PE7 toggle into nothing here. Only the board
  can show that they turn the flash to the BMC, and back to the SoC;
- a boot of the SoC from what the BMC wrote: the Nucleo has no SoC;
- the flash part: the SLT has an MX25L12833F, which answers
  `c2 20 18`, where the module is a W25Q128;
- the board's power: the flash and its mux must have their supply
  while the host is off, which is when the BMC writes. The module is
  on the Nucleo's 3V3, which is always there;
- the write-protect and reset pins: on the SLT, PF7 and PF6 reach
  those pins of the flash through the mux, so a job there has the
  flash's write-protect pin low. Here they are not wired;
- the first job after a boot of the BMC: on the SLT the mux connects
  the flash to MCU pins that nothing drives yet, and only pull-ups
  hold the chip select, the board's and the MCU's own. Here the module
  has the pull-up of rule 2.

## 8. Where the pin numbers come from

The Zio positions are from Rev 7 of ST's Nucleo-144 board manual
UM1974, whose Zio table covers the NUCLEO-F746ZG, F756ZG and F767ZI.
The MCU pins are those of the `quadspi` node and of the mux lines in
`boards/tenstorrent/common/atlantis_mcu.dtsi`.
