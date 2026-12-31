# Checking the identity EEPROM of an Atlantis SLT board

This is the bring-up procedure for the identity EEPROM of a new
Atlantis SLT board: U24, an M24M01 of 128 KiB on an I2C bus of the
BMC's MCU. On the SLT nothing but the BMC can reach it. Two checks of
[scripts/bringup/board-test.py](../scripts/bringup/board-test.py), its
group `eeprom`, read the part through the firmware's own driver and,
once the operator has said yes, write to it. This page is what
[Board validation](board-test.md) leaves out about them: what each
result means, and what to measure where.

- **Nothing is written without a `y`.** The read check writes nothing.
  The write check asks first, and then writes the last 4 bytes of the
  EEPROM, `0x1fffc` to `0x1ffff`, and only where they are blank or hold
  this check's marker or a part of it: the marker, and then `ff` again.
  Those 4 bytes are this check's: nothing else should be kept there.
  With `--batch` the write check is skipped before it types a line.
- **The BMC needs its board validation build**:
  [What you need](#what-you-need).
- **No Atlantis board has run any of this.** Every expectation here
  comes from reading: [What has run where](#what-has-run-where).

## The checks

```
$ scripts/bringup/board-test.py --tty TTY --test "I2C bus i2c2" --test EEPROM
```

| Check | What it does | Writes to the EEPROM |
| --- | --- | --- |
| `I2C bus i2c2 (I2C6)`, of the group `i2c` | Scans the EEPROM's bus: the temperature sensor at 0x49 and the EEPROM's two halves at 0x56 and 0x57 must answer. [Board validation](board-test.md) has the rest of it | no |
| [`EEPROM eeprom0 (M24M01 U24) read at both ends`](#the-read-check) | Reads the first 256 bytes of the EEPROM and its last 256, twice each, through the firmware's driver | no |
| [`EEPROM eeprom0 (M24M01 U24) last 4 bytes written and made blank again`](#the-write-check) | Asks, and on a `y` writes a marker to the last 4 bytes, reads it back, writes `ff` and reads that back | 4 bytes at its end, left blank |

The board's EEPROM path is checked when all three have passed.
`--test` runs the checks it names whatever the status file says of
them, and `--test EEPROM` alone the two EEPROM checks:
[Board validation](board-test.md) has how the script keeps its results
from run to run, and its other options. The commands run from the top
of a checkout of this repository. `TTY` is the serial device of the
BMC's console on your computer: [What you need](#what-you-need). Over
the network the script takes `--insecure http://ADDRESS` in place of
`--tty TTY`, and asks for the admin password: the board validation
build serves plain HTTP. On a new board run the checks on the console
first: [What has run where](#what-has-run-where) has how little the
network link has met.

## What you need

| You need | How to check | If not |
| --- | --- | --- |
| The board on its 12 V supply | The LED DS3 (12V Ready) is lit | The console's USB chip has its power from the cable: without 12 V the port is there and shows nothing |
| The board validation build on the BMC, which has the `eeprom` and `i2c` commands | The script ends at its start on another image: `its shell has no gpio command` | [Board validation](board-test.md) has the line that builds it. Flash it as [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md) says |
| The host off | The script powers it off at its start, and disables auto power-on, saying so; it ends there when it cannot: `the host is not off` | `power off` in the BMC's shell, and `power state` to see what it says |
| The BMC's console | The USB-C port J39 gives the computer four serial ports, and the console is the third, at 115200 baud, 8N1. `ls -l /dev/serial/by-path/` lists them under Linux: it is the entry ending in `:1.2-port0` that appears when J39 is plugged in | The names under `/dev/serial/by-id/` do not tell two boards apart: a USB chip of this kind without a serial number has the same four on every board, and so has the SoC's on the other USB-C port, J71. Leave J71 unplugged if you can: whoever opens or closes its first port moves the SoC's reset line |
| The port to itself | Close your terminal program before a run | Two readers of one port each get part of what the BMC prints: the script then waits for answers that the other reader took |
| Python 3.11 or later | `python3 --version` | The console needs nothing else; the network needs the `websockets` package |
| A terminal program, for the lines of this page that are typed by hand | `picocom -b 115200 TTY`, for example | |
| A meter, and a scope if a check fails | [The circuit](#the-circuit) names the points | |

The button B3 resets the BMC. Not B2: held for ten seconds it clears
the BMC's settings. Do not reset the BMC while a check reads or
writes: a part that was being read can hold the bus's data line low
afterwards, until the board's power is taken away.

## The read check

It asks the firmware for the EEPROM's size, then reads the first 256
bytes of the EEPROM and its last 256, twice each. The first are at the
bus address 0x56 and the last at 0x57.

| What you see | What it means, what to do |
| --- | --- |
| Two `PASS` lines, `read the same twice`, and `INFO` with `is blank (ff) in its first 256 bytes` | Both addresses answer. A new part is all `ff`, so nothing shows yet that data comes back right: the write check does |
| The same with `begins with a TlvInfo header` or `holds other data` | Both addresses answer and return the same bytes twice. The EEPROM has been programmed, and the check does not judge what it holds. The write check writes the last 4 bytes only |
| An `INFO` line about the last 4 bytes | They hold the marker of a write check that was cut off, which its next run removes, or something else, which it will not overwrite |
| `SKIP` or `FAIL` | [When a check fails](#when-a-check-fails) |

## The write check

Behind a read check of the same run that did not pass, the write
check asks nothing and types nothing. Before it asks, it reads the last
256 bytes and the 4 bytes at `0xfffc`, twice: it writes nothing on a
bus that gives two answers.
Then it says what the last 4 bytes hold and asks. On a `y` it reads
them once more, writes the 4 bytes `57 42 4d 43` at `0x1fffc`, reads
them back, writes `ff` and reads that back. They are the last bytes of
the part, in the half that the layout proposed for the EEPROM keeps in
reserve. Where the part's kind is in doubt, read the marking of U24
first: in a part of another kind that answers at the same two
addresses the 4 bytes can land elsewhere before the check knows. The
4 bytes at `0xfffc` are read again behind a write that failed or was
stopped: a part that drops the top bit of an address when it writes
puts them there.

The check types its lines one by one and presses Enter only behind a
line that the shell shows as it was typed: the shell drops input that
comes while it is busy, and a write whose offset lost a character
would be a write somewhere else.

| What you see | What it means, what to do |
| --- | --- |
| `PASS` with `took 57 42 4d 43, read back`, and `PASS` with `are ff again, read back` | The EEPROM takes data and gives it back: write control is not high, and the part's write cycle ends within the time that the firmware waits |
| `SKIP` with `not written: not wanted`, with `needs hands`, or with nothing behind `eeprom0` | You said no, the run had `--batch`, or you pressed `s`. Nothing was written. The check stands as skipped, or as passed where an earlier run passed it |
| `SKIP` with `not blank and not this check's marker` | The last 4 bytes hold something that the check does not know. Nothing was written, and nothing was asked. See below |
| `SKIP` with `its read check did not pass in this run` | The read check of the same run failed or was skipped. Nothing was written, and nothing was asked: see that check's line |
| `FAIL` | [When a check fails](#when-a-check-fails). Where no line `is written now` stands above it, nothing was written. Where one does, a line of the check says what the last 4 bytes hold then, from a read where it could make one: behind the `FAIL`, or before it where the console was lost |

**If a run is cut off** between the two writes, by a console that is
lost, by the board's power, or by a script that is killed, the last 4
bytes keep the marker and nothing else in the EEPROM is changed.
`--test EEPROM` runs the check again, from any computer, and on a `y`
it removes the marker first. A run without `--test` or `--all` does not
do that where the check has passed before: the script then leaves it
out. One Ctrl-C alone does not leave the marker: the check makes the
bytes `ff` before it stops. A second one can, and so can the first
where the check was already putting the bytes back behind a failure.
A script that is killed can also leave a line typed in the BMC's
shell: make Ctrl-C your first key there. On the console it is the
script's own first key too. Over the network it is not: the script's
first key there can be Enter, which runs such a line, and a
connection that is lost can leave one as well. That line stands in
the shell of the BMC's web console, not in the serial console's:
press Ctrl-C in the web console before the next run over the network.

**If the last 4 bytes hold something else**, such as what a write
leaves that lost its power in the middle, the check does not overwrite
them. This line in the BMC's shell makes them blank, and answers
`Verify OK`. Compare it with this page before you press Enter: it
writes wherever its offset says.

```
eeprom write eeprom0 0x1fffc 0xff 0xff 0xff 0xff
```

## When a check fails

A check says in one line what it saw. This table has what that means
for the board and what to check, by the words of the line. The
explanations were written before any board had failed: a failure may
fit none of them. They name pins of the part, and
[The circuit](#the-circuit) has what is on each pin of this board.

| The line has | What it means | What to check |
| --- | --- | --- |
| `is not on this build` | The BMC's firmware has no `eeprom` command, or no device `eeprom0`: it is a board validation build of a tree without the EEPROM's driver and its shell | Build and flash the board validation build of this tree: [What you need](#what-you-need) |
| `is not of 131072 bytes` | Where the line ends in another count of bytes, the firmware's devicetree gives the EEPROM another size than the script's table. Anything else behind `says` is what the shell printed in place of the size, and another row may have its words | Which board the image was built for |
| `EEPROM read failed`, in a line that is not of a write | The driver got no answer from the part at that end's bus address. The scan of the bus says which case it is: run `--test "I2C bus i2c2"`. **The scan itself ends `no prompt back within 30 s`**: a line of the bus is held low. Asking every address takes two minutes there, and the shell takes no line until it is done, so the read check behind the scan in that run fails for want of a prompt, the write check is skipped behind it, and a run started within those two minutes gets no prompt either: wait, then look at the lines of the bus. **Nothing answers**, the temperature sensor at 0x49 included: the bus does not work, and the cause can be at the EEPROM all the same, a part that holds a line or a solder bridge at its pins 5, 6 and 7. **0x49 answers and 0x56 does not**: the bus works, and the fault is between the bus and the part, or the part. **0x54, 0x52 or 0x50 answers**, with the address behind it: an EEPROM is there with a chip enable input low, E1, E2 or both; an input that is open reads low. **0x56 answers and 0x57 does not**, so that the start reads and the end does not: the part is not a 1 Mbit part | A bus that does not work: the clock (pin 6) and the data line (pin 5) of the EEPROM at rest, both must be at 3.3 V. A line at 0 V is a short, or a part that holds it because a reset of the BMC cut a transfer: take the board's power away and put it back, `bmc reboot` does not free it. Both at 3.3 V: pins 5 and 6 are bridged, with no resistance between them when the power is off; or the lines do not reach the MCU, whose own pull-ups keep its pins high; or neither part has its supply. No part: is it fitted, pin 1 where it belongs? 3.3 V on its pin 8 and 0 V on its pin 4; 3.3 V at rest on its pins 6 and 5, and a pin without it names the link between that pin and the bus. Another address: pin 2 (E1) and pin 3 (E2) must both be at 3.3 V; the pull-up of the pin that is not, or a solder bridge to the pin beside it, 3 to 4 puts E2 low and 1 to 2 puts E1 at half the supply. Half a part: read its marking |
| `differ` | The EEPROM answers, and transfers go wrong now and then, as they do when the signals of the bus are at their limit. Nothing was written | The two pull-ups of the bus: with the power off, 4.7K from each line to pin 8 of the part. Pins 6 and 5 on a scope: the lines rise from 1 V to 2.3 V within 300 ns and rest at 3.3 V; and the supply on pin 8. By hand, `i2c speed i2c2 1` in the BMC's shell runs the bus at 100 kHz until the BMC is reset or the script's scan of the bus runs, which ends by putting 400 kHz back: run `--test EEPROM` behind it, without the scan, and a board that passes then has slow edges |
| `not what they were before the question` | The bytes that decide whether the check may write changed while the question stood: the bus gave another answer, or something else wrote to the EEPROM. Nothing was written | As for `differ`; and that nobody else types in the BMC's shell |
| `EEPROM write failed` | The EEPROM answered reads and refused a write, which is what the part does while its write control input (pin 7) is high: it acknowledges its address and not the data. Behind a `PASS` or an `is removed` line of the same check a write did arrive, so it is not write control: transfers go wrong now and then, as for `differ` | Pin 7 of the part: it must be at 0 V. A pin 7 that is high has a solder bridge to pin 8 beside it. An open pin 7 still lets the part write, so a missing pull-down is not the cause |
| `Verify failed`, `that the BMC verified`, or `0x1fffc: EEPROM read failed` | The EEPROM took a write and the data is not there, or the read behind the write failed | The marking of the part first: is it an M24M01? The supply on its pin 8 during a write, on a scope. Run again: the same wrong bytes each time are the part, other bytes each time the signals. A read that failed behind a write, of bytes that read well later: the part writes for longer than the 5 ms that the firmware waits |
| `a write went to another address` | The marker is at `0xfffc`: the part dropped the top bit of the address it was given. The check leaves it there | The marking of the part: it is not an M24M01, or not a whole one. What stood at `0xfffc` before is in the line; `eeprom write eeprom0 0xfffc` with those 4 bytes, each behind `0x`, puts it back: the line prints them in hexadecimal, and the shell reads a bare number as decimal. Compare the line before you press Enter, as in [The write check](#the-write-check) |
| `a write of ff did not make them blank`, or `may hold the marker` | The check could not make the last 4 bytes blank again, or could not read them twice the same, or could not read the 4 bytes at `0xfffc` behind them: the brackets of the line say which. Nothing else in an M24M01 was written | What the line before it, or behind it where the console was lost, says failed, and what the line itself says of the write of `ff`. Then `--test EEPROM` again: the write check removes its own marker first |
| `was not run`, `no prompt back`, `not answered as asked`, `Booting`, `a line may be left typed`, or the link's own word for its end (the tty closed, Input/output error, the BMC closed the shell) | The console did not show the BMC's shell as the check needs it, or went away: a line was not shown as it was typed, an answer did not come or was not the answer of the line that was typed, or the BMC restarted. A line that was not shown as typed was not run | Did a scan of the bus end `no prompt back within 30 s` just before? Then the bus is held, not the console: the row of `EEPROM read failed`. Is it the BMC's console, at 115200 baud? Close other programs that read the same port. A shell that somebody made narrow with `resize` breaks what is typed into lines: `resize default` by hand. After `a line may be left typed` the run ends, and the script types no more than the write check's last try to make the bytes `ff`, which begins with a Ctrl-C and goes on only behind a prompt: the first key in the BMC's shell must be Ctrl-C, not Enter |
| `its read check did not pass in this run` | The read check of the same run failed, or was skipped, and the write check leaves a part alone whose reads went wrong a moment ago. Nothing was written | The row of the read check's own line. Then both again: `--test EEPROM` |
| `not blank and not this check's marker` | The last 4 bytes hold something else. Nothing was written | [The write check](#the-write-check), "If the last 4 bytes hold something else" |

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
- **The bus** is the MCU's I2C2, `i2c2` in the shell: the clock on PF1
  and the data on PF0, at 400 kHz. The MCU's own pull-ups are on as
  well, so its pins rest high where they reach nothing, and a bus
  without R873 and R874 can still work.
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
| `eeprom read eeprom0 0 256` | The first 256 bytes, sixteen to a row |
| `i2c read i2c2 49 0f 2` | The identity of the temperature sensor: `01 17` |
| `i2c scan i2c2` | Asks every address: `49`, `56` and `57` on a good board. On a bus that is held it takes two minutes, in which the shell is deaf |
| `i2c speed i2c2 1` | The bus at 100 kHz, until `i2c speed i2c2 2`, a reset of the BMC, or the script's scan of the bus, which ends at 400 kHz |
| `resize default` | The shell's width at 80 columns again. After `resize` in a narrow window the shell breaks what is typed into lines, and a check ends with `was not run` or `no prompt back` |

`eeprom write` and `eeprom fill` write wherever they are told: a line
with another offset can wipe a board's identity.

## What a pass does not show

| Not shown by a pass | Where it is checked |
| --- | --- |
| The pull-ups R873 and R874: the MCU's own may carry the bus | A meter with the power off: 4.7K from pin 6 and from pin 5 to pin 8 |
| R448, R449 and the two capacitors: the part works without them | A look at the board |
| A bus that refuses a transfer now and then: the firmware's driver tries again for 5 ms | A scope on pins 6 and 5 |
| A part that answers at more addresses than the two, or a larger one | The marking of U24; the scan's line of what else answers |
| A part that drops the top bit of an address when it reads as well as when it writes: both ends are then the same bytes, the marker goes to `0xfffc` and comes away again, and all three checks pass | The marking of U24 |
| The bus at its own 400 kHz: a run that was killed while the `i2c` group tried the bus's other speeds leaves it at the last speed that was tried until the BMC is reset, and the EEPROM checks run at the speed they find | The scan in the same run, which ends by putting the speed back; or a reset of the BMC before the run |
| That nobody else types in the BMC's shell during a run: its web console is a second way in | The promises of this page are for one writer |

## Try it without a board

[eeprom_sim.py](../scripts/bringup/eeprom_sim.py) is a simulated
board: the BMC's shell on a pseudo-terminal, over a model of the bus,
the EEPROM and the sensor. Start it in one terminal, with a fault if
you like, and run the checks in another on the console that it names.
`--help` names the faults:

```
$ scripts/bringup/eeprom_sim.py wp
console /dev/pts/11

$ scripts/bringup/board-test.py --tty /dev/pts/11 --test EEPROM --status sim.json
```

and, with write control high as above, the write check ends:

```
  >> Its last 4 bytes, at 0x1fffc, are blank (ff): write 57 42 4d 43 there, and ff again? [y/n, or s to skip] y
INFO: EEPROM eeprom0 is written now: its last 4 bytes may hold 57 42 4d 43 until this check says that they are ff again.
FAIL: EEPROM eeprom0 write of 57 42 4d 43 at 0x1fffc: EEPROM write failed (err -5).
INFO: EEPROM eeprom0 last 4 bytes read ff: nothing is left written.
```

The simulated board answers the lines that the script types at its
start, the two EEPROM checks and the scan of their bus, and no other
check. [run_eeprom_selftest.py](../scripts/bringup/run_eeprom_selftest.py)
checks the two checks against such boards, and with `--qemu` against
the firmware on QEMU, with Zephyr's own shell and EEPROM driver over a
model of the bus and the part:
[qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#testing-the-eeprom-checks).

## What has run where

| Where | What | When |
| --- | --- | --- |
| An Atlantis SLT board | Nothing | |
| An Atlantis EVB | Nothing. It has the same MCU, bus and part; `board-test.py` has no checks for it, and its board validation build has no `eeprom` command. The designators and the supply on this page are the SLT's | |
| QEMU | The two checks against the firmware's own shell and EEPROM driver, over a model of the bus and the part, on the console: the 35 cases of the self-test that can run there. Not the MCU's I2C controller, its serial port or the part | 2026-12-18 |
| QEMU, over the network | The scan and the two checks over the firmware's websocket shell, with the answers piped in: a pass, a write that the part refused, and a no. In an image that this tree does not keep | 2026-12-18 |
| The simulated board | The two checks and the scan, not the firmware: all 76 cases of [run_eeprom_selftest.py](../scripts/bringup/run_eeprom_selftest.py) | 2026-12-18 |
