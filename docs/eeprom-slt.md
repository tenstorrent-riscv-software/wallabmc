# Checking the identity EEPROM of an Atlantis SLT board

This is the bring-up procedure for the identity EEPROM of a new
Atlantis SLT board: U24, an M24M01 of 128 KiB on an I2C bus of the
BMC's MCU. On the SLT nothing but the BMC can reach it.
[scripts/bringup/test-eeprom.py](../scripts/bringup/test-eeprom.py)
runs on a computer that has the BMC's serial console and types
commands in the BMC's shell there. It needs no network and no
password, and the board's SoC can be powered or not. It checks that
the EEPROM answers at both of its addresses and returns the same data
twice, and with `--write` that it takes a write. Under a failure it
says what to check next.

- **A run writes nothing unless it is given `--write`.** Then it writes
  the last 4 bytes of the EEPROM, `0x1fffc` to `0x1ffff`, and only
  where they are blank or hold this test's marker or a part of it: the
  marker, and then `ff` again. Those 4 bytes are this test's: nothing
  else should be kept there.
- **The BMC needs an image with the `eeprom` and `i2c` commands**:
  [What you need](#what-you-need).
- **No Atlantis board has run any of this.** Every expectation here
  comes from reading: [What has run where](#what-has-run-where).

## The steps

| Step | Command | Writes to the EEPROM |
| --- | --- | --- |
| [1: read](#step-1-read) | `scripts/bringup/test-eeprom.py --tty TTY` | no |
| [2: write and put back](#step-2-write-and-put-back) | the same with `--write` | 4 bytes at its end, left blank |

The board's EEPROM path is checked when step 2 has passed. The
commands run from the top of a checkout of this repository. `TTY` is
the serial device of the BMC's console on your computer:
[What you need](#what-you-need). With `--log-dir DIR` the logs go to a
directory of your choice, such as `logs/slt-1`.

Every run that starts prints one of these lines near its end, and has
its exit status. A command line that makes no sense ends with exit
status 2.

| The line starts | Meaning | Exit status |
| --- | --- | --- |
| `=== PASS` | The look at the start and every check passed | 0 |
| `=== FAIL` | A check failed: [When the test fails](#when-the-test-fails). Or the test itself fell over, which the line above it says | 1 |
| `=== INCOMPLETE` | Nothing failed, and `--write` wrote nothing: the last 4 bytes hold something that the test does not know | 3 |
| `=== NOT READY` | The run could not start, and says why. That is no fault of the EEPROM path | 3 |
| `=== INTERRUPTED` | You pressed Ctrl-C | 130 |

## What you need

| You need | How to check | If not |
| --- | --- | --- |
| The board on its 12 V supply | The LED DS3 (12V Ready) is lit | The console's USB chip has its power from the cable: without 12 V the port is there and shows nothing |
| An image on the BMC that has the `eeprom` and `i2c` commands | Every run says so at its start: `ok    the image has the eeprom command` | The `test` variant of the `atlantis_slt_mcu` image has them: the build of [Board validation](board-test.md). The image itself does not: the line below builds it with them. Flash either as [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md) says |
| The BMC's console | The USB-C port J39 gives the computer four serial ports, and the console is the third, at 115200 baud, 8N1. `ls -l /dev/serial/by-path/` lists them under Linux: it is the entry ending in `:1.2-port0` that appears when J39 is plugged in | The names under `/dev/serial/by-id/` do not tell two boards apart: a USB chip of this kind without a serial number has the same four on every board, and so has the SoC's on the other USB-C port, J71. Leave J71 unplugged if you can: whoever opens or closes its first port moves the SoC's reset line |
| The port to itself | Close your terminal program before a run | Two readers of one port each get part of what the BMC prints. A port that cannot be opened ends the run `NOT READY` |
| Python 3.8 or later and pyserial | `pip install pyserial`, or the package `python3-serial` | Without pyserial the run ends `NOT READY` |
| A terminal program, for the lines of this page that are typed by hand | `picocom -b 115200 TTY`, for example | |
| A meter, and a scope if a check fails | [The circuit](#the-circuit) names the points | |

An image that has the commands, from any tree of this firmware:

```
$ west build -p --sysbuild -b atlantis_slt_mcu -- \
      -DCONFIG_EEPROM=y -DCONFIG_EEPROM_SHELL=y \
      -DCONFIG_EEPROM_SHELL_BUFFER_SIZE=16 -DCONFIG_I2C_SHELL=y
```

The button B3 resets the BMC. Not B2: held for ten seconds it clears
the BMC's settings. Do not reset the BMC while a run reads or writes:
a part that was being read can hold the bus's data line low
afterwards, until the board's power is taken away.

## Step 1: read

```
$ scripts/bringup/test-eeprom.py --tty TTY
```

The run starts with a look that writes nothing. It waits until the
console is quiet and types Ctrl-U and Ctrl-L, which run no line in a
shell: it presses Enter only behind a line that the shell shows as it
was typed. It prints the firmware's version, and that the image has
the command and the device, which says nothing about the part yet.

Then `read` reads the first 256 bytes of the EEPROM and its last 256,
twice each. The first are at the bus address 0x56 and the last at 0x57.

| What you see | What it means, what to do |
| --- | --- |
| `PASS read`, with `offset 0 is blank (ff)` | Both addresses answer. A new part is all `ff`, so nothing shows yet that data comes back right: go on to step 2 |
| `PASS read`, with `begins with a TlvInfo header` or `holds other data` | Both addresses answer and return the same bytes twice. The EEPROM has been programmed, and the test does not judge what it holds. Go on to step 2 as well: it writes the last 4 bytes only |
| A line that starts `note`, about the last 4 bytes | They hold the marker of a run with `--write` that was cut off, which step 2 removes, or something else, which step 2 will not overwrite |
| `FAIL read` | The run says what that means and what to check: [When the test fails](#when-the-test-fails). With the explanation `console` nothing is said about the EEPROM: run again |

## Step 2: write and put back

```
$ scripts/bringup/test-eeprom.py --tty TTY --write
```

After `read` has passed, `write` writes the 4 bytes `57 42 4d 43` at
`0x1fffc`, reads them back, writes `ff` and reads that back. They are
the last bytes of the part, in the half that the layout proposed for
the EEPROM keeps in reserve. Where the part's kind is in doubt, read
the marking of U24 first: in a part of another kind that answers at
the same two addresses the 4 bytes can land elsewhere before the test
knows.

| What you see | What it means, what to do |
| --- | --- |
| `PASS write`, and `The last 4 bytes of the EEPROM read blank again` | The EEPROM takes data and gives it back: write control is not high, and the part's write cycle ends within the time that the firmware waits |
| `SKIP write`, and `=== INCOMPLETE` | The last 4 bytes hold something that is neither `ff` nor the marker. Nothing was written. See below |
| `FAIL write` | The run says what that means and what to check. Where a write was typed, the line that starts `Now:` says what the EEPROM holds or may hold, from a read; without that line nothing was written. After a lost console or a restart of the BMC, run again |

**If a run is cut off** between the two writes, by a console that is
lost, by the board's power, or by a test that is killed or whose
terminal is closed, the last 4 bytes keep the marker and nothing else
in the EEPROM is changed. The next run with `--write` removes it, from
any computer. Ctrl-C is held back until the bytes are blank again, and
behind a BMC that restarted the test removes the marker itself if the
console still answers. A test that is killed can also leave one of its
lines typed in the BMC's shell, and cannot say so: run the test again
before you type there, since its first keys drop the line, or make
Ctrl-C your first key.

**If the last 4 bytes hold something else**, such as what a write
leaves that lost its power in the middle, the test does not overwrite
them. This line in the BMC's shell makes them blank, and answers
`Verify OK`. Compare it with this page before you press Enter: it
writes wherever its offset says.

```
eeprom write eeprom@56 0x1fffc 0xff 0xff 0xff 0xff
```

## When the test fails

Under a `FAIL`, and under `NOT READY`, the run prints what the failure
means for the board, what to check, in that order, and after a write
that failed what the EEPROM holds now. This `FAIL` is from the
simulated board, [eeprom_sim.py](../scripts/bringup/eeprom_sim.py), on
2026-12-09, with the chip enable input E1 low:

```
FAIL read                2.6 s  an EEPROM answers at 0x54, not at 0x56: E1 (pin 2) reads low
     What it means (strap): An EEPROM answers, at another address than 0x56: one of its two chip
         enable inputs reads low, or both do. An input that is open reads low. The address is 0x50,
         plus 4 if E2 is high, plus 2 if E1 is high.
     What to check:
       - Pin 2 (E1) and pin 3 (E2) of the part: both must be at 3.3 V.
       - The pull-up of the pin that is not; a solder bridge to the pin beside it: 3 to 4 puts E2
         low, 1 to 2 puts E1 at half the supply.
     See: docs/eeprom-slt.md, "The circuit"
```

`scripts/bringup/test-eeprom.py --explain` prints every explanation:
this page does not repeat them. They were written before any board
had failed: a failure may fit none of them. They name pins of the
part, and [The circuit](#the-circuit) has what is on each pin of this
board. A check that fails ends the run: `write` does not run behind a
`read` that failed.

**The log.** Every run names a file `test-eeprom-results.log` that has
what it printed. `test-eeprom-console.log` beside it has every byte
that the BMC's console printed, each hexdump among them, and what the
test typed. They are in the directory of `--log-dir`, or in a new one
under the system's temporary directory.

## The circuit

U24 is an M24M01-R in an SO8 package, and its supply is P3V3, which
the board has whenever it has 12 V. With the board's power on and
nothing running, every pin has a level. With the power off, each
resistor can be measured at the part's own pins.

| Pin | Name | At rest | Through | Power off |
| --- | --- | --- | --- | --- |
| 1 | not used | 0 V | R449, 4.7K, to ground | 4.7K to pin 4 |
| 2 | E1, chip enable | 3.3 V | R444, 4.7K, to P3V3 | 4.7K to pin 8 |
| 3 | E2, chip enable | 3.3 V | R445, 4.7K, to P3V3 | 4.7K to pin 8 |
| 4 | ground | 0 V | | |
| 5 | SDA, data | 3.3 V | the 0 ohm link R447 to the bus, which R874, 4.7K, pulls up | 4.7K to pin 8 |
| 6 | SCL, clock | 3.3 V | the 0 ohm link R446 to the bus, which R873, 4.7K, pulls up | 4.7K to pin 8 |
| 7 | write control | 0 V | R448, 4.7K, to ground | 4.7K to pin 4 |
| 8 | supply | 3.3 V | P3V3; C1233 and C1232 to ground | |

- **The address** is 0x50, plus 4 if E2 is high, plus 2 if E1 is high,
  for the lower 64 KiB, and one more for the upper: 0x56 and 0x57 on
  this board. An input that is open reads low.
- **Solder bridges between pins that are neighbours**: 1 and 2 put E1
  at half the supply, where it reads either way; 3 and 4 put E2 low,
  and the part at 0x52; 5 and 6 join data and clock, and nothing
  answers; 6 and 7 hold the clock at half the supply through R448, and
  nothing answers; 7 and 8 put write control high, and writes are
  refused.
- **The bus** is the MCU's I2C2: the clock on PF1 and the data on PF0,
  at 400 kHz. The MCU's own pull-ups are on as well, so its pins rest
  high where they reach nothing, and a bus without R873 and R874 can
  still work.
- **The temperature sensor**, U41, a TMP117 at 0x49, is the only other
  part on the bus, behind its own links R522 and R523. It is what
  tells a bus that does not work from an EEPROM that does not answer.
- **The board's power**: the button B1 cycles the 12 V. The BMC
  cannot.

## By hand

The same in a terminal program, at the prompt `uart:~$`. If you do not
know what stands on the line there, the first key is Ctrl-C, not
Enter. What is typed behind `eeprom` is decimal, or hexadecimal behind
`0x`, and a number that starts with `0` is octal. What is typed behind
`i2c` is hexadecimal, without `0x`.

| Line | What it does |
| --- | --- |
| `eeprom read eeprom@56 0 256` | The first 256 bytes, sixteen to a row |
| `i2c read i2c@40005800 49 0f 2` | The identity of the temperature sensor: `01 17` |
| `i2c scan i2c@40005800` | Asks every address: `49`, `56` and `57` on a good board. On a bus that is held it takes two minutes, in which the shell is deaf. The test does not use it |
| `i2c speed i2c@40005800 1` | The bus at 100 kHz, until `i2c speed i2c@40005800 2` or a reset of the BMC |
| `resize default` | The shell's width at 80 columns again. After `resize` in a narrow window the shell breaks what is typed into lines, and a run ends `NOT READY` or `FAIL` with the explanation `console` |

`eeprom write` and `eeprom fill` write wherever they are told: a line
with another offset can wipe a board's identity.

## What a pass does not show

| Not shown by a pass | Where it is checked |
| --- | --- |
| The pull-ups R873 and R874: the MCU's own may carry the bus | A meter with the power off: 4.7K from pin 6 and from pin 5 to pin 8 |
| R448, R449 and the two capacitors: the part works without them | A look at the board |
| A bus that refuses a transfer now and then: the firmware's driver tries again for 5 ms | A scope on pins 6 and 5 |
| A part that answers at more addresses than the two, or a larger one | The marking of U24; `i2c scan` by hand |
| That nobody else types in the BMC's shell during a run: its web console is a second way in | The promises of this page are for one writer |

## Try it without a board

[eeprom_sim.py](../scripts/bringup/eeprom_sim.py) is a simulated
board: the BMC's shell on a pseudo-terminal, over a model of the bus,
the EEPROM and the sensor. Start it in one terminal, with a fault if
you like, and run the test in another on the console that it names.
`--help` names the faults:

```
$ scripts/bringup/eeprom_sim.py at=0x54
console /dev/pts/11

$ scripts/bringup/test-eeprom.py --tty /dev/pts/11 --write
```

[run_eeprom_selftest.py](../scripts/bringup/run_eeprom_selftest.py)
checks the test itself against such boards, and with `--qemu` against
the firmware on QEMU, with Zephyr's own shell and EEPROM driver over a
model of the bus and the part:
[qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#testing-test-eeprompy).

## What has run where

| Where | What | When |
| --- | --- | --- |
| An Atlantis SLT board | Nothing | |
| An Atlantis EVB | Nothing. It has the same MCU, bus and part, and its image needs the commands as well: the line of [What you need](#what-you-need) with `atlantis_evb_mcu`. The designators and the supply on this page are the SLT's | |
| QEMU | The test against the firmware's own shell and EEPROM driver, over a model of the bus and the part: the 23 cases of the self-test that can run there. Not the MCU's I2C controller, its serial port or the part | 2026-12-15 |
| The simulated board | The test, not the firmware: all 48 cases of [run_eeprom_selftest.py](../scripts/bringup/run_eeprom_selftest.py) | 2026-12-09 |
