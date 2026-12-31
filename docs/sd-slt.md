# Validating the SD card slot of an Atlantis SLT board

This is the hardware validation of SD card slot S2 for board bring-up.
[scripts/bringup/test-sd.py](../scripts/bringup/test-sd.py) runs on a
computer that is on the network and has the BMC's serial console, and
checks that the board's BMC can reach the card: the slot's power, card
detect, the mux in front of the slot and the six signals to the card.
It writes test data to the card and reads it back. When a test fails,
it says what the failure means for the board and what to check next.

- **It overwrites the card in slot S2.** The old content of the card
  is lost.
- **Ask before the first step.** For every job with the slot, the BMC
  powers part of the host.
  [Questions to ask first](#questions-to-ask-first) has what to ask.
- **Nothing here has run on an Atlantis board.** Earlier forms of the
  firmware and of the
  test have run on another board, the stand-in, which has no mux, no
  rail to bring up and no card detect.
  [What has run where](#what-has-run-where) has the detail.

To only write an image to a card, see
[Writing an SD card](../README.md#writing-an-sd-card) in the README.

## The steps

Do the steps in this order on a board whose slot has never been tried.
Each step does more than the one before it. Work from this page: the
[bring-up notes](../boards/tenstorrent/atlantis_slt_mcu/doc/bringup.rst) point here. [Words used here](#words-used-here) explains the
words.

| Step | Command | What it does | Writes to the card |
| --- | --- | --- | --- |
| [Before you start](#before-you-start) | | Questions to ask, the BMC's console, and what you need | |
| [1](#step-1-power-the-slot-and-measure) | `scripts/bringup/test-sd.py -k --tty TTY BMC hold` | Powers the slot and turns the mux to the BMC for a minute, so that you can measure the board. Needs no card, and the BMC built as the board's `test` variant | no |
| [2](#step-2-check-that-a-card-answers) | `scripts/bringup/test-sd.py -k --tty TTY BMC probe` | Checks that a card answers: once in the first look, then three more times | no |
| [3](#step-3-run-the-validation) | `scripts/bringup/test-sd.py -k --tty TTY BMC` | The validation: about three minutes by its own estimate, in full on the `test` variant alone. It asks before it writes | **yes** |
| [4](#step-4-read-the-card-in-another-reader) | `sudo scripts/bringup/test-sd.py --check-card /dev/sdX` | With the card in a card reader on your computer: checks that the card holds the data that the BMC was sent | no |
| [5](#step-5-have-the-soc-read-a-card) | `scripts/sd-write.py --insecure BMC os.img`, then power the host on | Writes a real image. The SoC must then read it | **yes** |

In the commands on this page:

| You see | Put in its place |
| --- | --- |
| `BMC` | The address or the name of the board's BMC, for example `192.0.2.10` |
| `TTY` | The serial device of the BMC's console on your computer ([below](#the-bmcs-console-and-shell)) |
| `/dev/sdX` | The device of the card in your card reader ([step 4](#step-4-read-the-card-in-another-reader)) |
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
[board-test.md](board-test.md), has steps 2 and 3 as its group `sd`:
three checks, whose results it keeps in its status file with the rest
of the board's.

| Check of board-test.py | Of this page |
| --- | --- |
| `SD slot S2 card probed` | The probes of step 2. Its reading of DVDD_3V3 after them stays this page's |
| `SD slot S2 card detect, the card out and in` | The test `detect` of step 3 |
| `SD slot S2 card written and read back` | The tests `patterns` and `big` of step 3, with data that the BMC makes itself with `sd fill` where the tests send it: the card's last image names itself as `big`'s does, and step 4 reads it the same way |

They need the `test` variant, and the answers to the questions below
before the first of them. Step 1 with its readings, the test
`interlock`, and steps 4 and 5 are this page's alone; the card that the
last check leaves is the one that step 4 reads. The status file adds
up passes over several runs, where this page calls a board validated
when every test of step 3 passed in one run. Follow a check that fails
up with this page: [When a test fails](#when-a-test-fails).

## Before you start

### Questions to ask first

These need other people, so ask them a day ahead. This repository
does not say who can answer: they are questions for the people who
know the SoC and the board.

**1. May the SoC sit in reset with part of its power on, and for how
long?** Needed before step 1.

Slot S2, its mux and their pull-ups are powered from DVDD_3V3. That
rail is off while the host is off. So for every job the BMC walks the
first three steps of the host's power-on sequence, with the SoC held
in reset, and takes them back afterwards:

1. P5V;
2. VCORE_0V8;
3. the MPM54304, whose four outputs have one enable: DVDD_1V8,
   DVDD_3V3, AVDD_1V8 and AVDD_0V8.

Only DVDD_3V3 is needed for the slot. The DDR and PCIe rails stay off,
and the signals that tell the SoC that its power is good stay low.

The rails come up in the order that the SoC asks for. Nothing in this
repository says how long the SoC may stay in that state, or whether it
may at all.

| Job | How long those rails are up |
| --- | --- |
| A probe | About a second |
| A hold | A minute, or the seconds you ask for |
| A write | As long as the image takes to arrive and to be read back |
| A job whose card sends no data | About three minutes, until the BMC's SD controller gives up |
| A job that is stuck | Until the BMC is reset: [If a job is stuck](#if-a-job-is-stuck) |

A run of step 3 has about fifteen jobs. Its longest writes 64 MiB and
reads it back. On the stand-in that took 118 s. How long it takes on
an SLT is not known: that is the best figure there is.

What to do with the answer:

| The answer | Then |
| --- | --- |
| Yes | Go on |
| Yes, for a limited time | Step 1 holds the rails for as long as you ask: `hold` is a minute, and the `hold:300` of step 1 is five. Ask for fewer seconds than your limit. Step 2 holds them for about a second at a time. Do not go on to step 3 unless its longest job fits. In steps 2 and 3, a job that stalls holds them for about three minutes, and one that is stuck until the BMC is reset |
| The SoC needs all of its rails | A change to the firmware: the slot's `power-on-sequence` property in `boards/atlantis_slt_mcu.overlay` lists the rails that a job brings up. With every rail of the board's own `power-on-sequence` there, the SoC gets every rail and the three signals that say its power is good, still in reset. Build and flash again |
| No | Stop here. The BMC cannot reach the slot without those rails |

**2. May the signal pins of U20 be at 3.3 V while U20 has no supply?**
Needed before step 2.

U20, the mux, is a TS3A27518E. With the host off it has no supply. The
first probe or write that card detect lets through puts the MCU's
pull-ups on its six SD card pins, the clock included, whether a card
answers or not. They stay on from then until the BMC resets, also when
the slot's rail is down again. The pins then rest at 3.3 V on a mux
without supply.

Look in the datasheet for what the signal pins may be at when the part
has no supply. A hold does not put the pull-ups on, so step 1 can be
done before the answer. Step 2 cannot: if the answer is no, stop after
step 1.

**3. How does the SoC boot from the card?** Needed before step 5.

This repository does not say which setting of the boot-mode switches
on J42 boots from SD, nor which of the two slots the SoC boots from.
Step 5 also needs an image that the SoC can boot.

### The BMC's console and shell

The BMC has a serial console. The prompt on it, `uart:~$`, is the
BMC's shell: this page tells you to type commands such as `sd status`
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
card and a hold of the slot are commands of the BMC's shell,
`sd probe` and `sd hold`, and so is `sd abort`: the test types them
there, and sends only images over the network. It also reads the
console, and sees:

- what the BMC logs about the rails and the card, and it shows those
  lines under a failure;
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
| The right firmware on the BMC: the `atlantis_slt_mcu` image of this repository | Type `sd status` in the BMC's shell. Its first line is `S2: idle, host off` | Build and flash it: [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md). Or flash the artifact `wallabmc-firmware-atlantis_slt_mcu` of a GitHub Actions run: [Flashing the Atlantis SLT MCU](../boards/tenstorrent/atlantis_slt_mcu/support/README.md) |
| The first three steps of `power on` working | `scripts/bringup/board-test.py --only power` has been run on this board, and `power on` did not fail at `POWER_5V_EN`, `VCORE_0V8_EN` or `MPM54304_EN`. That check comes before the SD card ones | Run it first. A rail that does not come up there does not come up here |
| The network: a cable from J20 to a network that gives out addresses by DHCP and that your computer is on, and the BMC's address | The BMC's console prints the address when it gets one: `New lease`, then `Address: a.b.c.d` | If the console prints `No PHY found`, the BMC has no network at all: see the network item of the [bring-up notes](../boards/tenstorrent/atlantis_slt_mcu/doc/bringup.rst). If it prints neither, the console was opened after the BMC got its address, or the network gave it none: the BMC asks a DHCP server. With the host off, type `bmc reboot` in the shell: the BMC prints the lines again when it gets an address |
| The BMC's admin password | The run asks for it. To give it in a file, add `--password-file FILE` | A BMC that was never given a password has the default of the build that first ran on it, a random one unless that build was told another: `CONFIG_DEFAULT_ADMIN_PASSWORD` in the build's `.config`. Where nobody has that, as with the image of a GitHub Actions run, set a password: type `config bmc password NEW` in the BMC's shell, with at most 20 characters for `NEW` |
| The host off | Type `power state` in the BMC's shell. It answers `Host power state: off` | Type `power off` |
| A card of 64 MiB or more that may be overwritten, in slot S2 | Not in S1: the BMC cannot reach that slot. Step 1 needs no card | |
| A computer with Python 3.8 or later, pyserial, and a checkout of this repository | It must reach the BMC's web server: HTTPS on port 443 on the production build, plain HTTP on port 80 on the test build. Give the address with nothing in front of it: the test asks 443, then 80. Either way give `-k`: the production build's certificate is one it made itself, and the test build has none. With `ping` installed, one test also reports ping times. The commands on this page are for Linux | |
| A meter, and a way to find the MCU's pins of step 1 on the board | For step 1. The meter again at the end of step 2 | |
| A card reader on a computer where you can use `sudo` | For step 4 | |
| Somebody at the board | For step 3: one test asks for the card to be taken out and put back | |

## Step 1: power the slot and measure

The BMC powers the slot and turns the mux to itself for as long as
you ask. It leaves the card alone: this step needs no card and writes
nothing. The hold is a command of the board validation build,
`sd hold`, so for this step the BMC runs the board's `test` variant,
`atlantis_slt_mcu/stm32f746xx/test`
([board-test.md](board-test.md)). Step 3's `interlock` test is a hold
too, so that step passes in full on the test build alone: on the
production build the run skips it and ends as `INCOMPLETE`. The other
steps run on either build. The test build serves plain HTTP, so
the runs on it take `--insecure`.

Have the answer to question 1 first. Before you start the run, take
the readings of the column `Before and after` in the table below, and
close the terminal program: the run needs the port to itself. On a
first board, keep its logs:

```
$ scripts/bringup/test-sd.py -k --tty TTY --log-dir logs/BOARD BMC hold:300
```

`hold:300` holds the slot for five minutes, which is enough for the
measurements. If the answer to question 1 gave a shorter limit, put a
number of seconds under it in place of `300`. `hold` alone holds it
for a minute. The option `--log-dir` can be left out: the shortest
form of the command is `scripts/bringup/test-sd.py -k --tty TTY BMC hold`.
The run asks for the BMC's admin password.

While the slot is held, the run shows one line and draws it again as
the seconds pass. It has what the BMC reads on card detect, then
`measure now`, then how far the hold is:

```
RUN  hold            card detect says present: measure now: 12 of 300, 0:12
```

The run below is a hold of a minute on the simulated board of
[Try it without a board](#try-it-without-a-board), which is why the
address is `http://127.0.0.1:8480` and the console `/dev/pts/9`. You
do not type those for a board. That line is not in it: it is drawn
over when the hold ends.

```
$ scripts/bringup/test-sd.py --tty /dev/pts/9 --insecure http://127.0.0.1:8480 hold
=== 2026-12-04 18:09:18 test-sd http://127.0.0.1:8480, the SD card path of an Atlantis SLT board:
        hold
    Log: /tmp/test-sd-20261204-180918-ear_svzi/test-sd-results.log
Admin password of the BMC at 127.0.0.1:
First, a look that writes nothing:
  ok    127.0.0.1 answers on port 8480 and takes the password
  ok    the console on /dev/pts/9 is this BMC's
  ok    firmware sim, slot S2: idle, the host is off
  ok    no card is asked for: hold leaves it alone
To run: hold. About a minute, going by what a card on the stand-in took: no Atlantis board has been
        timed.
Each job brings up P5V, VCORE_0V8 and the MPM54304 with the SoC held in reset, and takes them down
        again: about 1 time in this run, for as long as the job lasts.
PASS hold               60.3 s  the slot was held for 60 s; card detect said present
=== PASS: 1 passed, in 1 min 1 s
    Nothing was written to the card.
    This was not the validation of the board: that is every test of
        `scripts/bringup/test-sd.py --tty /dev/pts/9 --insecure http://127.0.0.1:8480`, passed in one run.
    Log: /tmp/test-sd-20261204-180918-ear_svzi/test-sd-results.log
```

Measure again while the line says `measure now`, and a third time after
the result line. This repository names these points by the MCU's pins
only. It does not say where they are on the board.

| Where | Expect while the slot is held | Before and after |
| --- | --- | --- |
| The slot's supply, DVDD_3V3 | 3.3 V | 0 V |
| PE8 (SDIO_MUX_EN) | low | low. On a scope it is high for the moment in which PG3 and PG4 change |
| PG3 and PG4 (IN1 and IN2 of the mux) | high | low |
| PG5 (SYS_RSTN_3V3) | high. This holds the SoC in reset: its own reset pin, behind Q1, is low then | high |
| PA9 (SDIO1_DET, card detect) | low with a card in the slot, high without. The firmware assumes this level: nothing has confirmed it on a board | low, because its pull-up is on DVDD_3V3 |

If a reading is not as expected:

| What you see | What to do |
| --- | --- |
| The run fails with `slot power failed` | A rail did not come up. The BMC's console names it, and the run shows that line. The run says what to check |
| DVDD_3V3 is not at 3.3 V although the run goes on | Stop. The BMC read power good for the MPM54304, so look between that regulator and the slot |
| PG3 or PG4 is not high, or PE8 not low | The jumpers J79 and J56 strap IN1 and IN2, and the MCU's outputs must override them: look there first. Do not go on to step 2 |
| PG5 is not high | Press Ctrl-C to end the hold, which takes the rails down: the MCU is not holding the SoC in reset. Do not go on |
| Card detect reads the wrong way round: `absent` with a card in | `sdio1_det` in `boards/tenstorrent/common/atlantis_mcu.dtsi` needs `GPIO_ACTIVE_HIGH`. Change it, build and flash again |

Things to know:

- **Card detect, both ways.** The line shows what the BMC reads on card
  detect for as long as the slot is held, so you can watch it follow
  the card. Taking a card out while the slot is held, and pushing one
  in, is what a card slot is made for, but nothing has tried it on
  this board. To be careful, do the step twice instead: once with a
  card in the slot and once without. Put the card in, or take it out,
  between the two runs, while the slot has no power.
- **A single hold lasts ten minutes at most.** With a number above
  600, the test starts one hold after another, and the rails go down
  for a moment in between.
- **To end a hold early**, press Ctrl-C. The test then tells the BMC
  to stop the hold, and the rails go down.
- **Without the test**, `sd hold` in the BMC's shell does the same
  for a minute and `sd hold 300` for five, and `sd abort` ends it:
  they are what the test types. A production image has no `sd hold`:
  the run then says so, and which build to flash.

## Step 2: check that a card answers

Have the answer to question 2 first, and put a card in slot S2.

```
$ scripts/bringup/test-sd.py -k --tty TTY --log-dir logs/BOARD BMC probe
```

The run takes its first look and then probes the card three more
times. For each probe the BMC powers the slot, reads card detect,
turns the mux, initialises the card and reads its first sector. It
writes nothing, and it asks only for the password.

What you should see: a line that starts `PASS probe`, then `=== PASS`,
then a line that says `This was not the validation of the board`. That
last line is right: the validation is step 3. If a probe fails, the
run says what to check.

After the result line, measure DVDD_3V3 again. The host is still off,
so it must be at 0 V, as before this step. If it now shows a voltage,
the MCU's pull-ups feed the rail through U20. Stop. If the first look
said that auto power-on is enabled, turn it off as
[If a job is stuck](#if-a-job-is-stuck) says, because a reset then
powers the host on. Then reset the BMC with the button B3, which takes
the pull-ups off again. The second question of
[Questions to ask first](#questions-to-ask-first) is about this case.

## Step 3: run the validation

```
$ scripts/bringup/test-sd.py -k --tty TTY --log-dir logs/BOARD BMC
```

Without the log directory the command is
`scripts/bringup/test-sd.py -k --tty TTY BMC`.

The run has four parts.

**1. A first look that writes nothing.** The run prints it as `look`.
It checks that:

- the BMC answers and has the card writer;
- the console is this BMC's: the BMC logs a request that it turns
  down, and the look sends one that it turns down before anything is
  written;
- the host is off and the slot is free;
- a card answers, with one probe.

| The look finds | The run |
| --- | --- |
| The BMC does not answer, the console is not its console, the host is on, somebody else is using the slot, the BMC's boot flash writer has a job, or this firmware has no card-detect line, as on the stand-in | Stops as `NOT READY`. Put it right and run again |
| A rail does not come up, the slot is empty, or the card does not answer | Fails, and says what to check |

In both cases nothing has been written.

**2. A question.** The run says what it is about to overwrite and how
often it will switch the rails. Type `yes` to go on.

**3. The tests**, in this order: `probe`, `detect`, `patterns`,
`client`, `interlock`, `big`.
[What each test shows](#what-each-test-shows) describes them. `detect`
asks you to take the card out, and then to put it back: the slot has
no power while it asks. While a test runs, a line says what it is
doing and how far it is. Each test ends with a line that starts
`PASS`, `FAIL` or `SKIP`. `SKIP` means that the test could not run.

**4. The result.** One line, then what the card holds now and where
the log is.

| The result line starts with | Meaning | Exit status |
| --- | --- | --- |
| `=== PASS` | The first look and every test that ran passed | 0 |
| `=== FAIL` | The first look or a test failed | 1 |
| `=== INCOMPLETE` | Nothing failed, but a test was skipped (`SKIP`) or the run stopped before it (`NOT RUN`) | 3 |
| `=== NOT READY` | The run could not start, and it says why. This is not a fault of the SD card path | 3 |
| `=== INTERRUPTED` | You pressed Ctrl-C. The line says where. If a test was running, a line that starts `STOP` names it | 130 |

A command line that makes no sense ends with exit status 2.

**The board is validated** when all six tests passed in one run. The
run then prints `That is the BMC's side of the SD card path`. A pass
of only some tests prints `This was not the validation of the board`
instead. Steps 4 and 5 still have to be done after a validation that
passed: [What a pass does not show](#what-a-pass-does-not-show).

Things to know:

- **The time.** The run estimates about three minutes for itself and
  prints the estimate before it asks. The estimate comes from what the
  tests took on the stand-in, with the form of the writer before this
  one. A run there took 2 min 3 s with `detect`
  skipped. No Atlantis board has been timed.
- **What is overwritten.** The tests write the first 64 MiB of the
  card. Treat everything on it as lost.
- **One test asks for a real power on.** `interlock` expects the BMC
  to refuse it. The host stays off unless that refusal fails: the run
  then says `THE HOST IS ON` and powers the host off again.
- **`--yes`** answers the question for you. `detect` is then skipped,
  so the run ends as `INCOMPLETE`. It is for scripts. The password is
  still asked for unless `--password-file` gives it. A run whose input
  is not a keyboard, as when a script starts it, cannot ask: without
  `--yes` it writes nothing and ends as `NOT READY`.
- **Where the output goes to a file or a pipe**, the line that says how
  far a test is comes every 30 s.
- **Ctrl-C stops the test, but not always the BMC.** The test stops a
  hold of its own. If it was sending an image, the BMC ends that write
  at once. But if the BMC was already reading the card back, it
  finishes that, with the rails up until then. `sd abort` in the BMC's
  shell stops it.

This is a run that passes, again on the simulated board. Its times
and rates mean nothing.

```
$ scripts/bringup/test-sd.py --tty /dev/pts/9 --insecure http://127.0.0.1:8480
=== 2026-12-04 18:10:19 test-sd http://127.0.0.1:8480, the SD card path of an Atlantis SLT board:
        probe detect patterns client interlock big
    Log: /tmp/test-sd-20261204-181019-1e6xe_x9/test-sd-results.log
Admin password of the BMC at 127.0.0.1:
First, a look that writes nothing:
  ok    127.0.0.1 answers on port 8480 and takes the password
  ok    the console on /dev/pts/9 is this BMC's
  ok    firmware sim, slot S2: idle, the host is off
  ok    a card answers: 15634268160 bytes (14.6 GiB); card detect says present
To run: probe detect patterns client interlock big. About 3 minutes, going by what a card on the
        stand-in took: no Atlantis board has been timed.
Each job brings up P5V, VCORE_0V8 and the MPM54304 with the SoC held in reset, and takes them down
        again: about 15 times in this run, for as long as the job lasts.
EVERYTHING ON THE CARD IN SLOT S2 WILL BE OVERWRITTEN with test data. Nothing puts back what it
        held.
Host power on is refused while a job runs.
Overwrite the card in slot S2 of the board at 127.0.0.1? Type yes to go on: yes
PASS probe               0.6 s  3 probes, 0.2 s each: a card of 15634268160 bytes (14.6 GiB), card
                                detect says present each time
Take the card out of slot S2. Then press Enter:
Put the card back into slot S2. Then press Enter:
PASS detect              1.1 s  card out: card detect says absent and the job stops there; card back
                                in: present, and the card initialises twice
PASS patterns            3.6 s  6 patterns of 1 MiB written and read back: zeros, ones, 0f, 5a,
                                walking, random
PASS client              1.4 s  ok, crc32 d4e1231b
PASS interlock           0.4 s  the slot held: Redfish On answered 503, logged, the host stayed off;
                                ForceOff answered 503, refused: the BMC holds the slot's rail
PASS big                20.0 s  64 MiB, written at 7181 KiB/s (9.1 s), read back at 7222 KiB/s (10.0
                                s), 19.1 s in all, 0 RX buffer errors on the console, 0 of 93 pings
                                lost (avg 0.057 max 0.273 ms), GET /sd avg 1 max 1 ms over 22
=== PASS: 6 passed, in 28 s
    The card holds the test image of big: 64 MiB that name themselves.
        `scripts/bringup/test-sd.py --check-card DEV`, on a computer with a card reader, compares
        the card with it.
    That is the BMC's side of the SD card path. Four things this run cannot see, and docs/sd-slt.md,
        "What a pass does not show", says how to check each: that another reader finds on the card
        what the BMC wrote, the levels at the mux and the slot while the BMC has it, what the MCU's
        pins do to a mux without supply, and that the SoC reads the card.
    The card is to be written again before the SoC boots from it: scripts/sd-write.py.
    Log: /tmp/test-sd-20261204-181019-1e6xe_x9/test-sd-results.log
```

## Step 4: read the card in another reader

The BMC reads the card back through the same signals that it wrote
through. So if two of the data lines D1 to D3 are swapped between the
BMC and the slot, the BMC does not see it: each line carries its own
checksum. Any other reader then finds other data on the card than the
BMC was sent. This step finds that.

Do it after a run of step 3 that ended with `big`. The image that
`big` writes carries its own size and a number to rebuild it from in
its first sector, so the check needs nothing but the card.

1. Type `lsblk` on your computer: it lists the disks. Then take the
   card out of slot S2 and put it into a card reader on that computer.
2. Find the card's device. Type `lsblk` again: the card is the disk
   that is new in the list, for example `sdb`, which is `/dev/sdb`. Take
   the whole card, not a partition of it. A wrong device is another
   disk of your computer. This step only reads, so that does no harm,
   but the result then says nothing about the card.
3. Run the check. A card is read as root, which is why the line has
   `sudo`:

   ```
   $ sudo scripts/bringup/test-sd.py --check-card /dev/sdX
   ```

A card that holds the data that the BMC was sent gives:

```
$ sudo scripts/bringup/test-sd.py --check-card /dev/sdX
PASS card  /dev/sdX holds an image of 67108864 bytes (64 MiB), seed 64, as the BMC was sent it:
           what the BMC wrote reads the same in this reader
```

Where the bits are on the card in another order, the check fails and
says which line of the BMC reaches which line of the card. Where the
lines are swapped decides what the SoC sees:

| The lines are swapped between | The SoC |
| --- | --- |
| The MCU and U20 | Also reads other data than the BMC was sent |
| U20 and the slot | Reads what the BMC wrote, and misreads a card that was written anywhere else |

The check ends with exit status 0 where the card holds the image, 1
where it does not, and 2 where the device or the file cannot be opened.

To check a copy of the card in place of the card:

```
$ sudo dd if=/dev/sdX of=card.img bs=1M count=64
$ scripts/bringup/test-sd.py --check-card card.img
```

## Step 5: have the SoC read a card

After step 3 the card holds test data. This step needs the answers to
question 3 of [Questions to ask first](#questions-to-ask-first).

1. Put the card back into slot S2.
2. Write the image that the SoC is to boot:

   ```
   $ scripts/sd-write.py --insecure --password-file pw.txt BMC os.img
   ```

   `pw.txt` is a file whose one line is the BMC's admin password:
   without that option the tool asks for it. `os.img` is the image.
   `--insecure` is needed, as `-k` is for the test, because a new BMC
   has a certificate that it made itself. The last line that the tool prints is `ok, crc32` and a
   number. The image takes the same path to the card as the test's
   data, and the BMC reads the card back and compares.
   [Writing an SD card](../README.md#writing-an-sd-card) in the README
   says more.
3. Set the boot-mode switches on J42 for a boot from SD.
4. Type `power on` in the BMC's shell, and watch the host's console.
   The BMC's web interface shows it: open `https://BMC` in a browser
   and log in with the admin password. A USB cable on J71 does not
   show it while the BMC runs, and can hold the SoC in reset.
5. Type `power off` when you are done.

A boot from the card in S2, or a running system that reads it, is the
only proof of two things: that the mux gives the slot back to the SoC,
and that the SoC reads what the BMC writes.

A boot that fails proves nothing about the mux by itself. The hardware
reference says what else keeps the SoC in reset, under "SoC reset".

## When a test fails

Under a `FAIL` the run prints what it knows. This is a board whose
first rail does not report power good. It is the simulated board
again.

```
$ scripts/bringup/test-sd.py --tty /dev/pts/9 --insecure http://127.0.0.1:8480
=== 2026-12-04 18:11:15 test-sd http://127.0.0.1:8480, the SD card path of an Atlantis SLT board:
        probe detect patterns client interlock big
    Log: /tmp/test-sd-20261204-181115-tz9uzvbl/test-sd-results.log
Admin password of the BMC at 127.0.0.1:
First, a look that writes nothing:
  ok    127.0.0.1 answers on port 8480 and takes the password
  ok    the console on /dev/pts/9 is this BMC's
  ok    firmware sim, slot S2: idle, the host is off
FAIL look                1.5 s  the BMC says: slot power failed
     Its console: <err> wallabmc_power: POWER_5V_EN: PWR_GOOD_5V not good after 1000 ms
     Its console: <err> wallabmc_power: Power on failed at POWER_5V_EN, powering off
     Its console: <err> wallabmc_sd: S2: slot power failed
     What it means (rails): The BMC could not bring up the supply of the slot. Slot S2, its mux U20
         and their pull-ups are on DVDD_3V3, an output of the MPM54304 (U53), which is off while the
         host is off. For a job the BMC walks the host's power-on sequence as far as that regulator
         with the SoC held in reset: P5V, VCORE_0V8, then the MPM54304. One of the three steps
         failed, and the BMC took them all down again.
     What to check:
       - The BMC's console (channel C of the USB bridge behind the USB-C port J39, 115200 8N1) names
         the step: `<ENABLE>: <PG> not good after 1000 ms` where the rail did not come up or its
         power-good input does not read high, `<ENABLE>: <PG> still good after 1000 ms` where power
         good was high before the enable, then `Power on failed at <ENABLE>, powering off`. The
         lines are in test-sd-console.log.
       - They are the first three steps of `power on`, which fails at the same one. The hardware
         reference has the power-good input of each in its table of rails: PWR_GOOD_5V (PG6) for
         POWER_5V_EN, PG_PH1 (PC7) for VCORE_0V8_EN, MPM54304_GPIO (PF10) for MPM54304_EN. The
         bring-up notes, bringup.rst beside it, say what to measure for the last two, where the LED DS2 can hold PG_PH1
         too low for the MCU to read, and that the jumper J17 must give the VCORE enable to the MCU.
       - `scripts/bringup/test-sd.py --tty /dev/pts/9 --insecure http://127.0.0.1:8480 probe` tries again:
         each try holds the rails that do come up for up to a second, long enough to measure.
     See: boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst, "SoC rails controlled by the MCU"
NOT RUN: probe detect patterns client interlock big (the first look failed)
=== FAIL: look failed; 0 passed, 6 not run, in 3 s
    Explained above: rails (under look). `scripts/bringup/test-sd.py --explain` with such a name
        prints it again. What to check comes from the documents, not from a board that failed: take
        it as a start.
    Nothing was written to the card.
    Log: /tmp/test-sd-20261204-181115-tz9uzvbl/test-sd-results.log
```

How to read it:

| Part | What it is |
| --- | --- |
| The `FAIL` line | What went wrong, in the BMC's words |
| `Its console` | What the BMC logged |
| `What it means` | What the failure says about the board. The name in brackets, here `rails`, is the name of this explanation |
| `What to check` | What to measure or look at next. Start here |
| `Now` | The state that the card and the BMC are left in. Not every explanation has one, and a first look that fails has none: nothing was written |
| `See` | The place in this repository that the explanation was written from |

`scripts/bringup/test-sd.py --explain` prints all the explanations,
and `--explain rails` prints one. This page does not repeat them.

### From what the BMC says to the explanation

| The BMC says | Explanation |
| --- | --- |
| `slot power failed` | `rails` |
| `slot power not released` | `release` |
| `no card` | `no-card` |
| `card init failed` | `no-answer`. If the job had stood still for minutes first, `no-data`: the `FAIL` line then ends in `after the job had stood still for about` and the seconds |
| `unsupported sector size` | `card` |
| `read failed` | `read` |
| `write failed` | `write` |
| `verify mismatch` | `verify` |
| `image larger than card` | `card-small` |
| `upload stalled`, `upload ended early` | `upload`. After an HTTP 500: `slow` |
| `aborted` | `aborted` |
| `slot mux held`, `slot mux not routed` | `mux` |

The explanations fall into groups:

| Explanations | What they are about |
| --- | --- |
| `name`, `unreachable`, `refused`, `redirect`, `certificate`, `login`, `no-service`, `stranger`, `host-on`, `power-busy`, `busy`, `testbuild`, `tty`, `standin`, `card-small` | The run could not start, or could not go on. Something to put right. They say nothing about the SD card path |
| `rails`, `no-card`, `no-answer`, `no-data`, `card`, `read`, `write`, `verify`, `pattern`, `detect`, `stalled`, `slow` | The slot and the path to it on this board, or the card |
| `release` | A rail of the host that the BMC could not take down at the end of a job. The BMC reports it in place of the job's own result |
| `interlock`, `handshake`, `mux`, `client`, `firmware`, `upload`, `aborted` | The BMC's firmware, its network, or another client |
| `reset`, `gone` | A BMC that stopped answering: its supply, its network or the firmware |
| `no-image`, `swapped`, `card-differs` | What `--check-card` finds on a card ([step 4](#step-4-read-the-card-in-another-reader)) |
| `log` | No explanation fits. The log has what happened |

Things to know:

- **A failure does not stop the run.** The tests that follow say more
  about the same board. An explanation that was printed once is only
  named the next time.
- **The run stops early in four cases.** The first look fails. The
  BMC no longer answers. A job is stuck in the BMC. Or the console is
  lost. A line that starts `NOT RUN` then names the tests that were
  left.
- **A `FAIL` with no explanation under it is not about the board.**
  The `FAIL` line itself says which of these it was: the test itself
  broke; a file on this computer could not be used; the console was
  lost; or, in `detect`, a card answered although it was to be out of
  the slot.
- **How far to trust the explanations.** They were written from the
  hardware reference, [sd-nucleo.md](sd-nucleo.md) and this page. The
  console lines that they quote are the firmware's own, from
  `src/sd.c`, `src/power.c`, `src/main.c` and `src/dhcp.c`, and those
  of Zephyr's STM32 SD and Ethernet drivers. Where those do not state
  that a failure has a meaning or leads to a check, the explanation
  says `(inferred)`. No board had failed when they were written. The
  first failure of a real board may be one that they do not foresee,
  or it may fit another explanation than its true cause.

### A job that stands still

The BMC reports a job that has not moved for 15 s as stalled, which
`sd status` in its shell shows. The test then waits for it, up to
400 s (`--stall-wait`), and the line that says what it is doing says
that the job does not move. Do nothing meanwhile, because most such
jobs end by themselves:

- The BMC's SD controller gives up on data that does not come, after
  about three minutes at 24 MHz. The job then fails as a card init, a
  read or a write. A card that answers commands and sends nothing on
  D0 is expected to look like this: a probe that stands still for
  three minutes, then `card init failed`. That is how the driver's
  source reads. No board has shown it.
- If the card takes no data during an upload, the BMC gives the upload
  up after 5 s and answers HTTP 500. The test waits for the job in the
  same way.

A job that is still there after that wait is stuck: the BMC waits for
the card after a transfer, and the driver has no time limit there.
Until the BMC is reset, it refuses to power the host on and keeps the
slot's rail up.

### If a job is stuck

Only a reset of the BMC ends a stuck job. Do this, in this order:

1. Find out whether auto power-on is enabled. Type `config show` in
   the BMC's shell: `Host auto poweron: 1` means that it is. The first
   look also says so, in a line that says `auto power-on is enabled`.
   If it is enabled, type `config host auto_poweron disable` in the
   BMC's shell. If you leave it enabled, the BMC powers the host on
   after the reset, with a card that holds test data.
2. Reset the BMC: type `bmc reboot` in its shell, send the Redfish
   action `Manager.Reset`, or press the button B3. The reset takes the
   rails down and powers the host off.
3. Probe the card again, as in
   [step 2](#step-2-check-that-a-card-answers), to see whether the
   card answers.

**Do not use the button B2 for this.** Held for ten seconds, it clears
the BMC's settings, the admin password among them, and then reboots
the BMC.

**If the BMC answers nothing at all**, neither on the network nor on
its console, press the button B3.

A BMC that stops on a fatal error prints `Halting system!` on its
console. Before it stops, it takes down the rails that a job held up.
It then stays stopped until B3 is pressed. The mux lines stay as the
job had them.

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
| card writer | The part of the BMC's firmware that does the jobs with the slot. Not a device: [sd-card.md](sd-card.md) |
| host, SoC | The processor that the board is built around. The BMC powers it on and off |
| slot S2 | The SD card slot that this page is about. Slot S1 is wired straight to the SoC, and the BMC cannot reach it |
| mux | U20, the switch that connects slot S2 either to the SoC or to the BMC |
| card detect | The signal that says whether a card is in the slot |
| rail, power good | A power supply of the board, and the signal that says the supply is up |
| job | One piece of work that the BMC does with the slot: a probe, a hold or a write |
| probe | A job that initialises the card and reads its first sector. It writes nothing |
| hold | A job that powers the slot, turns the mux to the BMC and leaves the card alone |
| first look | What every run does first: it checks the BMC and, unless the run is only a `hold`, probes the card once. The run prints it as `look` |
| the validation | The six tests of step 3, all passed in one run |
| stalled, stuck | A job that has not moved for 15 s is stalled. Most end by themselves. One that does not is stuck |
| the stand-in | A NUCLEO-F756ZG development board with an SD card breakout, which ran the firmware while there was no SLT: [sd-nucleo.md](sd-nucleo.md) |

## What each test shows

| Test | What it shows about the board | What it writes |
| --- | --- | --- |
| the first look | The BMC is reachable and has the card writer, and the host is off. The three steps of the power-on sequence come up with the SoC in reset and report power good. Card detect says that a card is there. The mux gives the slot to the BMC. The card answers on its command line, CMD, at 400 kHz. At 24 MHz it then gives its configuration over D0 alone and switches to four data lines, and one sector is read over D0 to D3 | nothing |
| `probe` | The same, three more times. The rails come up again after they were taken down, and the card initialises again each time with the same size | nothing |
| `detect` | With the card taken out, card detect says so and the BMC stops there. With the card put back, the BMC goes on and the card initialises, twice. This is the only test of card detect with the slot empty | nothing |
| `patterns` | Six megabytes are written and read back, each with a different pattern on the data lines. If only some patterns fail, the ones that fail show what the lines cannot carry | the first megabyte |
| `client` | `scripts/sd-write.py`, the tool that images are written with, writes a megabyte: the tool works with this board | the first megabyte |
| `interlock` | While a job has the slot, the BMC refuses to power the host on. It also refuses a power off, which would take the slot's rail away. The job here only holds the slot | nothing |
| `big` | 64 MiB are written and read back. The run reports the rate of each phase, the pings to the BMC meanwhile and the Ethernet driver's errors. A slow rate is not a failure: these will be the first rates for an Atlantis board | the first 64 MiB |

More on two of them:

- **`patterns`** writes these six: all four data lines held low; all
  four held high; all four switching together at every clock; every
  line switching at every clock, with neighbours against each other;
  one line high at a time; random data.
- **`big`**: on the stand-in, whose card clock is 12 MHz, 64 MiB took
  118 s: written at 660 to 663 KiB/s and read back at 3560 to
  3573 KiB/s. With the card at the SLT's 24 MHz, an earlier form of
  the writer read back at 7724 KiB/s.
  [sd-nucleo.md](sd-nucleo.md#6-what-it-measured) has more.

Every write is checked in three ways:

1. Over HTTPS, TLS protects the image on its way to the BMC.
2. The BMC reads the card back. It compares the CRC-32 of what it read
   with the CRC-32 of what it received.
3. The test compares the BMC's CRC-32 with its own.

Every block on the SD bus also has a checksum for each data line. The
card checks it on a write, and the BMC's SD controller checks it on a
read.

## What a pass does not show

The BMC reads the card back through the same six signals that it wrote
through, and it does not read the mux lines back. So a validation that
passes has shown the BMC's side only. Four things are left:

| Not shown by a pass | How to check it |
| --- | --- |
| Another reader finds on the card what the BMC wrote | [Step 4](#step-4-read-the-card-in-another-reader) |
| The levels at the mux and the slot while the BMC has the slot | [Step 1](#step-1-power-the-slot-and-measure) |
| What the MCU's pins do to a mux that has no supply | Question 2 of [Questions to ask first](#questions-to-ask-first), and the measurement at the end of [step 2](#step-2-check-that-a-card-answers) |
| The SoC reads the card | [Step 5](#step-5-have-the-soc-read-a-card) |

No test here checks these:

- A card pulled out in the middle of a write. It is expected to end as
  a failed write, or as a job that stands still.
- A card pushed into the slot while the slot is powered.
- An image above 4 GiB.
- Card detect of slot S1 (PA8). The firmware does not read it.

## Other ways to run the test

```
$ scripts/bringup/test-sd.py --list
$ scripts/bringup/test-sd.py -k --tty TTY BMC patterns big:1024
$ scripts/bringup/test-sd.py -k --tty TTY --yes --password-file pw.txt --log-dir logs/BOARD BMC
$ scripts/bringup/test-sd.py -k --tty TTY BMC firmware
$ scripts/bringup/test-sd.py -k --tty TTY BMC all
```

- **Tests by name.** Tests that are written after the address run in
  place of the validation, in the order given. Every run that writes
  asks first. `--list` names the tests.
- **`big:N`** writes N MiB in place of 64, and `patterns:N` writes
  N MiB of each pattern. After the name of a set, such an argument is
  for the set's own run of that test: `board big:16` is the validation
  with a `big` of 16 MiB. The test keeps the whole image in memory,
  and needs three times its size while it makes it.
- **Sets.** A set is a group of tests with a name. Give the name of a
  set in place of a test name.

| Set | What it is | When to use it |
| --- | --- | --- |
| `board` | The validation. It is what runs when no test is named | Bring-up of a board |
| `firmware` | What the card writer does with requests, which is the same on every board | After a change to `src/sd.c`: [Testing the card writer](sd-card.md#testing-the-card-writer) |
| `all` | Every test except `hold` | A full regression |

**`all` does more than write the card.** Its test `hoston` powers the
host on, to see that a write is refused meanwhile. Its test `reboot`
resets the BMC in the middle of a write, and is skipped where auto
power-on is enabled. The run names both before it asks.

`stacks`, which is in `all`, is skipped on the image that this
repository builds, and a run with a skipped test ends as `INCOMPLETE`:
it needs an image with the thread analyzer, and
[sd-nucleo.md](sd-nucleo.md#5-the-hardware-test) has its options.

If a test of `firmware` fails and the run names the explanation
`firmware`, the firmware and the test disagree. Any other explanation
means what it says: the groups in
[When a test fails](#when-a-test-fails) show which are about the
board.

`--nucleo` is for the stand-in of [sd-nucleo.md](sd-nucleo.md). The
run then expects no card detect and no rail, and its explanations name
that bench's wiring.

## Try it without a board

[scripts/bringup/sd_sim.py](../scripts/bringup/sd_sim.py) is a
simulated board. Use it to see a run, and a failure, before a board is
on the bench. It listens on this computer only, and its password is
`sim`. Start it in one terminal. Its first line names its console:

```
$ scripts/bringup/sd_sim.py
console /dev/pts/9
SD card writer on http://127.0.0.1:8480, password sim
```

and run the test in another, with that console:

```
$ scripts/bringup/test-sd.py --tty /dev/pts/9 --insecure http://127.0.0.1:8480
```

When `detect` asks you to take the card out, take the simulated card
out from a third terminal with the first of these lines, and then
press Enter. Put it back with the second when the test asks:

```
$ curl -d '{"present": false}' http://127.0.0.1:8480/sim/card
$ curl -d '{"present": true}' http://127.0.0.1:8480/sim/card
```

Give the simulated board a fault to see what a failure looks like:

| Command | The simulated board |
| --- | --- |
| `scripts/bringup/sd_sim.py rails` | The slot's rail does not come up |
| `scripts/bringup/sd_sim.py no-card` | The slot is empty |
| `scripts/bringup/sd_sim.py read` | A card whose data lines do not work |
| `scripts/bringup/sd_sim.py pattern` | One data pattern fails |
| `scripts/bringup/sd_sim.py stall=300000` | The card stops answering in the middle of a write |

`scripts/bringup/sd_sim.py --help` names the other faults. Two of
its options:

- `--nucleo` makes it the stand-in.
- `--card FILE` keeps the card in a file, which the test overwrites
  as it does a card: name a new file. The test reads that file with
  `scripts/bringup/test-sd.py --check-card FILE`. With the fault
  `lines=0213` this shows what swapped data lines look like.

The simulated board does not run the firmware.
[Testing the card writer](sd-card.md#testing-the-card-writer) says how
the firmware is tested, and how the test itself is checked against the
simulated board.

## What has run where

| What | Where it has run |
| --- | --- |
| The card writer and the test as they were when the writer drove its mux lines itself, with a real card and over HTTPS: the validation, the set `firmware`, `hold`, and every test of the set `all` except `detect`, `hoston` and `stacks`. The 64 MiB of `big` took 118 s | The stand-in, on 2026-12-10, on its image as it was before the boot flash writer was in the Atlantis SLT image, and again on 2026-12-11 with both writers in the image, when `hoston` and `stacks` ran as well: [sd-nucleo.md](sd-nucleo.md#6-what-it-measured) |
| An earlier form of the card writer, with a real card and over HTTPS, an image in one request and in records of 4 KiB, and the test in a form that started a probe and a hold with HTTP requests: every test of the set `all` except `detect`, and `hold`. The 64 MiB of `big` took 100 to 104 s | The stand-in, on 2026-12-02 and 2026-12-04: [sd-nucleo.md](sd-nucleo.md#6-what-it-measured) |
| The card writer and the test in the form before this one, with a real card and over HTTPS: an image in one request and in pieces, in records of 3 KiB, with the probe, the hold and the abort typed on the console. In that form the BMC answered an upload when the card had the image, with the status of the slot. The validation, every test of that form's set `all` except `detect`, and `hold`. The 64 MiB of `big` took 104 to 105 s | The stand-in, on 2026-12-08: [sd-nucleo.md](sd-nucleo.md#6-what-it-measured) |
| An earlier form of the card writer, which took the image on a TCP port: the card at 24 MHz, and an image of 1 GiB | The stand-in, on 2026-11-30 |
| The test as it is now, with a probe, a hold and an abort typed on the console: the first look, the question, every test except `stacks` and `handshakes`, `--check-card`, and the explanations that the simulated faults lead to | The simulated board |
| The firmware as it is now: the HTTP endpoints over plain HTTP, an image in one request and in pieces, and the shell's `sd` commands | The firmware on QEMU, over a RAM disk of four sectors that has no card detect |
| The upload as it is now, over HTTPS: 1, 16 and 64 MiB with `sd-write.py` in one request, in records of 3 KiB, and images in pieces | The firmware built as a Linux program (Zephyr's `native_sim`). It used the computer's sockets in place of Zephyr's TCP and a RAM disk as the card, on a bed that is not in this repository |
| 16 tests of `test-sd.py` as it is now, `hoston` among them, with the program's own console | The firmware as it is now, built as a Linux program in the same way |
| The slot's rails held up for a job, and a power off refused meanwhile | The firmware on QEMU, on a rail whose enable drives nothing. And the stand-in on 2026-12-08, on a build with the SLT's three rails left on the slot: their enables, which drive nothing there, were read through the shell, and no power-good is read |
| The rails taken down on a fatal error | The firmware on QEMU, by hand, in an image that is not in this repository |
| `detect`, and `--check-card` on a card that a board wrote | No board, only the simulated one. `detect` needs a hand on the card, and the runs on the stand-in had `--yes` |
| Card detect read under power, the mux, the SLT's own traces to the card at 24 MHz | No hardware |
| The group `sd` of `board-test.py` as it is now: its three checks with a scripted operator that answers, takes the card out and puts it back, and the probe and the write with nobody at the bench | The simulated board. On 2026-12-30 the firmware built as a Linux program with an emulated Atlantis SLT around it and a RAM disk as the card ran the group's earlier form, which sent its images to the BMC's address, over the program's console and over the shell's websocket, on a bed that is not in this repository: `sd fill` has not run on firmware yet |
| Anything at all | No Atlantis board |

An SLT has things that the stand-in does not have, and its first run
will meet them: the rails, the mux, card detect, the board's own
traces at 24 MHz and another Ethernet PHY.
