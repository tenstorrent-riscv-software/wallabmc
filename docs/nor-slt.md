# Validating the boot flash path of an Atlantis SLT board

This is the hardware validation of the boot flash path for board
bring-up: the flash, U19, and the mux in front of it, U21.
[scripts/bringup/test-nor.py](../scripts/bringup/test-nor.py) runs on a
computer that is on the network and has the BMC's serial console, and
checks that the board's BMC can reach the flash: the mux in front of
the flash, the signals to the flash and every sector of it. It writes
test data to the flash, and the BMC reads every sector back. When a
test fails, it says what the failure means for the board and what to
check next.

- **It overwrites the whole boot flash, and leaves it blank.** Nothing
  saves the flash first, so what it held is lost.
- **Measure and ask before the first step.** A job with the flash
  powers no part of the host: the flash and its mux are on P3V3, as
  the MCU is. This repository does not say how the SoC boots from the
  flash. [Questions to ask first](#questions-to-ask-first) has what
  to measure and what to ask.
- **Nothing here has run on an Atlantis board.** The firmware and the
  test have run on another board, the stand-in, which has no mux and
  another flash part. The writer drove the mux lines itself then. It
  now holds the mux through the BMC's mux subsystem, and in that form
  the firmware has run on QEMU and as a Linux program only.
  [What has run where](#what-has-run-where) has the detail.

To only write an image to the flash, see
[Writing the boot flash](../README.md#writing-the-boot-flash) in the
README.

## The steps

Do the steps in this order on a board whose boot flash the BMC has
never written. Each step does more than the one before it. Work from
this page: the [bring-up notes](../boards/tenstorrent/atlantis_slt_mcu/doc/bringup.rst) point here. [Words used here](#words-used-here) explains the
words.

| Step | Command | What it does | Writes to the flash |
| --- | --- | --- | --- |
| [Before you start](#before-you-start) | | Questions to ask, the BMC's console, and what you need | |
| [1](#step-1-hold-the-flash-and-measure) | `scripts/bringup/test-nor.py -k --tty TTY BMC hold` | Turns the mux to the BMC for a minute, so that you can measure the board. Needs no flash, and the BMC built as the board's `test` variant | no |
| [2](#step-2-check-that-the-flash-answers) | `scripts/bringup/test-nor.py -k --tty TTY BMC probe` | After a reset of the BMC, checks that the flash answers: once in the first look, then three more times | no |
| [3](#step-3-run-the-validation) | `scripts/bringup/test-nor.py -k --tty TTY BMC` | The validation: about 12 minutes by its own estimate, in full on the `test` variant alone. It asks before it writes | **yes**: all of it, and leaves it blank |
| [4](#step-4-power-cycle-and-reread) | `scripts/bringup/test-nor.py -k --tty TTY BMC unique`, the board's power off and on, then the same line with `reread` | Checks that the flash keeps its data without power | **yes**: all of it |
| [5](#step-5-have-the-soc-boot-from-the-flash) | `scripts/nor-write.py --insecure --offset N BMC IMAGE` for each boot image, then power the host on | Writes the boot images. The SoC must then boot from them | **yes** |

In the commands on this page:

| You see | Put in its place |
| --- | --- |
| `BMC` | The address or the name of the board's BMC, for example `192.0.2.10` |
| `TTY` | The serial device of the BMC's console on your computer ([below](#the-bmcs-console-and-shell)) |
| `N`, `IMAGE` | The byte of the flash at which a boot image starts, and the file that holds the image ([step 5](#step-5-have-the-soc-boot-from-the-flash)) |
| `logs/BOARD` | A directory of your choice for the logs, one for each board, such as `logs/slt-1`. The test makes it |

Run the commands from the top of a checkout of this repository. The
test checks the BMC's certificate as the writer does, so a bench BMC's
self-signed one needs `-k`, or `--cafile` with the CA that signed it;
and it looks a name up once, at the start.

Every run against a BMC ends with one line that starts `=== PASS`,
`=== FAIL`, `=== INCOMPLETE`, `=== NOT READY` or, after Ctrl-C,
`=== INTERRUPTED`. Under a failure the run prints what it means and
what to check: [When a test fails](#when-a-test-fails).

For reference, further down:

- [If a job is stuck](#if-a-job-is-stuck)
- [Words used here](#words-used-here)
- [What each test shows](#what-each-test-shows)
- [What a pass does not show](#what-a-pass-does-not-show)
- [Other ways to run the test](#other-ways-to-run-the-test)
- [Try it without a board](#try-it-without-a-board)
- [What has run where](#what-has-run-where)

### The same checks in board-test.py

`scripts/bringup/board-test.py`, the board validation of
[board-test.md](board-test.md), has steps 2 and 3 as its group `nor`:
two checks, whose results it keeps in its status file with the rest
of the board's.

| Check of board-test.py | Of this page |
| --- | --- |
| `boot flash U19 probed` | Step 2, as three probes in one run: a probe from each of three resets of the BMC stays this page's |
| `boot flash U19 written and read back, every sector` | The tests `zero`, `unique`, `reread` and `erase` of step 3, with data that the BMC makes itself with `nor fill` where the tests send it |

They need the `test` variant, and the answers to the questions below
before the first of them. The second check ends at the first sector
that does not read back, where the tests of this page go on behind it
and say what kind of fault it is. Step 1 with its readings, the scope
of step 3, the tests `interlock` and `client`, and steps 4 and 5 are
this page's alone. The
status file adds up passes over several runs, where this page calls a
board validated when every test of step 3 passed in one run. Follow a
check that fails up with this page:
[When a test fails](#when-a-test-fails).

## Before you start

### Questions to ask first

The first, and the second but for one point, need a meter and nobody
else. That point and the third need other people, so ask them a day
ahead. This repository does not say who can answer: they are questions
for the people who know the SoC and the board.

**1. Has the mux U21 its supply while the host is off?** Needed before
step 1.

U21 is a TS3A27518E in a 24-pin TSSOP. The flash, U19, is on P3V3,
which is there whenever the board has 12 V, and so is U21: with the
host off, a meter shows 3.3 V on its supply pin, pin 8. The mux of SD
card slot S2, a part of the same type, is on a rail that is off while
the host is off, and for a job with the card the BMC brings that rail
up. A job with the flash brings up no rail.

The BMC takes the flash only while the host is off. Two things reach
U21 from the MCU then, whether U21 has its supply or not:

| What | When |
| --- | --- |
| The MCU's pull-up on the flash's chip select, PB6: 3.3 V on one signal pin of U21 | From the moment the BMC boots |
| 3.3 V on IN1 and IN2, the two inputs that turn the mux, and for a moment on its enable input | For as long as a job has the flash: a minute for the hold of step 1, or the seconds you ask for |

What to do with the answer:

| The answer | Then |
| --- | --- |
| With the host off, the meter shows 3.3 V at pin 8 of U21 | Go on |
| It does not | Stop here. The BMC cannot reach the flash through a mux without supply, and no job of the writer brings a rail up. Look in the datasheet for what the pins of U21 may be at when the part has no supply: the pull-up of the first row is there on any board that runs this firmware |

**2. Are the flash's write-protect and reset pins tied straight to a
rail?** Needed before step 2.

PF7 and PF6 of the MCU, the QUADSPI lines IO2 and IO3, reach those two
pins of the flash through the mux. The first probe or write after a
boot of the BMC starts the BMC's flash driver. From then on the QUADSPI
has both lines, and the flash is on them whenever a job has turned the
mux. This firmware makes single-line transfers only, and in those the
QUADSPI drives IO2 low and IO3 high: ST's reference manuals say so. On
the stand-in, where nothing is wired to the two pins, the MCU held PF7
low and PF6 high from the first probe on, between jobs too
(2026-12-11). So a job has the flash's write-protect pin low and its
reset pin high.

On this board neither pin is tied straight to a rail: the reset pin
has R738, 10K to P3V3, and the write-protect pin has no resistor. An
ohmmeter shows it with the board unpowered and its USB cables out: at
U21 the write-protect pin's line is pin 9 and the reset pin's is pin
10, and pin 9 must not read as a short to 3.3 V nor pin 10 as one to
ground. Take 3.3 V and ground at the header J70, pins 3 and 4, and not
at pin 8 of U21: a probe that touches two pins there reads as a short.
A pin with a resistor to its rail is fine. If the write-protect pin
were tied straight to 3.3 V, or the reset pin straight to ground, the
MCU would drive against that rail from the first probe on: a hold does
not start the flash driver, and step 2 does. If the ohmmeter shows
such a short, stop after step 1.

Ask whether the flash can be written with its write-protect pin
low. On many SPI flashes that pin guards the status register, which
the BMC never writes, and not the data: the datasheet of U19 says what
it does there.

**3. How does the SoC boot from the flash?** Needed before step 5, and
its images before step 3.

This repository does not say which setting of the boot-mode switches,
sections 1 to 3 of J42, boots from the flash. It has neither the SoC's
boot images nor the bytes of the flash at which they start. Step 5
needs all of them. Step 3 erases what the flash holds, and nothing
saves it first: without the images, the board has nothing to boot
from after step 3.

### The BMC's console and shell

The BMC has a serial console. The prompt on it, `uart:~$`, is the
BMC's shell: this page tells you to type commands such as `nor status`
there.

1. Connect a USB cable from your computer to the USB-C port J39. Leave
   the other USB-C port, J71, unplugged if you can: see below.
2. Find the device. The USB bridge behind J39 gives the computer four
   serial ports, and the console is the third, channel C. Under Linux:

   ```
   $ ls /dev/serial/by-id/
   ```

   The console is the entry that ends in `-if02-port0`. This page
   writes `TTY` for its full path, `/dev/serial/by-id/` and that entry.
   The test's own messages call it `DEV`.
3. Open it with a terminal program at 115200 baud, 8N1, for example:

   ```
   $ picocom -b 115200 TTY
   ```

4. Press Enter. The BMC answers with the prompt `uart:~$`.

J71 has a second USB bridge of the same kind. That one is the SoC's,
and one of its lines resets the SoC. Its ports are not the BMC's
console, and with both bridges on one computer the names do not tell
the two sets of ports apart. The console is also on the header J70.

The test needs the console as well, as `--tty TTY`. A probe of the
flash and a hold of its mux are commands of the BMC's shell,
`nor probe` and `nor hold`, and so is `nor abort`: the test types them
there, and sends only images over the network. It also reads the
console, and sees:

- what the BMC logs about the flash, and it shows those lines under a
  failure;
- whether the BMC reset;
- whether the BMC's Ethernet driver ran out of buffers.

It needs pyserial (`pip install pyserial`) and the port to itself.
**Close the terminal program before a run,** and open it again when
you need to type in the shell yourself. Ctrl-A and then Ctrl-X leaves
picocom. Two readers of one port each get only part of what the BMC
prints.

### What you need

| You need | How to check | If not |
| --- | --- | --- |
| The board on its 12 V supply | The LED DS3 (12V Ready) is lit | The [hardware reference](../boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst) has what 12 V passes on its way, under "What comes up by itself" |
| The right firmware on the BMC: the `atlantis_slt_mcu` image of this repository, or its `test` variant, `atlantis_slt_mcu/stm32f746xx/test`, which step 1 and step 3's `interlock` need | Type `nor status` in the BMC's shell. Its first line is `boot-flash: idle, host off` | Build and flash it: [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md). Or flash the artifact `wallabmc-firmware-atlantis_slt_mcu` of a GitHub Actions run: [Flashing the Atlantis SLT MCU](../boards/tenstorrent/atlantis_slt_mcu/support/README.md) |
| The network: a cable from J20 to a network that gives out addresses by DHCP and that your computer is on, and the BMC's address | The BMC's console prints the address when it gets one: `New lease`, then `Address: a.b.c.d` | If the console prints `No PHY found`, the BMC has no network at all: see the network item of the [bring-up notes](../boards/tenstorrent/atlantis_slt_mcu/doc/bringup.rst). If it prints neither, the console was opened after the BMC got its address, or the network gave it none: the BMC asks a DHCP server. With the host off, type `bmc reboot` in the shell: the BMC prints the lines again when it gets an address |
| The BMC's admin password | The run asks for it. To give it in a file, add `--password-file FILE` | A BMC that was never given a password has the default of the build that first ran on it, a random one unless that build was told another: `CONFIG_DEFAULT_ADMIN_PASSWORD` in the build's `.config`. Where nobody has that, as with the image of a GitHub Actions run, set a password: type `config bmc password NEW` in the BMC's shell, with at most 20 characters for `NEW` |
| The host off | Type `power state` in the BMC's shell. It answers `Host power state: off` | Type `power off` |
| Auto power-on disabled. Steps 1 and 2 reset the BMC and step 4 takes the board's power away, and a BMC that starts with auto power-on enabled powers the host on, whatever the flash holds | Type `config show` in the BMC's shell. It says `Host auto poweron: 0`. The first look of a run also says when it is enabled | Type `config host auto_poweron disable` |
| The board's power cycled, if the host has run since the board got its power | Nothing shows it. The flash keeps its supply while the host is off, and the BMC does not reset it: the SoC's firmware may have left it in a mode in which it does not answer the BMC | Cycle the power as [step 4](#step-4-power-cycle-and-reread) does |
| The SoC's boot images, and the answers to question 3 | Step 3 erases what the flash holds | Without them the board has nothing to boot from after step 3 |
| A computer with Python 3.8 or later, pyserial, and a checkout of this repository | It must reach the BMC's web server: HTTPS on port 443 on the production build, plain HTTP on port 80 on the test build. Give the address with nothing in front of it: the test asks 443, then 80. Either way give `-k`: the production build's certificate is one it made itself, and the test build has none. With `ping` installed, the passes over the whole flash also report ping times. The commands on this page are for Linux | |
| A meter and a scope, and a way to find the MCU's pins of steps 1 to 3 on the board | The meter for questions 1 and 2 and for step 1. The scope for step 3, and in step 2 for a flash that does not answer | |
| Somebody at the board | For step 4: the board's power is taken away with a button on the board | |

## Step 1: hold the flash and measure

The BMC turns the mux to itself for as long as you ask. It sends the
flash nothing: this step works where no flash answers, and writes
nothing. The hold is a command of the board validation build,
`nor hold`, so for this step the BMC runs the board's `test` variant,
`atlantis_slt_mcu/stm32f746xx/test`
([board-test.md](board-test.md)). Step 3's `interlock` test is a hold
too, so that step passes in full on the test build alone: on the
production build the run skips it and ends as `INCOMPLETE`. The other
steps run on either build. The test build serves plain HTTP, so
the runs on it take `--insecure`.

Have the answer to question 1 first. Then reset the BMC, so that the
readings are those of a BMC that has not used the flash since it
booted: type `bmc reboot` in its shell, and wait for
`BMC boot complete` and for `Address:` on its console. Until the first
probe or write after a boot, the BMC drives none of the flash's
signals: the row of the chip select in the table below is about that
state. Before you start the run, take the readings of the column
`Before and after`, and close the terminal program: the run needs the
port to itself. On a first board, keep its logs:

```
$ scripts/bringup/test-nor.py -k --tty TTY --log-dir logs/BOARD BMC hold:300
```

`hold:300` holds the flash for five minutes, which is enough for the
measurements. `hold` alone holds it for a minute. The option
`--log-dir` can be left out: the shortest form of the command is
`scripts/bringup/test-nor.py -k --tty TTY BMC hold`. The run asks for the
BMC's admin password.

While the flash is held, the run shows one line and draws it again as
the seconds pass. It says `measure now`, then how far the hold is:

```
RUN  hold            measure now: 12 of 300, 0:12
```

The run below is a hold of a minute on the simulated board of
[Try it without a board](#try-it-without-a-board), which is why the
address is `http://127.0.0.1:8481` and the console `/dev/pts/1`. You
do not type those for a board. That line is not in it: it is drawn
over when the hold ends.

```
$ scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481 hold
=== 2026-12-11 10:00:13 test-nor http://127.0.0.1:8481, the boot flash path of an Atlantis SLT
        board: hold
    Log: /tmp/test-nor-20261211-100013-w595f9jm/test-nor-results.log
Admin password of the BMC at 127.0.0.1:
First, a look that writes nothing:
  ok    127.0.0.1 answers on port 8481 and takes the password
  ok    the console on /dev/pts/1 is this BMC's
  ok    firmware sim, flash boot-flash: idle, the host is off
  ok    no flash is asked for: hold leaves it alone
To run: hold. About a minute, going by what a flash module on the stand-in took: no Atlantis board
        has been timed.
PASS hold               60.5 s  the mux was turned to the BMC for 60 s
=== PASS: 1 passed, in 1 min 1 s
    Nothing was written to the flash.
    This was not the validation of the board: that is every test of
        `scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481`, passed in one run.
    Log: /tmp/test-nor-20261211-100013-w595f9jm/test-nor-results.log
```

Measure again while the line says `measure now`, and a third time after
the result line. This repository names these points by the MCU's pins
only. It does not say where they are on the board.

| Where | Expect while the flash is held | Before and after |
| --- | --- | --- |
| PE5 (QSPI_MUX_EN) | low | low. On a scope it is high for the moment in which PE6 and PE7 change |
| PE6 and PE7 (IN1 and IN2 of the mux) | high | low |
| The flash's chip select, at PB6 of the MCU and at the flash | high at both, 3.3 V on a meter. Pull-ups hold the line, the MCU's own and the board's R212 and R139, 4.7K to P3V3 on either side of the mux: nothing drives it before the first probe | high at PB6. At the flash R139 pulls the line up; what the SoC's side of the mux does to it is not in this repository |
| Port E as the MCU reads it: type `devmem 0x40021010` in the BMC's shell. Bits 7, 6 and 5 of the value are IN2, IN1 and EN | 110: the second hexadecimal digit from the right is `c` or `d` | 000: that digit is `0` or `1` |
| The mux as the BMC has it: type `mux BootFlash` in the BMC's shell. The `SoC` behind the name is where the mux rests, not where it is | The line ends `of SoC BMC Off, on BMC for boot-flash, not routed by hand` | The line ends `of SoC BMC Off, not routed by hand` |

To type `devmem` or `mux BootFlash` while the flash is held, hold the
flash with `nor hold 300` in the shell and not with a run: for a run
the terminal program has to be closed.

If a reading is not as expected:

| What you see | What to do |
| --- | --- |
| The run fails with `flash mux held` or `flash mux not routed` | The BMC's firmware did not get the mux for the hold. The run says what to check |
| PE5 is high before the run | The mux is disconnected: the board pulls its enable line up, and a BMC that runs drives it low. The SoC cannot reach the flash either. Stop, and see whether the BMC runs |
| PE6 or PE7 is not high, or PE5 not low, while the flash is held | The jumpers J57 and J58 strap IN1 and IN2, and the MCU's outputs must override them: look there first. Do not go on to step 2 |
| PE6 and PE7 are at different levels | The mux has part of the flash's signals at the SoC and part at the MCU. Press Ctrl-C to end the hold, and do not go on |
| PE6 or PE7 is still high after the result line | The BMC still has the flash: type `nor status` in its shell, and `mux BootFlash`, which names who holds the mux. A BMC that stopped on a fatal error keeps the mux until it is reset with the button B3 |
| `devmem` reads as expected and the meter does not | The fault is between the MCU's pin and the point that you measure |
| The chip select is low, or between the rails, while the flash is held | The pull-ups do not hold the line high against the board. Write the level down: step 2 shows whether the first probe after a boot suffers from it |

Things to know:

- **The flash's write-protect and reset pins** carry nothing from the
  BMC in this hold, which comes before the first probe or write. Look
  at them in step 3, while `zero` runs.
- **A single hold lasts ten minutes at most.** With a number above
  600, the test starts one hold after another, and the mux goes back
  to the SoC for a moment in between.
- **To end a hold early**, press Ctrl-C. The test then tells the BMC
  to stop the hold, and the mux goes back to the SoC.
- **Without the test**, `nor hold` in the BMC's shell does the same
  for a minute and `nor hold 300` for five, and `nor abort` ends it:
  they are what the test types. A production image has no `nor hold`:
  the run then says so, and which build to flash. `mux BootFlash BMC` does not: the BMC
  routes this mux for a job only, and refuses to route it by hand.

## Step 2: check that the flash answers

Have the answers to questions 1 and 2 first. Then reset the BMC again:
type `bmc reboot` in its shell, wait for `BMC boot complete` and for
`Address:`, and close the terminal program. The first probe after a
boot is the one to watch. It starts the BMC's flash driver, and from
then on the MCU drives the flash's signals.

```
$ scripts/bringup/test-nor.py -k --tty TTY --log-dir logs/BOARD BMC probe
```

The run takes its first look and then probes the flash three more
times. For each probe the BMC turns the mux, reads the flash's ID,
holds the third byte of the ID against the size that the board's
devicetree gives the flash, and turns the mux back. It writes nothing,
and it asks only for the password.

What you should see: in the first look a line that starts
`ok    a flash answers: c2 20 18, 16777216 bytes (16 MiB)` and ends
`it is the first job since the BMC booted`. The size in that line is
the devicetree's, not one that the flash gave. Then a line that starts
`PASS probe`, then `=== PASS`, then a line that says
`This was not the validation of the board`. That last line is right:
the validation is step 3.

Do this step three times, each time from the reset on.

| What you see | What it means, what to do |
| --- | --- |
| The lines above, all three times | The mux gives the flash to the BMC, and the flash answers as the SLT's part every time, the first time after a boot too. Go on |
| The same, but the `ok` line ends in `the job before it had not reached the flash`, or in neither of the two | A job has run since the BMC booted. Where the line ends in `the job before it had not reached the flash`, that job was a hold, or one that failed before it knew the flash, and this probe may still have been the one that started the flash driver. Where it ends in neither, a job had reached the flash, and the driver had started before this run. Either way this run was not the first job after the boot: reset the BMC, and run the line again |
| `FAIL look` with the explanation `cold`: the line under it starts `What it means (cold)`. Then `PASS probe`, and `=== FAIL: look failed` | The first probe found no flash, and one two seconds later did, and before them the BMC's status showed no job that had reached the flash: the first probe may have been the one that starts the flash driver. In that job the mux turns before the flash driver starts, and until the driver has started only pull-ups hold the flash's chip select, the board's R212 and R139 and the MCU's own. The run goes on, because the driver has started now, and the look counts as failed: the result is `=== FAIL` whatever the tests do. Run the line again. This is a finding about the board, not a reason to stop: write down whether it happens after every reset, and go on |
| `FAIL look` with the explanation `no-flash` | No flash answered either probe. A mux that did not turn and a flash that is not there look the same from the BMC. The explanation says how to read the ID that came. Then: the table of step 1, question 1, and a power cycle of the board if the host has run |
| `FAIL look` with the explanation `part` or `unsupported` | A flash answers, but not one that the test or the BMC takes for the SLT's. Nothing was written. Compare the ID in the `FAIL` line with the marking of U19. An ID that changes from run to run is not another part: it points at the signals |

For a scope on a flash that does not answer: a look whose probe finds
no flash probes once more, two seconds later, and each `nor probe` in
the BMC's shell is one more probe. At the MCU the signals are PB6
(chip select), PB2 (clock), PF8 (data to the flash) and PF9 (data from
it, which the MCU pulls down).

`probe:200` in place of `probe` is for a flash that answers the look:
200 probes in a row. A probe that fails ends the test. A probe that
reads another ID than the look found fails it at its end.

## Step 3: run the validation

```
$ scripts/bringup/test-nor.py -k --tty TTY --log-dir logs/BOARD BMC
```

Without the log directory the command is
`scripts/bringup/test-nor.py -k --tty TTY BMC`.

The run has four parts.

**1. A first look that writes nothing.** The run prints it as `look`.
It checks that:

- the BMC answers and has the boot flash writer;
- the console is this BMC's: the BMC logs a request that it turns
  down, and the look sends one that it turns down before anything is
  written;
- the host is off and the flash is free;
- the flash answers, with one probe, and is the SLT's part: its ID is
  `c2 20 18`, which fits the 16 MiB that the board's devicetree gives
  the flash.

| The look finds | The run |
| --- | --- |
| The BMC does not answer, the console is not its console, the host is on, somebody else is using the flash, or the BMC's SD card writer has a job | Stops as `NOT READY`. Put it right and run again |
| No flash answers, or the flash that answers is not the SLT's part | Fails, and says what to check |

In both cases nothing has been written.

One failure of the look does not stop the run. Where no flash answers
the first probe and one answers a probe two seconds later, and no job
had reached the flash before, the look fails with the explanation
`cold`, the tests run, and the result is `=== FAIL`:
[step 2](#step-2-check-that-the-flash-answers) says what that means.

**2. A question.** The run says what it is about to overwrite, and
that the last test leaves the flash blank. Type `yes` to go on.

**3. The tests**, in this order: `probe`, `interlock`, `zero`,
`unique`, `reread`, `client`, `erase`.
[What each test shows](#what-each-test-shows) describes them. While a
test runs, a line says what it is doing and how far it is. Each test
ends with a line that starts `PASS`, `FAIL` or `SKIP`. `SKIP` means
that the test could not run.

**4. The result.** One line, then what the flash holds now and where
the log is.

| The result line starts with | Meaning | Exit status |
| --- | --- | --- |
| `=== PASS` | The first look and every test that ran passed | 0 |
| `=== FAIL` | The first look or a test failed | 1 |
| `=== INCOMPLETE` | Nothing failed, but a test was skipped (`SKIP`) or the run stopped before it (`NOT RUN`) | 3 |
| `=== NOT READY` | The run could not start, and it says why. This is not a fault of the boot flash path | 3 |
| `=== INTERRUPTED` | You pressed Ctrl-C. The line says where. If a test was running, a line that starts `STOP` names it | 130 |

A command line that makes no sense ends with exit status 2.

**The board is validated** when all seven tests passed in one run. The
run then prints `That is the BMC's side of the boot flash path`. A
pass of only some tests prints
`This was not the validation of the board` instead. Steps 4 and 5
still have to be done after a validation that passed:
[What a pass does not show](#what-a-pass-does-not-show).

Things to know:

- **The time.** The run estimates about 12 minutes for itself and
  prints the estimate before it asks. The estimate comes from what a
  sector of another flash part took on the stand-in on 2026-12-11:
  [nor-nucleo.md](nor-nucleo.md#6-what-it-measured). No Atlantis board
  has been timed.
- **What is overwritten.** The tests write every sector of the flash,
  and the last one leaves it blank. Treat everything in it as lost.
  That includes the megabyte that the devicetree marks for a firmware
  update of the BMC, which nothing uses yet:
  [nor.md](nor.md#known-issues-and-open-questions), "Whose flash is
  it?".
- **Keep the host off until step 5.** The BMC refuses host power on
  while a job runs, and not between two tests or two steps. The flash
  holds test data or nothing all that time.
- **One test asks for a real power on.** `interlock` expects the BMC
  to refuse it. The host stays off unless that refusal fails: the run
  then says `THE HOST IS ON`, powers the host off again and stops, and
  the tests behind `interlock` are not run. The test also asks for a
  power off, which the BMC takes: the host is off already, a flash job
  holds none of its rails, and the hold goes on.
- **The scope, while `zero` runs.** `zero` is one job, which has the
  flash for about two minutes of that estimate. Look at the flash's
  write-protect and reset pins, PF7 and PF6 at the MCU, during a
  transfer and between two. The MCU drives PF7 low and PF6 high there
  (question 2): write down what you see. A level between the rails
  means that the board and the MCU drive the pin against each other.
  Look at the clock (PB2, 8 MHz) and the data lines (PF8, PF9) too.
- **`--yes`** answers the question for you. It is for scripts. The
  password is still asked for unless `--password-file` gives it. A run
  whose input is not a keyboard, as when a script starts it, cannot
  ask: without `--yes` it writes nothing and ends as `NOT READY`.
- **Where the output goes to a file or a pipe**, the line that says how
  far a test is comes every 30 s.
- **Ctrl-C stops the test, and the BMC's job with it.** The test stops
  a hold of its own. If it was sending an image, the BMC ends that
  write when the connection closes: it finishes the sector that it has
  begun and begins no other. The flash then holds part of that test's
  data.

This is a run that passes, again on the simulated board. Its times
mean nothing.

```
$ scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481
=== 2026-12-11 10:00:01 test-nor http://127.0.0.1:8481, the boot flash path of an Atlantis SLT
        board: probe interlock zero unique reread client erase
    Log: /tmp/test-nor-20261211-100001-6ujv02hb/test-nor-results.log
Admin password of the BMC at 127.0.0.1:
First, a look that writes nothing:
  ok    127.0.0.1 answers on port 8481 and takes the password
  ok    the console on /dev/pts/1 is this BMC's
  ok    firmware sim, flash boot-flash: idle, the host is off
  ok    a flash answers: c2 20 18, 16777216 bytes (16 MiB), in sectors of 4096 bytes; it is the
        first job since the BMC booted
To run: probe interlock zero unique reread client erase. About 12 minutes, going by what a flash
        module on the stand-in took: no Atlantis board has been timed.
THE BOOT FLASH WILL BE OVERWRITTEN with test data. Nothing puts back what it held. erase comes last
        and leaves it blank.
Host power on is refused while a job runs.
Overwrite the boot flash of the board at 127.0.0.1? Type yes to go on: yes
PASS probe               0.3 s  3 probes, 0.1 s each: c2 20 18, 16777216 bytes (16 MiB) each time
PASS interlock           0.4 s  the flash held: Redfish On answered 503, logged, the host stayed
                                off; ForceOff answered 204, and the hold went on
PASS zero                3.2 s  16 MiB in 2.7 s: 4096 sectors written, 1 ms each, 0 RX buffer errors
                                on the console, 0 of 13 pings lost (avg 0.057 max 0.101 ms), GET
                                /nor avg 1 max 1 ms over 2
PASS unique              3.4 s  16 MiB in 2.7 s: 4096 sectors written, 1 ms each, 0 RX buffer errors
                                on the console, 0 of 14 pings lost (avg 0.061 max 0.069 ms), GET
                                /nor avg 1 max 1 ms over 2
PASS reread              0.4 s  nothing was written: all 17 parts of the flash hold unique's data
PASS client              0.4 s  1048576 bytes at 0x400555: ok, crc32 14473894 (257 sectors written,
                                0 unchanged); then: ok, crc32 14473894 (0 sectors written, 257
                                unchanged)
PASS erase               3.2 s  16 MiB in 2.7 s: 4096 sectors written, 1 ms each, 0 RX buffer errors
                                on the console, 0 of 13 pings lost (avg 0.063 max 0.106 ms), GET
                                /nor avg 1 max 1 ms over 2
=== PASS: 7 passed, in 11 s
    The flash is blank: erase has left every sector of it at ff.
    That is the BMC's side of the boot flash path. Four things this run cannot see, and
        docs/nor-slt.md, "What a pass does not show", says how to check each: that the mux gives the
        flash back to the SoC, what the flash's write-protect and reset pins do while the BMC has
        it, that the flash keeps its data without power, and that the SoC boots from what the BMC
        wrote.
    The boot images are to be written before the host is powered on: scripts/nor-write.py.
    Log: /tmp/test-nor-20261211-100001-6ujv02hb/test-nor-results.log
```

## Step 4: power cycle and reread

The BMC reads every sector back through the same signals that it wrote
through, and nothing reads a soldered flash outside its board. So no
step can compare the flash with what the BMC was sent, as a card
reader does for an SD card. What a board can still show is that the
flash keeps its data without power. This step does that.

Do it after a run of step 3 that passed. That run left the flash
blank, so first write data that differs in every page:

```
$ scripts/bringup/test-nor.py -k --tty TTY --log-dir logs/BOARD BMC unique
```

The run ends with `=== PASS: 1 passed` and says
`The flash holds test data, from unique`. Then:

1. Take the board's power away and give it back, **never while a run
   or a job is in progress**: a write that loses its power can leave a
   sector half erased. The button B1 disables the board's 12 V. Hold
   it until the LED DS3 (12V Ready) has been dark for some seconds, so
   that the flash's 3.3 V has gone too. A reset of the BMC is not
   enough, because the flash keeps its supply.
2. Wait for `BMC boot complete` on the BMC's console. The MCU is on
   the flash's 3.3 V: no new boot means that the power was not off.
3. Type `power state` in the BMC's shell: the host must be off. If it
   is on, auto power-on is enabled and the SoC has started from test
   data: type `power off` and `config host auto_poweron disable`, and
   cycle the power once more.
4. Close the terminal program and run the same line with `reread`:

   ```
   $ scripts/bringup/test-nor.py -k --tty TTY --log-dir logs/BOARD BMC reread
   ```

5. When `reread` has passed, run the line once more with `erase` in
   place of `reread`. It leaves the flash blank for step 5.

`reread` sends the data of `unique` again. The BMC writes a sector
only where it differs from what it is sent, so the run asks before it
starts, as every run that can write does.

| What you see | What it means, what to do |
| --- | --- |
| `PASS reread` with `nothing was written: all 17 parts of the flash hold unique's data`, then `=== PASS: 1 passed` | Every sector held its own data after the power cycle. Go on to `erase` |
| `FAIL look` with the explanation `cold`, then `PASS reread` as above and `=== FAIL: look failed` | The look of this run is the first job after the boot, and it fails as in step 2 on a board that showed `cold` there. The run goes on, and what `reread` found stands: every sector held its own data. Go on to `erase` |
| `FAIL reread` with `the flash does not hold unique's data: no sector of the first part did`, and the explanation `changed` | No sector of the first 64 KiB held the data. The BMC has written that part, and the test stopped there. Was `unique` the last test that wrote the flash? If it was, the flash lost its data |
| `FAIL reread` with `sectors that differed and were written again:`, where they are, and the explanation `changed` | Sectors in those parts held other data, and the BMC has written them again. Run the line with `unique reread` in place of `reread`, without a power cycle: sectors that differ again, in other places each time, point at the signals and not at the flash. To see whether the flash loses data without power, do the whole step once more |

## Step 5: have the SoC boot from the flash

After step 4 the flash is blank. This step needs the answers to
question 3 of [Questions to ask first](#questions-to-ask-first). The
host is still off.

1. Write each boot image to its place in the flash:

   ```
   $ scripts/nor-write.py --insecure --password-file pw.txt --offset N BMC IMAGE
   ```

   `pw.txt` is a file whose one line is the BMC's admin password:
   without that option the tool asks for it. `IMAGE` is the image, and
   `N` the byte of the flash at which it starts, as a decimal number or
   as a hexadecimal one behind `0x`. `--insecure` is needed, as `-k`
   is for the test, because a new BMC has a certificate that it made
   itself. The last line that the tool prints
   starts with `ok, crc32` and a number, and counts the sectors that
   the BMC wrote and those that held the image already. The image
   takes the same path to the flash as the test's data, and the BMC
   reads every sector back and compares. Each image is a write of its
   own, and nothing checks that two images do not overlap. If the tool
   ends with a line that starts `nor-write:`, keep the host off and
   see
   [When a write fails or stalls](nor.md#when-a-write-fails-or-stalls).
   [Writing the boot flash](../README.md#writing-the-boot-flash) in the
   README says more.
2. Set the boot-mode switches on J42 for a boot from the flash.
3. Type `power on` in the BMC's shell, and watch the host's consoles.
   The BMC's web interface shows them: open `https://BMC` in a browser
   and log in with the admin password. The RCPU console has the RCPU
   boot ROM and HILT, and the Host console OpenSBI and Linux. A USB
   cable on J71 does not show them while the BMC runs, and can hold
   the SoC in reset.
4. Type `power off` when you are done.

A boot of the SoC from the flash is the only proof of two things: that
the mux gives the flash back to the SoC, and that the SoC reads what
the BMC writes.

A boot that fails proves nothing about the mux by itself. The hardware
reference says what else keeps the SoC in reset, under "SoC reset".

## When a test fails

Under a `FAIL` the run prints what it knows. This is a board whose
flash does not answer. It is the simulated board again.

```
$ scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481
=== 2026-12-10 21:22:49 test-nor http://127.0.0.1:8481, the boot flash path of an Atlantis SLT
        board: probe interlock zero unique reread client erase
    Log: /tmp/test-nor-20261210-212249-5c4gb3hi/test-nor-results.log
Admin password of the BMC at 127.0.0.1:
First, a look that writes nothing:
  ok    127.0.0.1 answers on port 8481 and takes the password
  ok    the console on /dev/pts/1 is this BMC's
  ok    firmware sim, flash boot-flash: idle, the host is off
FAIL look                2.3 s  the BMC says: no flash (the ID read: none)
     Its console: <err> flash_stm32_qspi: SFDP magic 00000000 invalid
     Its console: <err> wallabmc_nor: boot-flash: no flash
     What it means (no-flash): No flash answered the BMC. It turned the mux U21 to itself and
         started its flash driver, if no job had started it since the BMC booted. The driver starts
         by asking the flash for its parameter table, and a driver that has started is asked for the
         flash's ID: one that begins 00 or ff is no flash's. A mux that did not turn, a flash
         without supply or held in reset, a flash that the SoC's firmware left in a mode that
         single-line commands do not reach, and a break in the chip select, the clock or a data line
         look the same from here. Where the flash had answered before in this run, it has stopped
         answering.
     What to check:
       - The ID in the result line: none means that the flash driver could not start; 00 00 00 that
         nothing drives the flash's data output, PF9 at the MCU, which the MCU pulls down; ff ff ff
         that the line is held high.
       - The BMC's console (channel C of the USB bridge behind the USB-C port J39, 115200 8N1) has
         the flash driver's own line before the one of the writer. `SFDP magic ... invalid`: the
         driver asked for the parameter table and what came was none. `the ID reads ...` is the
         writer's, of a driver that had started. The lines are in test-nor-console.log.
       - `scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481 hold` keeps the mux
         turned to the BMC for a minute, the flash left alone, and writes nothing, with a flash or
         without. Measure then at U21: PE5 (QSPI_MUX_EN) low, PE6 and PE7 (IN1, IN2) high. The
         jumpers J57 and J58 strap IN1 and IN2, and the MCU's outputs must override them.
       - With no job running, 3.3 V at the supply pin of U21, pin 8: the mux is on P3V3, as the
         flash is, a rail that is there whenever the board has 12 V.
       - After the host has run, cycle the board's power and probe again: the flash keeps its supply
         while the host is off, and the BMC does not reset it.
       - Power off, continuity of the chip select (PB6), the clock (PB2), the data to the flash
         (PF8) and from it (PF9), each side of U21 by itself: the mux passes nothing without its
         supply.
       - With a scope, triggered on PE6 rising while
         `scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481 probe` runs: the chip
         select, the clock and both data lines, at the MCU and at the flash.
     See: docs/nor-slt.md, "Step 2: check that the flash answers"
NOT RUN: probe interlock zero unique reread client erase (the first look failed)
=== FAIL: look failed; 0 passed, 7 not run, in 4 s
    Explained above: no-flash (under look). `scripts/bringup/test-nor.py --explain` with such a name
        prints it again. What to check comes from the documents, not from a board that failed: take
        it as a start.
    Nothing was written to the flash.
    Log: /tmp/test-nor-20261210-212249-5c4gb3hi/test-nor-results.log
```

How to read it:

| Part | What it is |
| --- | --- |
| The `FAIL` line | What went wrong, in the BMC's words |
| `Its console` | What the BMC logged |
| `What it means` | What the failure says about the board. The name in brackets, here `no-flash`, is the name of this explanation |
| `What to check` | What to measure or look at next. Start here |
| `Now` | The state that the flash and the BMC are left in. Not every explanation has one, and a first look that fails has none: nothing was written |
| `See` | The section of this page, of [nor.md](nor.md) or of [nor-nucleo.md](nor-nucleo.md) that says more about the failure |

`scripts/bringup/test-nor.py --explain` prints all the explanations,
and `--explain no-flash` prints one. This page does not repeat them.

### From what the BMC says to the explanation

| The BMC says | Explanation |
| --- | --- |
| `flash mux held`, `flash mux not routed` | `mux` |
| `no flash` | `no-flash`. In the first look, where a second probe two seconds later found the flash: `cold` if the BMC's status showed no job that had reached the flash since the BMC booted, `unstable` if it showed one |
| `unsupported flash` | `unsupported` |
| `read failed`, `erase failed`, `write failed` | `driver` |
| `verify mismatch` | `cells`. In a pass over the whole flash: `unstable` if a sector took the same data when it was sent once more, `protected` if no sector was written in the whole run |
| `unstable read` | `unstable` |
| `image beyond the flash` | `firmware`: the test sends such an image only where it expects this error |
| `upload stalled`, `upload ended early` | `upload`. After an HTTP 500: `slow` |
| `aborted` | `aborted` |

A flash that answers the first look and is not the SLT's part has the
explanation `part`: the BMC reports no error for it.

The explanations fall into groups:

| Explanations | What they are about |
| --- | --- |
| `name`, `unreachable`, `refused`, `redirect`, `login`, `no-service`, `stranger`, `host-on`, `power-busy`, `busy`, `tty` | The run could not start, or could not go on. Something to put right. They say nothing about the boot flash path |
| `no-flash`, `cold`, `part`, `unsupported`, `driver`, `cells`, `protected`, `unstable`, `changed`, `stalled`, `slow` | The flash and the path to it on this board |
| `mux`, `interlock`, `load`, `client`, `firmware`, `upload`, `aborted` | The BMC's firmware, its network, or another client |
| `reset`, `gone` | A BMC that stopped answering: its supply, its network or the firmware |
| `log` | No explanation fits. The log has what happened |

Things to know:

- **A failure does not stop the run.** The tests that follow say more
  about the same board. An explanation that was printed once is only
  named the next time.
- **The run stops early in five cases.** The first look fails, with
  another explanation than `cold`. `interlock` fails with the
  explanation `interlock`: the BMC lets the host be powered on during
  a job, and the run writes nothing to a flash that a running SoC may
  have. The BMC no longer answers. A job is stuck in the BMC. Or the
  console is lost. A line that starts `NOT RUN` then names the tests
  that were left.
- **A `FAIL` with no explanation under it is not about the board.**
  The `FAIL` line itself says which of these it was: the test itself
  broke; a file on this computer could not be used; or the console was
  lost.
- **How far to trust the explanations.** They were written from the
  hardware reference, [nor.md](nor.md), [nor-nucleo.md](nor-nucleo.md)
  and this page. The console lines that they quote are the firmware's
  own, from `src/nor.c`, `src/muxes.c`, `src/power.c`, `src/main.c`
  and `src/dhcp.c`, and those of Zephyr's STM32 QUADSPI flash and
  Ethernet drivers.
  Where those do not state that a failure has a meaning or leads to a
  check, the explanation says `(inferred)`. One of them has met a
  real failure: `cells`, on the stand-in, whose flash module has
  sectors that do not program. The first failure of an Atlantis board
  may be one that they do not foresee, or it may fit another
  explanation than its true cause.

### A sector that does not read back as written

`zero`, `unique` and `erase` each send the whole flash in one request.
Where a sector does not read back as it was written, the BMC ends
that job with `verify mismatch`. The test notes the sector, sends it
once more by itself, and goes on behind it with a new request. It
sends only the first eight such sectors of a pass once more, and gives
the pass up at the two hundredth. This is the simulated board with a
cell that does not program in each of three sectors, in the validation
of step 3:

```
FAIL zero                4.6 s  3 sectors did not read back as written: 0x184000-0x186fff; sent once
                                more, 0 of the first 3 took the data (16 MiB in 2.9 s: 4093 sectors
                                written, 1 ms each, 0 RX buffer errors on the console, 0 of 15 pings
                                lost (avg 0.067 max 0.145 ms), GET /nor avg 1 max 1 ms over 2)
     Its console: <err> wallabmc_nor: boot-flash: verify mismatch at 0x184000
     Its console: <err> wallabmc_nor: boot-flash: verify mismatch
     Its console: <err> wallabmc_nor: boot-flash: verify mismatch at 0x186000
     Its console: <err> wallabmc_nor: NOR write: failed with 15171777 bytes of the request to come
         (err=-5)
     What it means (cells): A sector did not read back as it was written, and the flash driver had
         reported no error: the BMC reads every sector back because the driver reports neither a
         failed erase nor a flash that is write-protected. In a pass over the whole flash the test
         sent such a sector once more by itself, and it failed again, while other sectors took their
         data: cells that do not program or do not erase, or a range of the flash that is protected.
     What to check:
       - Which sectors: the result line has their ranges, and the log all of them, in a line that
         starts `refused:`. Run the test again: the same sectors every time are the flash's own,
         other sectors every time are the signals (inferred).
         `scripts/bringup/test-nor.py --explain unstable` has what to check for those.
       - The BMC's console (channel C of the USB bridge behind the USB-C port J39, 115200 8N1) has
         the address of each: `verify mismatch at 0x...`. The lines are in test-nor-console.log.
       - The block protection bits in the flash's status register protect a range of it. The BMC
         never writes that register, so bits that are set stay set.
     Now: A sector that did not take its data may hold neither the old data nor the new. The BMC has
         given the flash back to the SoC.
     See: docs/nor-slt.md, "When a test fails"
```

The result line has how many sectors did not read back as written and
their address ranges. It has twelve ranges at most: the log has all of
them, in a line that starts `refused:`. Behind them it says how many of
the sectors that were sent once more took the data then. If none did,
the explanation is `cells`. If one did, it is `unstable`. In the
brackets is what the pass did otherwise: the sectors that the BMC
wrote, and those that `held the data already and prove nothing`, where
the flash had some.

The explanation `unstable` names `nor_slow.overlay`, which is in
`boards/tenstorrent/atlantis_slt_mcu/support`: its first lines say how
a build takes it.

### A job that stands still

The BMC reports a job that has not moved for 15 s as stalled, which
`nor status` in its shell shows. The test then waits for it, up to
30 s (`--stall-wait`), and the line that says what it is doing says
that the job does not move. Do nothing meanwhile, because such a job
can go on by itself:

- The BMC's flash driver waits for the flash to say that it is ready,
  and has no time limit for that. A job whose flash is slow to answer
  goes on when the flash answers.
- If the flash takes no data during an upload, the BMC gives the upload
  up after 5 s and answers HTTP 500. The test waits for the job in the
  same way.

A job that is still there after that wait is stuck. `nor abort` does
not end it, because the BMC acts on an abort between two sectors.
Until the BMC is reset, it refuses to power the host on and keeps the
mux turned to itself. That is how the sources read. No board has shown
it.

### If a job is stuck

Only a reset of the BMC ends a stuck job. Do this, in this order:

1. Look with a scope at the flash's data output, PF9 at the MCU, which
   the flash driver keeps asking. The MCU pulls that line down, so a
   flash that is not connected reads as ready. A flash whose output
   stays high stalls a job.
2. Find out whether auto power-on is enabled. Type `config show` in
   the BMC's shell: `Host auto poweron: 1` means that it is. The first
   look also says so, in a line that says `auto power-on is enabled`.
   If it is enabled, type `config host auto_poweron disable` in the
   BMC's shell. If you leave it enabled, the BMC powers the host on
   after the reset, with a flash that holds test data.
3. Reset the BMC: type `bmc reboot` in its shell, send the Redfish
   action `Manager.Reset`, or press the button B3. The reset gives the
   flash back to the SoC: the mux is at the SoC from the BMC's boot
   on.
4. Probe the flash again, as in
   [step 2](#step-2-check-that-the-flash-answers), to see whether the
   flash answers.

**Do not use the button B2 for this.** Held for ten seconds, it clears
the BMC's settings, the admin password among them, and then reboots
the BMC.

**If the BMC answers nothing at all**, neither on the network nor on
its console, press the button B3.

A BMC that stops on a fatal error prints `Halting system!` on its
console. It then stays stopped until B3 is pressed. The mux lines stay
as the job had them: if a job had the flash, the SoC does not get it
back until then.

### The log

The log has every line of the run except the line that says how far a
test is. Of the questions it only records that they were answered: the
password is not in it. It is in a new directory under the system's
temporary directory, and the run names that directory at its start and
at its end.

`--log-dir logs/BOARD` puts the log in that directory instead. Use one
directory for each board: each run adds to it. The console's log is in
the same directory.

## Words used here

| Word | Meaning |
| --- | --- |
| BMC | The board's management controller: the STM32 microcontroller (MCU) that runs the WallaBMC firmware |
| MCU | That microcontroller, where this page means the chip and its pins |
| boot flash writer | The part of the BMC's firmware that does the jobs with the flash. Not a device: [nor.md](nor.md) |
| host, SoC | The processor that the board is built around. The BMC powers it on and off |
| boot flash | U19, the flash that the SoC boots from: an MX25L12833F with 16 MiB, whose ID is `c2 20 18` |
| mux | U21, the switch that connects the flash either to the SoC or to the BMC |
| sector, page | A sector is what the flash erases at a time, 4 KiB. A page is what it programs at a time, 256 bytes. An erase sets every bit of a sector to 1, and programming can only turn a 1 into a 0 |
| blank | Erased: every byte reads `ff` |
| job | One piece of work that the BMC does with the flash: a probe, a hold or a write |
| probe | A job that reads the flash's ID and holds it against the size that the board's devicetree gives the flash. It writes nothing. The first probe or write after a boot of the BMC also starts the BMC's flash driver |
| hold | A job that turns the mux to the BMC and leaves the flash alone |
| first look | What every run does first: it checks the BMC and, unless the run is only a `hold`, probes the flash once. The run prints it as `look` |
| the validation | The seven tests of step 3, all passed in one run |
| stalled, stuck | A job that has not moved for 15 s is stalled. It may still go on. One that does not is stuck |
| the stand-in | A NUCLEO-F756ZG development board with a flash module on jumper wires, which ran earlier forms of the firmware while there was no SLT: [nor-nucleo.md](nor-nucleo.md) |

## What each test shows

| Test | What it shows about the board | What it writes |
| --- | --- | --- |
| the first look | The BMC is reachable and has the boot flash writer, and the host is off. The mux gives the flash to the BMC. The flash answers on one data line at 8 MHz: its ID is `c2 20 18`, whose third byte fits the 16 MiB that the board's devicetree gives the flash | nothing |
| `probe` | The same, three more times. The mux turns to the BMC and back each time, and the flash answers each time with the same ID | nothing |
| `interlock` | While a job has the flash, the BMC refuses to power the host on: the SoC and the BMC never have the flash together. It takes a power off, and the job goes on: a flash job holds none of the host's rails. The job here only holds the flash | nothing |
| `zero` | `00` goes over the whole flash, and every sector programs: no write protection, and no cell that stays at 1 | every sector |
| `unique` | Data that differs in every page of 256 bytes goes over the whole flash, and every sector takes data of its own. After `zero`, every sector has to be erased for it | every sector |
| `reread` | The data of `unique` is sent again, in 17 parts, and nothing has to be written: every sector still holds its own data. Run alone after a power cycle, it shows that the data survived | nothing, unless a sector has changed |
| `client` | `scripts/nor-write.py`, the tool that images are written with, writes a megabyte at a place inside a sector, twice: the tool works with this board, and its second run finds nothing to write | a megabyte, from `0x400555` |
| `erase` | `ff` goes over the whole flash, and every sector erases. The flash is left blank | every sector |

More on four of them:

- **`zero`, `unique` and `erase`** are the passes over the whole
  flash. In this order no sector is left out: after `zero`, `unique`
  has to erase every sector, and `erase` again. The result line of
  each has the sectors that the BMC wrote and the time for one, the
  Ethernet driver's errors on the console, the pings to the BMC
  meanwhile, where `ping` is installed, and how long the BMC took to
  answer `GET /nor` meanwhile. A slow sector is not a failure:
  these will be the first times for an Atlantis board. On the
  stand-in, with an earlier form of the writer and another flash part,
  the three passes took 136 s, 314 s and 232 s on 2026-11-30.
  [nor-nucleo.md](nor-nucleo.md#6-what-it-measured) has more.
- **`reread`** sends 64 KiB first, then the rest in parts of up to a
  megabyte. A flash that does not hold the data is known by the first
  part, before the BMC has written all of it again.

Every write is checked in three ways:

1. Over HTTPS, TLS protects the image on its way to the BMC.
2. The BMC reads every sector back when it has written it, and
   compares it with what it was sent. A sector that it does not write
   is one that it has read and found to hold the image's bytes.
3. The test compares the CRC-32 that the BMC worked out over the image
   as it received it with its own, and the sectors that the BMC counts
   with those that the image reaches into.

The flash's own signals carry no checksum. The read-back is the only
check of what the flash holds, and it comes through the same signals
as the write.

## What a pass does not show

The BMC reads the flash back through the same signals that it wrote
through, and it does not read the mux lines back. So a validation that
passes has shown the BMC's side only. Four things are left:

| Not shown by a pass | How to check it |
| --- | --- |
| The mux gives the flash back to the SoC | The meter of [step 1](#step-1-hold-the-flash-and-measure) sees the mux lines go back. Only [step 5](#step-5-have-the-soc-boot-from-the-flash) proves it |
| What the flash's write-protect and reset pins do while the BMC has the flash | Question 2 of [Questions to ask first](#questions-to-ask-first), and the scope of [step 3](#step-3-run-the-validation) |
| The flash keeps its data without power | [Step 4](#step-4-power-cycle-and-reread) |
| The SoC boots from what the BMC wrote | [Step 5](#step-5-have-the-soc-boot-from-the-flash) |

No test here checks these:

- What another reader finds in the flash. Nothing but the BMC has read
  it: the writer has no request that returns what the flash holds. The
  SoC is the first other reader, in step 5.
- A loss of power in the middle of a write.
  [When a write fails or stalls](nor.md#when-a-write-fails-or-stalls)
  says what it can leave, and how to write the image again.
- A flash of another part or size. A run for an SLT stops at its first
  look: [Flash parts](nor.md#flash-parts).

## Other ways to run the test

```
$ scripts/bringup/test-nor.py --list
$ scripts/bringup/test-nor.py -k --tty TTY BMC unique reread
$ scripts/bringup/test-nor.py -k --tty TTY --yes --password-file pw.txt --log-dir logs/BOARD BMC
$ scripts/bringup/test-nor.py -k --tty TTY BMC firmware
$ scripts/bringup/test-nor.py -k --tty TTY BMC all
```

- **Tests by name.** Tests that are written after the address run in
  place of the validation, in the order given. Every run that writes
  asks first. `--list` names the tests.
- **Arguments.** `probe:N` probes N times in place of 3, `hold:N`
  holds the flash for N seconds, `loop:N` makes N writes in a row in
  place of 20, `pieces:N` sends pieces of N KiB in place of 64, and
  `soak:N` lasts N seconds in place of 300. After the name of a set,
  such an argument is for the set's own run of that test: `all soak:60`
  is the set `all` with a `soak` of a minute.
- **Sets.** A set is a group of tests with a name. Give the name of a
  set in place of a test name.

| Set | What it is | When to use it |
| --- | --- | --- |
| `board` | The validation. It is what runs when no test is named | Bring-up of a board |
| `firmware` | What the boot flash writer does with requests, which is the same on every board | After a change to `src/nor.c`: [Testing the flash writer](nor.md#testing-the-flash-writer) |
| `all` | Every test except `hold` | A full regression |

**`firmware` leaves test data in the flash.** It writes the first
megabyte of the flash and the 1365 bytes behind it, a megabyte from
`0x400555` and the last sector. With `erase` behind it, as in
`BMC firmware erase`, the run ends with a blank flash.

**`all` does more than write the flash.** Its test `hoston` powers the
host on, to see that a write is refused meanwhile: the SoC is then out
of reset, for a moment, with test data in its boot flash. Its test
`reboot` resets the BMC in the middle of a write, and is skipped where
auto power-on is enabled. The run names both before it asks.

`stacks`, which is in `all`, is skipped on the image that this
repository builds, and a run with a skipped test ends as `INCOMPLETE`:
it needs an image with the thread analyzer, and
[nor-nucleo.md](nor-nucleo.md#5-the-hardware-test) has its options.

`soak`, which is in `all`, has three connections to the BMC at a time:
that of a write, one that it keeps to ask for the status, and a new
one every 0.3 s. Each of the BMC's HTTP services serves four clients
at a time (`N_HTTP_CLIENTS` in `Kconfig`), and `soak` uses three of
them: close every other client of the BMC first, a browser on its web
interface among them. On the stand-in `soak` ran over HTTPS for five
minutes and for half an hour, on 2026-12-11:
[nor-nucleo.md](nor-nucleo.md#6-what-it-measured).

If a test of `firmware` fails and the run names the explanation
`firmware`, the firmware and the test disagree. Any other explanation
means what it says: the groups in
[When a test fails](#when-a-test-fails) show which are about the
board.

`--nucleo` is for the stand-in of [nor-nucleo.md](nor-nucleo.md). The
run then takes any flash that the BMC can write, also one whose driver
gives no ID, where a run for an SLT takes only its part. Its
explanations name that bench's wiring.

## Try it without a board

[scripts/bringup/nor_sim.py](../scripts/bringup/nor_sim.py) is a
simulated board. Use it to see a run, and a failure, before a board is
on the bench. It listens on this computer only, and its password is
`sim`. Start it in one terminal. Its first line names its console:

```
$ scripts/bringup/nor_sim.py
console /dev/pts/1
Boot flash writer on http://127.0.0.1:8481, password sim
```

and run the test in another, with that console:

```
$ scripts/bringup/test-nor.py --tty /dev/pts/1 --insecure http://127.0.0.1:8481
```

For the power cycle of step 4, start the simulated board with
`--flash FILE`, which keeps the flash in a file, and name a new file.
Run `unique`, stop the simulated board with Ctrl-C and start it again
on that file: it has then been through a power cycle, and `reread`
finds every sector as it was written.

Give the simulated board a fault to see what a failure looks like:

| Command | The simulated board |
| --- | --- |
| `scripts/bringup/nor_sim.py no-flash` | No flash answers |
| `scripts/bringup/nor_sim.py cold` | No flash answers the first probe after a boot, and one does from then on |
| `scripts/bringup/nor_sim.py verify=0x184000+3` | A cell that does not program in each of three sectors |
| `scripts/bringup/nor_sim.py protected` | A flash that takes every command and changes nothing |
| `scripts/bringup/nor_sim.py stall=300000` | The flash stops answering in the middle of a write |

`scripts/bringup/nor_sim.py --help` names the other faults. Two of
its options:

- `--nucleo` makes it the stand-in.
- `--http PORT` puts it on another port than 8481: `--http 0` takes
  any free one.

`scripts/nor-write.py` writes to the simulated board too: give it
`--insecure http://127.0.0.1:8481` for the BMC and `sim` for the password.

The simulated board does not run the firmware.
[Testing the flash writer](nor.md#testing-the-flash-writer) says how
the firmware is tested, and how the test itself is checked against the
simulated board.

## What has run where

| What | Where it has run |
| --- | --- |
| The boot flash writer and the test as they were on that day, when the writer drove the mux lines itself, with a real flash and over HTTPS: `hold`, the validation, the set `firmware`, and every test of the set `all`, on a build for `hoston` and `stacks`. The flash module there has 64 sectors that do not program: `zero`, `unique` and `reread` fail on them, with the explanation `cells`, and every other test passes | The stand-in, on 2026-12-11, on an image with both writers: [nor-nucleo.md](nor-nucleo.md#6-what-it-measured) |
| Earlier forms of the writer and of the test, with the same per-sector logic behind another interface: every sector of a flash module written, compared and erased, a megabyte from that form's client, and one-sector writes for five minutes while the web interface was fetched | The stand-in, on 2026-11-27 and 2026-11-30: [nor-nucleo.md](nor-nucleo.md#6-what-it-measured) |
| The test as it is now, with a probe, a hold and an abort typed on the console: the first look, the question, every test, and the explanations that the simulated faults lead to | The simulated board |
| The writer's hold of a board mux through the BMC's mux subsystem, as it is now: a probe, a hold and writes, with the mux lines read back during a job and after it, and the `mux` command naming the flash as the holder | The firmware on QEMU, in `run_qemu_ci.py` and `run_qemu_nor.py`, on 2026-12-17. The lines drive nothing there. No board |
| The firmware as it is now: the HTTP endpoints over plain HTTP, an image in one request and in pieces, with and without an offset, and the shell's `nor` commands | The firmware on QEMU, over a simulated flash of four sectors of 512 bytes that has no ID |
| The test as it is now, with `--nucleo` and over plain HTTP: the set `firmware`, and the set `all`, in which `stacks` is skipped | The same firmware on QEMU, on 2026-12-17. QEMU's console reached the test through a helper that is not in this repository |
| The upload as it is now, over HTTPS: a megabyte and 200 KiB with `nor-write.py`, in one request and in pieces, and images with curl over HTTP/2 | The firmware built as a Linux program (Zephyr's `native_sim`), on 2026-12-17. It used the computer's sockets in place of Zephyr's TCP and a simulated flash of 2 MiB that has no ID, behind a mux on emulated pins, on a bed that is not in this repository |
| The test as it is now, with `--nucleo` and over HTTPS, with the program's own console: the set `firmware`, and the tests of the set `all` without `reboot`. `stacks` is skipped there. `stall` fails there: that program's web server did not close the silent connection, and the write ended after its own 60 s | The firmware as it is now, built as a Linux program in the same way, on 2026-12-17 |
| The image for the stand-in with `nor_slow.overlay`, the flash at 1 MHz, as the writer was on that day: the set `firmware` | The stand-in, on 2026-12-11 |
| A job of one writer refused while the other has one, both ways: in the shell, and on the stand-in over HTTP as well | The firmware on QEMU, in `run_qemu_ci.py`, on 2026-12-17, and the stand-in on 2026-12-11, as the writers were on that day |
| The MCU's side of the flash's signals: the mux lines during a job, as the writer itself drove them then, the chip select before and after the flash driver starts, and what the QUADSPI does with IO2 and IO3 | The stand-in, on 2026-12-11, read at the MCU through the shell |
| Step 4, the flash's data across a loss of power | No board. On the stand-in a megabyte was found unchanged after a reset of the BMC, which is not a loss of power |
| The mux, the SLT's flash part, the flash's write-protect and reset pins, a boot of the SoC from what the BMC wrote | No hardware |
| The group `nor` of `board-test.py` as it is now: its two checks, with nobody at the bench and with a scripted operator that answers | The simulated board. On 2026-12-30 the firmware built as a Linux program with an emulated Atlantis SLT around it and a flash in RAM that answers as the SLT's part ran the group's earlier form, which sent its images to the BMC's address, over the program's console and over the shell's websocket, on a bed that is not in this repository: `nor fill` has not run on firmware yet |
| Anything at all | No Atlantis board |

An SLT has things that the stand-in does not have, and its first run
will meet them: the mux, another flash part, the pins of the flash
that the stand-in's module leaves unconnected, the board's own traces
and another Ethernet PHY.
