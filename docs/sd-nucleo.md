# A NUCLEO-F756ZG as the Atlantis SLT card slot: wiring, build, test and measurements

The BMC can write a raw image to the host's SD card while the host is
off ([Writing an SD card](../README.md#writing-an-sd-card) in the
README). On the SLT that card is in slot S2, behind a mux and on a host
rail that the BMC brings up for the length of a write. On a
NUCLEO-F756ZG standing in for the SLT there is no slot, no mux and no
such rail. So a passive SD card breakout is jumper-wired to the same
MCU pins, and an overlay takes card detect and the rails off the slot's
node. This is the bench that the writer and its test,
[scripts/bringup/test-sd.py](../scripts/bringup/test-sd.py), were
written on.

This page is about that bench. To validate the slot of an Atlantis SLT
board, see [sd-slt.md](sd-slt.md). The Nucleo's own builds have the
writer too, on the same pins:
[nucleo_f7.md](../boards/nucleo_f7.md#sd-card-breakout).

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

The breakout on the bench was a SparkFun BOB-12941: a full-size SD
socket with its contacts on a header, JP5, and nothing else. Any passive
breakout will do. Wire by the names printed on it; the JP5 numbers are
for a cross-check. All leads go to the Zio socket CN8.

| Breakout | JP5 pin | MCU pin | Zio socket, pin, name |
| --- | --- | --- | --- |
| D0 | 3 | PC8 | CN8 pin 2, D43 |
| D1 | 2 | PC9 | CN8 pin 4, D44 |
| D2 | 10 | PC10 | CN8 pin 6, D45 |
| D3 | 9 | PC11 | CN8 pin 8, D46 |
| CLK | 6 | PC12 | CN8 pin 10, D47 |
| CMD | 8 | PD2 | CN8 pin 12, D48 |
| VCC | 5 | - | CN8 pin 7, "+3V3" |
| GND | 4 | - | CN8 pin 11, "GND" |
| GND, second lead | 4 | - | CN8 pin 13, "GND" |
| CD | 7 | - | **do not wire** |
| WP | 1 | - | **do not wire** |

Not wired, useful as probe points. They are two of the three mux
controls of the SLT, which have nothing to drive on the Nucleo:

| Signal | MCU pin | Zio socket, pin, name | Level |
| --- | --- | --- | --- |
| SDIO_MUX_EN | PE8 | CN10 pin 18, D42 | low, high for a moment around each change of IN1 |
| SDIO_MUX_IN1 | PG3 | CN8 pin 16, D50 | low, high during a write, a probe or a hold |

## 2. Rules

1. **3V3 only.** VCC goes to CN8 pin 7. +5V is the next hole down in
   the same column (pin 9).
2. **Wire with the board unpowered, and put the card in before the
   power goes on.** A card pushed into a live socket takes its inrush
   from the Nucleo's 3V3 and may reset the MCU.
3. **Short leads: 5 to 10 cm, and not past 15 to 20 cm.** What sets
   the limit is the edge rate of the pins, which the SDMMC1 pin groups
   set to `very-high-speed`, and not the clock. CLK is the lead to
   care about: make it the shortest and run the second ground lead
   beside it. Keep the leads together and not splayed. Equal lengths
   do not matter at these clock rates. This is a rule of thumb, not a
   measurement.
4. **No pull-up resistors.** The pin groups turn on the MCU's own,
   about 40 kΩ, which is enough on leads this short.
5. **CD and WP stay unconnected.** The SLT's card detect is PA9, which
   is USB VBUS on the Nucleo, so the overlay takes card detect out of
   the slot and a missing card is found by failing to initialise it.

The overlay halves the SLT's 24 MHz clock, which gives the data lines
twice the time to settle. If a card on longer leads still fails to
initialise now and then, or reads back wrong at places that vary, try a
33 to 47 Ω resistor in series with CLK at the Nucleo end (CN8 pin 10)
before a slower clock, which leaves the edges of CLK as fast. The bench
needed no resistor, and ran at 24 MHz as well.

## 3. Build and flash the stand-in

The `atlantis_slt_mcu` image needs a few devicetree changes to run on
the Nucleo. `nucleo_f756zg_test.overlay`, for the application and
MCUboot, puts the console on the ST-LINK's serial port, takes the clock
the ST-LINK supplies and describes the Nucleo's RMII PHY. It also turns
off the Ascalon JTAG chain, two of whose pins are RMII lines on the
Nucleo, and moves the Host console from USART3, which is that serial
port on a Nucleo, to UART8. The chain and the console nodes are newer
than the measurements of 2026-12-02 in
[section 6](#6-what-it-measured), and so is the place of the writer's
buffer, the DTCM: images with them ran on 2026-12-04 and later.
`nucleo_f756zg_sd.overlay`, for the application only, fits the slot to
the breakout: SDMMC1 at 12 MHz, no card detect, and no rails to bring
up. Both are in `boards/tenstorrent/atlantis_slt_mcu/support`:

```
cd wallabmc
S=$PWD/boards/tenstorrent/atlantis_slt_mcu/support
west build -p --sysbuild -b atlantis_slt_mcu -- \
    "-DEXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay;$S/nucleo_f756zg_sd.overlay" \
    -Dmcuboot_EXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay
```

The image that this builds has the boot flash writer as well, for a
flash module on other pins of the MCU: [nor-nucleo.md](nor-nucleo.md)
is the page of that bench.

Flash MCUboot and the signed application with the on-board ST-LINK:

```
openocd -f board/st_nucleo_f7.cfg \
  -c 'init; reset halt; flash write_image erase build/mcuboot/zephyr/zephyr.hex; flash write_image erase build/wallabmc/zephyr/zephyr.signed.hex; reset run; exit'
```

The boot log says nothing about the card: the BMC does not touch it
until a job starts. For the SLT's 24 MHz, delete the `clk-div` line of
the overlay and build again.

## 4. First use

The BMC's console is the ST-LINK's serial port, at 115200 baud, 8N1.
It prints the Nucleo's address when the network gives it one:
`New lease`, then `Address: a.b.c.d`. The build above gives the image
a random admin password: type `config bmc password NEW` on the
console to set your own, and put it in a file, `pw.txt` below.

`BMC` below is the Nucleo's address. The host must be off, and on the
stand-in it always is: the power-good inputs of its rails are not
wired, so `power on` fails. `sd probe` initialises the card and reads
sector 0 without writing anything:

```
uart:~$ sd probe
card: 30535680 sectors (14910 MiB)
<inf> wallabmc_sd: S2: 14910 MiB card, sector 0 does not end in 55 AA
```

| Symptom | Where to look |
| --- | --- |
| `sd probe failed: card init failed (err=-5)` | No card in the socket, or 3V3, GND, CMD or CLK |
| `sd probe still running, see sd status`, and `card init failed` minutes later | D0: the card answers and its first data does not come. This is how the driver's source reads; the bench has not tried it |
| `sd probe failed: read failed (err=-5)` | D1 to D3: the card is up on one data line and fails on four |

`sd hold` powers nothing here that is not powered already, but it does
turn the mux lines for a minute: PE8 low, PG3 and PG4 high.

Then write an image, from the top of this tree:

```
$ scripts/sd-write.py --insecure --password-file pw.txt BMC os.img
```

It prints the image's size and CRC-32, how far the upload and then the
read-back are, and `ok, crc32` with the same CRC-32 once the BMC has
written the card and read it back.

## 5. The hardware test

`scripts/bringup/test-sd.py` uploads images over HTTPS, types the
shell's `sd` commands on the BMC's console and compares what the BMC
reports with what it sent. **It overwrites the card.**
[sd-slt.md](sd-slt.md) describes the test and how to read its result.
What is different on this bench:

- `--nucleo` says that the board is this stand-in. The run then
  expects no card detect, and its explanations name this wiring.
- `TTY` below is the ST-LINK's serial port, which is the BMC's
  console.

```
$ scripts/bringup/test-sd.py --list
$ scripts/bringup/test-sd.py -k --nucleo --password-file pw.txt --tty TTY BMC
$ scripts/bringup/test-sd.py -k --nucleo --password-file pw.txt --tty TTY --log-dir logs BMC firmware
$ scripts/bringup/test-sd.py -k --nucleo --password-file pw.txt --tty TTY --log-dir logs BMC all
$ scripts/bringup/test-sd.py -k --nucleo --password-file pw.txt --tty TTY BMC big:1024,5
```

| Line | What it runs |
| --- | --- |
| 1 | Names the tests and the sets |
| 2 | The validation of a board, as for an SLT |
| 3 | The set `firmware`, for a change to `src/sd.c` |
| 4 | Every test but `hold`. `reboot` resets the BMC in the middle of a write |
| 5 | A 1 GiB image, with the status asked for every 5 s |

On this bench the test `detect`, which is part of lines 2 and 4, asks
for the card to be pulled and pushed back with the socket live. Rule 2
warns against that: it may reset the MCU, and the run then fails
`detect` with the explanation `reset`. `--yes` skips `detect`.

How long the sets took on this bench is in
[section 6](#6-what-it-measured).

The console is read as well, for the BMC's errors, its resets and
`Failed to obtain RX buffer`. Nothing else may hold the serial port
while a run has it.

Two tests skip on the plain stand-in and need another build:

- `hoston`, a write refused while the host is on, needs a host that
  powers on. It ran on a build whose rails had their `power-good`
  inputs deleted from the devicetree.
- `stacks`, the stack use of every thread, needs
  `-DCONFIG_THREAD_NAME=y -DCONFIG_THREAD_ANALYZER=y -DCONFIG_THREAD_ANALYZER_RUN_UNLOCKED=y -DCONFIG_KERNEL_SHELL=y`.

`hold` is in no set: it keeps the slot at the BMC for a minute and
leaves the card alone, for a meter on the breakout. A job that the BMC
reports as stalled is waited for, up to 400 s (`--stall-wait`): at this
bench's 12 MHz the SD controller gives up on data that does not come
after six minutes.

`scripts/bringup/sd_sim.py --nucleo` simulates this bench:
[Try it without a board](sd-slt.md#try-it-without-a-board) in
sd-slt.md.

## 6. What it measured

On 2026-12-10 the writer and the test ran on this bench in the form
of that day, in which the writer drove its mux lines itself, on the
image of section 3 as it was before the boot flash writer was in the
Atlantis SLT image: a 16 GB card,
SDMMC1 on four data lines at 12 MHz, the CPU caches on, and images
over HTTPS, in one request or in pieces, in the 3 KiB records that the
tools send. The probe, the hold and the abort are typed on the
console.

| What | Result |
| --- | --- |
| The validation, with `--yes` | 2 min 22 s: `probe`, `patterns`, `client`, `interlock` and `big` pass, `detect` is skipped |
| The set `firmware` | 1 min 22 s: the 13 tests pass |
| The set `all` | 7 min 43 s: 18 pass. `detect` is skipped, and so are `hoston` and `stacks`, which need the builds of section 5 |
| `hold`, for 20 s | passes |
| 64 MiB, twice | 118 s: written at 660 and 663 KiB/s in 99 s, read back at 3560 and 3573 KiB/s in 19 s |
| Pings to the BMC meanwhile | none lost, of about 580 each time. 1.4 ms on average, 97 ms at most |
| `GET /sd` meanwhile, once a second | 8 ms on average, 164 ms at most |
| 20 writes of 128 KiB in a row, twice | 1.2 s each. The card is initialised again for every one |
| 16 MiB with `sd-write.py`, in one request | sent in 24 s: `ok`, with the password in a file and with the password in the environment |
| The same in pieces of 64 KiB | sent in 24 s: `ok` |
| 1 MiB in pieces of 3072 bytes | sent in 2 s: `ok` |
| 9000 bytes with curl over HTTP/2, in three pieces | 204 for each, and the CRC-32 agrees |
| `handshakes` | 32 MiB read back through 1261 requests on new connections, no error |
| `stall` and `reboot` | pass: the upload ends after 32 s of silence, and the BMC is back 15 s after a reset in mid-write |
| `Failed to obtain RX buffer` on the console | never |

The write is about a tenth slower than in the runs over HTTPS below,
and the read-back about a fifth. The writer hands the card 4 KiB at a
time now, and handed it 8 KiB in those runs. No run has compared the
two sizes with this form of the writer.

On 2026-12-11 the image had both writers, and a flash module was on
the bench beside the card:
[nor-nucleo.md](nor-nucleo.md#6-what-it-measured). The validation and
the set `firmware` passed as in the table, in 2 min 23 s and
1 min 22 s. On a build for `hoston` and `stacks` the set `all` took
6 min 59 s: 20 tests pass, those two among them, and `detect` is
skipped. The 64 MiB were written at 654 and 671 KiB/s and read back
at 3557 and 3547 KiB/s, and the sd thread had used 484 of the 2048
bytes of its stack.

Everything below was measured with earlier forms of the writer and of
the test. In the form of the table above the BMC answers an upload
with 204 when it has the last byte. It then finishes the write and
reads the card back, and the sd thread sums the CRC-32. In the form of
2026-12-08, the last one measured before it, the BMC answered with 202
and the status of the slot when the card had the image, and a thread
of its own, `sd_sum`, summed the CRC-32. The sets `firmware` and `all`
of the test had one test more then than they have now.

On 2026-12-02, with the CPU caches on, a 16 GB card, SDMMC1 on four
data lines at 12 MHz and the image as the body of one HTTPS request,
in TLS records of 4 KiB. The test then started a probe and a hold
with HTTP requests, which the BMC no longer takes:

| What | Result |
| --- | --- |
| The validation, with `--yes` | 2 min 3 s: `probe`, `patterns`, `client`, `interlock` and `big` pass, `detect` is skipped |
| The set `firmware` | 1 min 4 s: every test passes |
| The set `all`, on a build for `hoston` and `stacks` | 5 min 46 s: 20 pass, `detect` is skipped |
| 20 writes of 128 KiB in a row | 0.51 to 0.56 s each. The card is initialised again for every one |
| 16 MiB with `sd-write.py` | sent at 757 KiB/s and read back: `ok` |
| 64 MiB, six times | 100 to 103 s: written at 743 to 772 KiB/s in 85 to 88 s, read back at 4562 to 4588 KiB/s in 15 s |
| Pings to the BMC meanwhile | none lost, of about 500 each time. 1.5 to 1.9 ms on average, 6 to 99 ms at most |
| `GET /sd` meanwhile, once a second | 8 to 18 ms on average. 153 to 159 ms at most, and once 1.2 s |
| `handshakes`, twice | 32 MiB read back through 482 and 563 requests on new connections, no error |
| `stall` and `reboot` | pass: the upload ends after 31 s of silence, and the BMC is back 15 s after a reset in mid-write |
| Stacks after all of it, on the build that counts them | http_server_tid 3448 of 4096 bytes, sd 548 of 2048, sd_sum 252 of 1024, rx_q 1272 of 1792, blocking_workq 1396 of 2048 |
| `Failed to obtain RX buffer` on the console | never |

A write over HTTPS was limited by the BMC, and not by the sender or the
card: a paced sender got the same rate. Where the time went has not
been measured. An earlier form of the writer, which read the image as
it is from a TCP port, wrote 2.0 MiB/s on this bench.

The connection that brings an image gets a third of the RX buffer pool
as its receive window (`SD_RCVBUF` in `src/sd_http.c`), 4096 bytes here, in
place of the project's 8192. With the project's window, an upload of
64 MiB lost 44 of 503 pings to the BMC, and `GET /sd` took 9.8 s at
the worst. With a window's worth of the image waiting for the card,
the pool runs short, the Ethernet driver waits for a buffer, and the
MAC drops the frames that come meanwhile. Its own counter of such
frames agreed with the lost pings. With the smaller window no ping was
lost in six such uploads. It costs one retransmission at the start
of every upload: the 20 writes of 128 KiB took 0.47 s each before and
0.51 to 0.56 s after.

On 2026-11-30 that earlier form of the writer ran on the same bench. It
wrote 64 MiB in 47 s (write 2013 KiB/s, read-back 4560 KiB/s), and in
41 s with the card at 24 MHz (2000 and 7724). It wrote 1 GiB in 757 s
with no error in about 393000 card transfers. Neither 24 MHz nor an
image of 1 GiB has run since.

A write of that form was limited by the CPU, not by the card, which is
why 24 MHz did little for it. The checksum thread took 48 % of the CPU,
the network threads 25 %, the sd thread 13 %, and 12 % was idle time
spent waiting for the sender. Receiving a byte cost about 36 CPU
cycles, the SHA-256 that guarded an image on the port 29 and CRC-32 14.
The 36 cycles are from before the Ethernet driver's checksum offload
was on. The read-back was the card's, and its clock decided: 4560 KiB/s
then, and 4562 to 4588 KiB/s on 2026-12-02. With the CPU caches off
the checksums took three times as long on 2026-11-25, which was not
measured again.

New HTTPS connections during a read-back used to fail the job now and
then, and every job after it until a reboot, on the SD driver's side:
it starts a read with the card's interrupt on, and a TLS handshake that
takes the CPU from the sd thread at that moment lets the interrupt
handler finish the read behind its back. The sd thread now starts a
read at a priority that no thread preempts. `handshakes` is the test.
It failed on the code before within a few hundred connections, and on
2026-12-02 it read 32 MiB back twice, through 482 and 563 requests on
new connections, with no error.

On 2026-12-04 the writer ran on the same bench in the same form, on
a main with a second JTAG chain and the console nodes, with the
overlay of section 3 and with the writer's buffer in the DTCM. The
validation and the set `firmware` passed as in the table, in 2 min 5 s
and 1 min 5 s, and the set `all` on its build in 5 min 40 s, with 501
requests in `handshakes` and no stack fuller than in the table. 64 MiB
were written four times, at 740 to 753 KiB/s, and read back at 4589 to
4596 KiB/s, 102 to 104 s. No ping was lost. The same image with the
buffer in the main RAM wrote them at 739 and 740 KiB/s and read them
back at 4582 and 4584 KiB/s: the buffer's place does not change the
rate.

On 2026-12-08 the writer ran on the same bench in the form before this
one: an image
in one request or in pieces, in the 3 KiB records that the tools send,
and with the probe, the hold and the abort typed on the console.

| What | Result |
| --- | --- |
| The validation, with `--yes` | 2 min 7 s: the five tests pass, `detect` is skipped |
| The set `firmware`, which has `pieces` now | 1 min 23 s: the 14 tests pass |
| The set `all`, on the build below that holds rails | 6 min 9 s: 21 pass, `detect` is skipped. `handshakes` made 563 requests on new connections |
| 64 MiB, six times | 104 to 105 s: written at 736 to 745 KiB/s, read back at 4578 to 4591 KiB/s |
| Pings to the BMC meanwhile | none lost, of about 510 each time, in the two runs with the sending computer idle. While that computer built software, four runs lost 1, 1, 0 and 0, and two runs of that morning's code lost 2 each |
| 16 MiB with `sd-write.py`, in one request | sent at 755 KiB/s: `ok` |
| The same in pieces of 64 KiB | 745 KiB/s |
| 1 MiB in pieces of 3072 and of 1000 bytes | 539 and 356 KiB/s |
| 9000 bytes with curl over HTTP/2, in three pieces | 204, 204, 202, and the CRC-32 agrees |
| `sd abort` three seconds into a 16 MiB upload with `sd-write.py` | the tool ends at once with `aborted` |
| Stacks after the set `all` | sd 460 of 2048 bytes, sd_sum 252 of 1024 |

Two things came out of that day's runs:

- The BMC's web server sends an answer in two parts, and its TCP held
  the second back until the client had acknowledged the first, which a
  client puts off for 40 ms. That was 40 ms for every piece: pieces of
  3072 bytes went at 65 KiB/s and pieces of 64 KiB at 502 KiB/s. The
  connection of an upload sends without that wait now.
- With rails to take down, a job that is aborted needs a moment to
  end, and the BMC's receive window is full when it answers. The
  BMC's TCP then acknowledges the probes of a client that still sits
  in a write, and reset the connection of such a client only 113 s
  later. `sd-write.py` stood for the 60 s of its own timeout before it
  reported the abort. The tools of that form then waited for the
  socket, saw the answer and reset the connection themselves. In the
  form in this repository the BMC reads on behind such an answer and
  drops what it reads, and the tools look for an answer before every
  write.

The 20 writes of 128 KiB took 1.17 s each on that day, against 0.76 s
on the code of the day before the answer came sooner, and the write
is no slower for it: with nobody asking, a job of 128 KiB takes 0.2 s
by the BMC's log, or 0.5 s where its upload starts with the
retransmission. The answer now arrives before the short read-back has
ended, so the test's first look at the slot falls into the job, and it
looks again 0.3 s later.

For the rails, the same image was built with the SLT's own
`power-on-sequence` left on the slot and with every `power-good` input
deleted, since nothing is wired to the enables or to the inputs here.
Read through the shell's `devmem`: a job drives POWER_5V_EN,
VCORE_0V8_EN and MPM54304_EN high and leaves the next rails of the
host's sequence low, with the mux at the MCU; `power on`, `power off`
and the Redfish On and ForceOff are refused meanwhile; the three go
low again when the job ends or is aborted; and a `power on` after it
runs the host's whole sequence. The set `all` ran on that build, so
each of its jobs held the three enables.

## 7. What the stand-in does not cover

The SLT bring-up must check what the Nucleo does not have, and
[sd-slt.md](sd-slt.md) is how:

- the mux: PE8, PG3 and PG4 toggle into nothing here, and were not
  looked at with a scope;
- power for the slot: on the SLT the BMC holds three host rails up for
  a job, with the SoC in reset. The overlay takes the rails off the
  node. A build that leaves them on has run here
  ([section 6](#6-what-it-measured)), but its enables drive nothing
  and no power-good is read: no rail has come up for this code;
- card detect, which the overlay takes out of the node;
- the SLT's own traces at 24 MHz.

Not run on the stand-in either:

- a card taken out and put back between two jobs, so no card was ever
  initialised after an initialisation that failed: `detect` asks for
  that now;
- a card pulled out in mid-write, which should end as a failed write
  or as a stalled card that only a reset of the BMC gives back;
- reading the card back in a PC:
  `scripts/bringup/test-sd.py --check-card /dev/sdX` does that now,
  after `big`, with the card's device for `/dev/sdX`;
- an image above 4 GiB.

## 8. Where the pin numbers come from

The Zio positions are from Rev 7 of ST's Nucleo-144 board manual
UM1974, whose Zio table covers the NUCLEO-F746ZG, F756ZG and F767ZI.
The JP5 numbers are from SparkFun's design files for the BOB-12941.
The MCU pins are those of the `sdmmc1` node and of the mux lines in
`boards/tenstorrent/common/atlantis_mcu.dtsi`.
