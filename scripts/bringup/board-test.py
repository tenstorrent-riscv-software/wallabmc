#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Validate a board's MCU pins and buses through the BMC shell.

Runs against a WallaBMC built as its test board variant, which adds the
Zephyr gpio and i2c shells and its own jtag loop and console loop
commands (see docs/board-test.md), over the network or over the BMC's
console UART:

    scripts/bringup/board-test.py --insecure http://192.168.1.5
    scripts/bringup/board-test.py --only i2c,mux --insecure http://192.168.1.5
    scripts/bringup/board-test.py --tty /dev/ttyUSB2
    scripts/bringup/board-test.py --tty /dev/ttyUSB2 --only sd,nor
    scripts/bringup/board-test.py --status slt-7.json --insecure http://192.168.1.5
    scripts/bringup/board-test.py --list

The checks are in groups. Those the MCU can do by itself run unattended:
the levels of its inputs, the select lines of each mux read back on every
route, a scan of each I2C bus and a read of the devices on it, the
HSE crystal measured against this computer's clock and the LSE crystal
against HSE. The rest
need hands, or a word: a DIP switch section to flip while the MCU reads
its line, a pin the MCU drives while a meter is on its test point, a
jumper between two pins, a line driven from the USB bridge. Each of those
says what to do and waits for Enter, or asks what is seen and takes y or
n, as pressed; s skips one, and --batch skips them all. A check whose far
end is a device on this machine, a tty at a console's far end given with
--far-tty, a USB bridge's channel given with --ftdi or an I2C master
given with --far-i2c, runs by itself once the device is named.

Every check starts with a line saying what it tests, and each of its steps
ends with a PASS, FAIL, SKIP or INFO line; the exit status is 1 when any
failed. The results are kept across runs in --status FILE, status.json unless
said, one board's, its BMC's UUID checked: the run starts with where the
campaign stands and a menu, every check again, those that have never
passed, those of them not skipped last time, or checks picked from a list,
Enter repeating the last run or its picks, q or Esc quitting; --all and --test PATTERN answer it from the
command line, --batch takes the never-passed ones. The end, or Ctrl-C,
asks whether to keep the run's results and for a note on it, and a second
Ctrl-C quits with the file untouched. --list shows the runs and where each
check stands.
The groups sd and nor go through the BMC's card writer and boot flash
writer, all from the shell: they probe, and write test data that the BMC
makes itself with the test build's sd fill and nor fill, so they need no
network either. They OVERWRITE the card in the slot and the whole boot
flash: each asks first, the word yes typed out before anything is written,
and --overwrite sd,nor says it on the command line, as --batch needs it.
Over the network the password is -p, $WALLABMC_PASSWORD or prompted for,
and the websockets package is needed; over the console UART neither is.
A BMC given as an address alone is taken as https when port 443 answers, and as http when
port 80 alone does, as a test build's, serving plain HTTP, does: that needs --insecure.
"""

import argparse
import asyncio
import codecs
import getpass
import importlib.util
import inspect
import json
import os
import re
import signal
import socket
import select
import ssl
import subprocess
import sys
import termios
import threading
import time
import tty
import zlib
from dataclasses import dataclass, field
from urllib.parse import urlsplit

# The probe for an address alone is bmc_upload's, in scripts/
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bmc_upload import probe_scheme  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))  # test-sd.py and test-nor.py are beside this script

# The shell's prompt, bmc:~$ on the websocket (CONFIG_SHELL_WEBSOCKET_PROMPT) and uart:~$ on the
# console UART, at the end of what has arrived; and at the start of a line the shell reprinted,
# more than once where it printed the prompt again with no log line between
PROMPT = re.compile(r"\w+:~\$ $")
PROMPT_LINE = re.compile(r"^(?:\w+:~\$ )+")
PROMPTED = re.compile(r"\w+:~\$ ")  # and anywhere in what has arrived, for typed()
CMD_TIMEOUT = 10  # seconds for the prompt to come back after a command
ECHO_TIMEOUT = 2  # seconds for the shell to show a line typed without its Enter, or its prompt on a Ctrl-C
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[0-9@-Z\\-_])")  # VT100 sequences the shell writes
SGR = re.compile(r"\x1b\[[0-9;]*m")  # of them, the colours the shell gives its prompt and its errors
# A log line, which shares the shell's channel: on the console UART with its level and a line end,
# on the websocket as a frame of its own with neither
LOGLINE = re.compile(r"^\[\d\d:\d\d:\d\d\.\d{3},\d{3}\] ")
# A log line's parts: the console's carry the level, the websocket's do not. A debug line's module
# ends at a dot, and the function's name starts the message: wallabmc_power.rail_on: P5V on
LOGSTAMP = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\.(\d{3}),(\d{3})\] (?:<\w+> )?(?P<module>[^\s.]+)(?:: |\.)(?P<msg>.*)$")
POWER_TIMEOUT = 30  # eleven steps of up to a second each, and their settling
# What "jtag loop" and "console loop" print
JTAG_LOOP = re.compile(r"^\S+ \S+: (\d+) bits, (\d+) wrong(?:, first at bit (\d+))?, (\d+) us$")
UART_LOOP = re.compile(r"^\S+ (?:to \S+ )?at (\d+) baud: (\d+) sent, (\d+) back, (\d+) wrong(, errors:.*)?$")
UART_SEND = re.compile(r"^\S+ at (\d+) baud: (\d+) sent$")  # what "console send" prints
UART_RECV = re.compile(r"^\S+ at (\d+) baud: (\d+) expected, (\d+) back, (\d+) wrong(, errors:.*)?$")  # and "console recv"
HEXDUMP = re.compile(r"^[0-9A-Fa-f]{8}: ((?:[0-9a-f]{2}\s+)+)\|")  # shell_hexdump_line
UART_LOOP_BYTES = 256  # what a console loop sends at each rate, console loop's most
UART_LOOP_PASSES = 16  # and how many times over
# The pattern the console commands send and expect, src/board_test.c's: byte i is 0x55 ^ (i * 29)
UART_PATTERN = bytes((0x55 ^ (i * 29)) & 0xFF for i in range(UART_LOOP_BYTES)) * UART_LOOP_PASSES
SENSOR = re.compile(r"^Sensor (\S+): (-?\d+\.\d+) °C$")  # what "sensors show" prints
# What "clock lse" prints, src/board_test.c's
LSE_RTC = re.compile(r"^RTC clock: (\S+)$")
LSE_STARTED = re.compile(r"^LSE: (?:started in (\d+) ms|running already), drive (\S+)$")
LSE_STUCK = re.compile(r"^LSE: not started within (\d+) ms, drive (\S+)$")
LSE_MEASURED = re.compile(r"^LSE: (\d+\.\d+) Hz, ([+-]\d+\.\d) ppm, against HSE, TIM5 at (\d+) Hz$")
UPTIME = re.compile(r"^Uptime: (\d+) ms$")  # what "kernel uptime" prints
# The HSE check: the uptime read this many times at each end, the quickest read kept; the wait
# between the ends, as long as the reads need for an uncertainty of HSE_TARGET ppm, within HSE_WAIT s
HSE_READS = 8
HSE_TARGET = 20
HSE_WAIT = (60, 300)
HSE_POLL = 60  # s between uptime reads while it waits: a reset is caught, and the link kept busy
AUTO_POWERON = re.compile(r"^Host auto poweron: (\d+)$")  # a line of "config show"
SAVED_POWERON = re.compile(r"^host_auto_poweron: (.*)$")  # its line of "config show -f"
RESET_WAIT = 15  # seconds for the operator to press the reset button once asked
READY = "Press Enter when ready"  # the prompt where the heading has said what to set up
RULE = "-" * 80  # between checks
MIB = 1024 * 1024
PROBE_WAIT = 40  # seconds for "sd probe" or "nor probe": the shell itself waits 30 for the job
WRITE_WAIT = 1800  # seconds for an sd fill or nor fill job to end
# Seconds a job that is still there is waited for, as test-sd.py and test-nor.py wait: the SD controller
# gives up on data that does not come by then, and a flash job that has not ended by then is stuck
JOB_WAIT = {"sd": 400, "nor": 30}
# What the writers' shell commands print, src/sd.c and src/nor.c
STATUS = re.compile(r"^\S+: (\w+(?: \(stalled\))?), host \w+$")  # the first line of "sd status", "nor status"
FOUND = re.compile(r"^(?:card|flash): (.+)$")  # what a probe found
NOT_DONE = re.compile(r"failed: (.+?) \(err=-?\d+\)")  # "sd probe failed: no card (err=-19)", "last job: failed: ..."
DETECT = re.compile(r"^card detect ([01]), as the job read it$")
SECTORS = re.compile(r"(\d+) sectors written, (\d+) unchanged$")  # the end of a nor write's last job line
# Log messages that tell of a failure, where the line carries no level, the websocket's
TROUBLE = re.compile(r"fail|error|not good|mismatch|invalid|no card|no flash|the ID reads", re.I)
# After these the next pattern says more about the same card; after any other, the same again
DATA_ERRORS = ("write failed", "read failed", "verify mismatch")
# The sd group's patterns, as test-sd.py's test patterns, for sd fill: a name, the pattern and its seed
SD_PATTERNS = (("zeros", "00", 0), ("ones", "ff", 0), ("0f", "0f", 0), ("5a", "5a", 0), ("walking", "walking", 0),
               ("random", "random", 11))
# A job that sd fill or nor fill could not start or that failed: its words, and how far a nor write got
FILL_FAILED = re.compile(r"failed: (.+?) \(err=-?\d+\)(?:, (after \d+ of \d+ bytes))?")


def step_gaps(logs):
    """The sequencer's steps from its log, (enable, ms after the first), in order; nothing when
    the debug level's lines, "rail_on: P5V on", are not there."""
    steps = [(t, m.group(1)) for t, msg in logs for m in [re.match(r"^(?:\w+: )?(\S+) on$", msg)] if m]
    return [(name, round((t - steps[0][0]) * 1000)) for t, name in steps]


def log_entry(line):
    """A log line as (seconds into the day, module, message), or None for anything else."""
    m = LOGSTAMP.match(line)
    if not m:
        return None
    h, mi, s, ms, us = (int(x) for x in m.groups()[:5])
    return h * 3600 + mi * 60 + s + ms / 1000 + us / 1e6, m.group("module"), m.group("msg")


KINDS = ("clock", "read", "sensor", "mux", "switch", "drive", "loop", "external", "i2c", "eeprom", "jtag", "uart",
         "power", "sd", "nor", "reset")
SCOPE_CHANNELS = 4  # an oscilloscope's channels, unless --scope-channels says


class CheckError(Exception):
    """A check that cannot be made: the shell command is missing, the BMC did not answer."""


class LinkLost(CheckError):
    """The shell did not come back after the BMC was reset or unpowered, or was not this BMC's when it
    did, or did not show a line of typed() dropped: the run cannot go on."""


# ---------------------------------------------------------------------------
# What a board has: the tables at the end of this file are made of these


@dataclass(frozen=True)
class Pin:
    """An MCU pin by its STM32 name, PD10, and the signal on it."""

    name: str
    signal: str = ""
    low: bool = False  # active low: a meter sees its bit inverted

    @property
    def port(self):
        return "gpio" + self.name[1].lower()

    @property
    def num(self):
        return int(self.name[2:])

    def __str__(self):
        return f"{self.name} {self.signal}".rstrip()


@dataclass
class Read:
    """An input to read: expect its value, or None to report it. The pin is configured as the
    devicetree has it, flags being the gpio shell's letters after i (u pull-up, d pull-down, l
    active low), so the value is the one the firmware sees, and its polarity survives the check."""

    pin: Pin
    expect: int | None
    why: str
    flags: str = ""
    hold: str = ""  # a button the operator holds to change it, and the value it reads then
    held: int | None = None
    looks: str = ""  # the button as the operator finds it, "the blue USER button", for the prompts
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class Sensor:
    """A reading of the firmware's own, from "sensors show", judged against a range: the MCU's die
    temperature, which on a bench is the room's plus its own few degrees."""

    name: str
    what: str
    low: float
    high: float


@dataclass
class Hse:
    """The HSE crystal, which clocks the core, every timer, the UARTs and the BMC's uptime, measured
    as the uptime's drift against this computer's clock over minutes, judged to within ppm, the
    crystal's tolerance with room. Every frequency the BMC measures, LSE's too, is against HSE:
    this goes first. This computer's clock is as good as NTP keeps it, a few ppm."""

    name: str
    ppm: float


@dataclass
class Lse:
    """The LSE crystal started with the test build's clock lse, which leaves the RTC's clock as it
    is, and its frequency measured against HSE, judged to within ppm: the two crystals'
    tolerances together, wide enough that a pass says the oscillator works, not that it is
    trimmed. The RTC can be moved to LSE once this passes."""

    name: str  # the crystal
    ppm: float
    drive: str = "low"  # the drive level to start it at, the reset value
    timeout: int = 5000  # ms for it to start; the STM32F7 datasheet's tSU(LSE) is 2 s typical


@dataclass
class MuxLines:
    """A mux's select lines on each route, each read by the operator with a meter where it reaches
    the mux, its chip's select pin, or a header pin on a Nucleo: the line must carry the bit of
    the route's state there, inverted on an active-low line, the TS3A27518Es' EN. With nobody at
    the bench they are read back as the firmware sees them, the bits themselves, which only says
    the MCU drives its own pins."""

    mux: str
    lines: list  # Pins in bit order, as the gpio-mux controller's mux-gpios
    states: dict  # route -> controller state, as the wallabmc,mux node's mux-states
    at: tuple = ()  # where each line is read, in the lines' order
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class Switch:
    """A DIP switch on a mux's select lines: the MCU reads the lines as inputs while the operator flips
    each section. ON grounds the line, OFF leaves it to its pull-up."""

    name: str
    mux: str
    sections: list  # (section number, Pin, active low), the polarity being the mux-gpios one
    restore: str  # where to leave the sections


@dataclass
class Drive:
    """An output the MCU drives both ways while the operator measures the other end."""

    pin: Pin
    where: str
    owned: bool = False  # the firmware drives it already: set it, do not reconfigure, and put it back
    high: str = "high"  # what the operator should see there driven high, and driven low
    low: str = "low"
    do: str = ""  # what to do, when it is not to probe where
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class Watch:
    """An output the firmware drives by itself, which the operator watches: a status LED."""

    pin: Pin
    what: str  # what the firmware does with it, as a bare verb: "blink twice a second"
    where: str  # what to watch


@dataclass
class Loop:
    """Two pins the operator connects: one drives, the other reads, then the other way. With idle,
    the pins reach the connection through level shifters whose pull-ups hold both lines at idle
    while nothing drives them, stronger than the MCU's pulls: not connected, the other line must
    stay at idle with one driven away from it; connected, it must follow with no pull; then the
    connection is taken off."""

    a: Pin
    b: Pin
    ends: tuple  # where each is reached, (a's, b's)
    idle: int | None = None  # the level shifters' pull-ups hold the lines at, where they do
    via: str = ""  # the shifter between the pins and the connection, for the title
    rails: str = ""


@dataclass
class External:
    """An input something off the MCU drives: the operator does so and the MCU sees it change."""

    pin: Pin
    bridge: str  # whose line it is: the SoC-side or the STM32-side USB bridge
    where: str  # the line: the bridge's channel and bit, and its USB connector
    how: str  # how to drive that: the bit in pyftdi, for the operator
    channel: str = ""  # the channel as --ftdi names it, and the line's bit: given, the script drives it
    bit: int = -1


@dataclass
class I2cBus:
    """An I2C bus to scan. expect maps the addresses that must answer to what they are; None means
    report whatever answers; maybe names addresses that may answer; need is a question to ask first,
    and the bus is expected to have at least one device when the answer is yes."""

    bus: str  # devicetree node label
    name: str
    expect: dict | None
    probes: list = field(default_factory=list)  # (what, address, register, bytes, check)
    need: str = ""
    maybe: dict = field(default_factory=dict)
    # Bus speeds to scan and probe at, as (code for "i2c speed", name), and the devicetree's, which
    # must work and is put back; a shortfall above it is reported, the devices may not be rated for it
    speeds: tuple = ()
    speed: int = 0


I2C_SPEEDS = ((1, "100 kHz"), (2, "400 kHz"), (3, "1 MHz"))  # the STM32 takes no more


@dataclass
class I2cFar:
    """An I2C bus with a master on this machine at its far end, pyftdi's, and the BMC answering on
    it as the test build's EEPROM target: the target registered, the master scans the bus, which
    must find the target and nothing else, writes a pattern to it and reads it back, twice over
    with different bytes so that a stale answer shows, and from an offset, at each speed; then
    the target is unregistered, the bus the BMC's again. The devicetree's speed must work, the
    rest are reported. The master is given with --far-i2c bus=URL, an FTDI in pyftdi's I2C mode,
    AD0 SCL, AD1 and AD2 SDA, AD7 to SCL for the clock stretching the STM32 does, at the bus's
    own level, 1.8 V through U67 on the SLT; without it the check is skipped."""

    bus: str  # devicetree node label
    name: str
    target: str  # the EEPROM target's node label, as i2c target register takes it
    addr: int  # its address
    where: str  # where the master connects, and at what level
    speeds: tuple = ((100000, "100 kHz"), (400000, "400 kHz"))
    speed: int = 100000  # the devicetree's
    rails: str = ""


@dataclass
class I2cLoop:
    """An I2C bus of the MCU joined at its far end to another bus, one with devices on it, so
    that the MCU finds and reads them from this end with no master or device off the board. The
    operator makes the connection, the bus is scanned and probed as I2cBus does at the
    devicetree's speed alone, then the operator puts the board back. On the SLT the SoC link,
    I2C2, is wired on U67's SoC side to the SoC's own I2C4, which J67 and J68 at 2-3 put on the
    PMIC bus: both of the SoC's I2C paths through U67, two shifter channels in series each way,
    and the PMIC bus with the pull-ups the SoC will have on it, U67's own."""

    scan: I2cBus  # the bus from this end: what must answer there, and what is read
    setup: str  # the connection, said as a step
    restore: str  # what puts the board back, said as a step
    rails: str = ""


@dataclass
class I2cLoopTarget:
    """An I2C bus of the MCU joined at its far end to another of its buses, on which the BMC
    answers as the test build's EEPROM target, so that the BMC is both the master and the target
    of the link with nothing off the board. The operator makes the connection, the target is
    registered, and the master's bus is scanned, which must find the target and nothing else; 16
    bytes are written to it, in two writes of 8, within the 15 the i2c shell takes in one, and read
    back, twice over with different bytes so that a stale answer shows, and the last 8 from their
    offset; at the devicetree's speed alone. Then the target is unregistered and the operator
    puts the board back. On the SLT the MCU's I2C5, i2c4, reaches U67's I2C4 channels with J67
    and J68 each wired pin 1 to pin 3, the jumper off and the PMIC bus left out, and the wires
    of I2cLoop join those to I2C2, the SoC link, where the BMC answers on i2c1: the link in the
    direction the host-control protocol uses, the BMC the target, through both of the SoC's I2C
    paths."""

    bus: str  # the master's bus, devicetree node label
    name: str
    target_bus: str  # the target's
    target: str  # the EEPROM target's node label, as i2c target register takes it
    addr: int  # its address
    setup: str  # the connection, said as a step
    restore: str  # what puts the board back, said as a step
    rails: str = ""


@dataclass
class I2cAlert:
    """A device's alert line, made to assert: a limit written over the bus so that the device must
    alert, the MCU's input read, then the limit put back and the alert cleared, and the input read
    again. The input is configured as the devicetree has it, flags as Read takes them, so it reads
    1 asserted."""

    bus: str
    addr: int
    name: str
    pin: Pin
    flags: str
    arm: str  # the register and bytes "i2c write" takes, that make the device alert
    disarm: str  # and that take it back
    clear: str = ""  # a register and count to read that clears the alert, when a read does
    within: float = 2.5  # seconds for the device to alert, a conversion or two


@dataclass
class Eeprom:
    """An EEPROM through the firmware's own driver, with the eeprom shell: its size, as the
    devicetree has it, then 256 bytes at its start and at its end, each read twice, which must
    give the same bytes both times. at is the bus address of each end, where the part answers at
    one a half: the two reads then take both. What the part holds is said, not judged."""

    dev: str  # devicetree node label, as the eeprom shell takes it
    name: str
    size: int
    bus: str  # its bus, which an I2cBus of the table scans
    at: tuple = ()  # the bus addresses of its first and of its last bytes


@dataclass
class EepromWrite:
    """A write to that EEPROM, once the operator has said yes: its last four bytes take a marker,
    which is read back, and are made ff again, which is read back. Only where they are ff, or
    hold the marker or a part of it, which a run that was cut off leaves and this removes first:
    anything else there is left alone. Before the question the part's last 256 bytes, and the four
    where a write lands that loses its top address bit, are read twice, and nothing is written on
    a bus that gives two answers, nor behind a read check of the same run that did not pass. Every
    line of the check is typed with Shell.typed(): a write whose offset lost a character would be
    a write somewhere else. Whatever stops the check between its writes, a refusal, a reply that
    is lost or the operator's Ctrl-C, a closing step writes ff where a read shows the bytes not
    blank, and says what they hold then, or that it could not. A Ctrl-C in that step, a lost
    console or the board's power can leave the marker."""

    dev: str
    name: str
    size: int


EEPROM_MARK = b"WBMC"  # what the write check puts in an EEPROM's last bytes, and takes out again
EEPROM_BLANK = b"\xff" * len(EEPROM_MARK)  # and what it leaves there


@dataclass
class JtagUsb:
    """A JTAG chain's USB route: the mux on USB, so that the USB bridge sees its own line back on TDO
    through the connection the loop has, driven over its USB with pyftdi in bitbang mode, as the
    external checks drive lines, the chosen bit an output and no other. With the bridge's channel
    named by --ftdi the script drives each line and reads TDO itself; without it the operator
    drives TDI, the last line, with the one-liner in the table's comment, and says whether TDO
    followed. The bridge's half of the mux, which a loop through the BMC never crosses."""

    mux: str
    channel: str  # the bridge's channel as --ftdi names it
    bits: dict  # the lines' bits on the channel, as jtag loop names them, tdo among them
    where: str  # the channel and its USB connector, for the result lines
    how: str  # the channel and bits, for the operator's pyftdi one-liner
    route: str = "USB"


@dataclass
class JtagLoop:
    """A JTAG chain looped at its far end: each output connected to TDO in turn, and a pattern the
    bit-bang drives read back through "jtag loop", as fast as the GPIOs go."""

    chain: str  # the node's label, as jtag loop takes it
    lines: list  # (the line as jtag loop takes it, its Pin, its far end)
    tdo: str  # the far end of TDO
    bits: int = 1000
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs
    usb: JtagUsb | None = None  # the chain's USB route, tested through the same connections


@dataclass
class UartLoop:
    """A host console's UART looped at its far end, TX to RX, and a pattern sent and read back by
    "console loop" at each baud rate: the devicetree's must work, the rest are reported."""

    console: str  # the node's label, as console loop takes it
    link: tuple  # the far ends of TX and RX, connected
    baud: int  # the devicetree's rate
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000, 6000000)
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class UartCross:
    """Two host consoles connected to each other at the far end, each TX to the other's RX, and a
    pattern sent from each and read back on the other by "console loop" at each baud rate: a
    receiver against the other transmitter's clock, which a loopback never is, so a baud rate
    off on one UART shows. Run after the loopbacks, so that a failure here is read against the
    single paths' own results."""

    a: str  # the consoles' node labels
    b: str
    links: tuple  # the two connections, each (a TX's far end, the other's RX's)
    baud: int  # the rate both must hold, the higher of their devicetree rates
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000, 6000000)
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class Reset:
    """The MCU's reset button: pressed once the check is watching, the shell must go away and come
    back with an uptime shorter than the wait, over the console or the network alike."""

    button: str  # its label, B2
    looks: str = ""  # as the operator finds it, "the black RESET button", for the prompts
    signal: str = "NRST"
    boot: float = 90  # seconds for the shell to be back, the network's DHCP included


@dataclass
class UartPath:
    """A host console's UART looped at its far end as UartLoop has it, but with its mux on another
    route, usb or header, so that the near end is a tty on this machine: the USB bridge's channel, or a
    USB serial cable on the header. A pattern goes out of that tty and must come back to it at each
    baud rate, the BMC's UART out of the path: the halves of the mux a loopback through the BMC
    never crosses. Then, with the mux put on another route, nothing must come back: the mux
    switches. The tty is given with --far-tty route/console=DEV; without it, the operator opens
    the tty in a terminal and says whether typed characters come back, on the route and off it."""

    console: str
    mux: str
    route: str
    port: str  # what the tty is: the bridge's channel, or the cable and where it goes
    link: tuple  # the far ends of TX and RX, connected
    baud: int  # the devicetree's rate, which must work
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000)  # the rates termios names, to 3 Mbaud
    off: str = "BMC"  # the route the mux is put on to show nothing comes back then
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class UartFar:
    """A host console's UART with a tty on this machine at its far end, the shifter's 1.8 V pins,
    the mux on the BMC's route: the pattern sent out of the console by "console send" and read at
    the tty, then written at the tty and awaited by "console recv", at each baud rate, each
    direction on its own, which a loopback never is. The tty is given with --far-tty BMC/console=DEV:
    a J-Link's VCOM with its VTref on DVDD_1V8, or a 1.8 V USB serial cable; without it the check
    is skipped, there being no one to read the far end."""

    console: str
    port: str  # what the tty is and where it connects: its RX to the console's TX, TX to RX, ground
    baud: int  # the devicetree's rate, which must work
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000)  # the rates termios names, to 3 Mbaud
    route: str = "BMC"  # the mux's route to the BMC, the key's first half
    rails: str = ""  # the rail to hold the power sequence up to, the host off, for what this needs


@dataclass
class Bench:
    """Something done and measured at the bench, the MCU out of it: what to do, then whether what
    should follow is seen. With pin, an output of the firmware's set to level first and put back."""

    name: str
    do: str
    question: str
    pin: Pin | None = None
    level: int = 0
    rails: str = ""
    channel: str = ""  # a USB bridge channel's line, as --ftdi names the channel, the script drives to drive
    bit: int = -1  # in place of the operator doing what do says
    drive: int = 1


@dataclass
class Pmic:
    """The PMICs to read at each stage of the power sequence: (what, address, register, judge,
    required), the judge taking the register byte and whether the host is on. One that does not
    answer fails the stage when required, and is reported otherwise. Then their readings, the
    telemetry, a Gauge each."""

    bus: str
    need: str  # what must be so for the MCU to reach them
    reads: list
    telemetry: list = field(default_factory=list)


@dataclass
class Power:
    """The host power sequence from the shell. The reset, the power-good inputs and the handshake
    outputs are read with the host off, on and off again; the sequencer's step log is checked
    against steps, the enables' labels in order; the PMICs are read over pmic; and the operator
    drives the fault at its far side, trip saying where, which must power the host off."""

    name: str
    reset: Pin  # 1 holds the host in reset
    goods: list  # power-good inputs, 1 with the host on
    outs: list  # the handshakes to the host, driven 1 once every rail is up
    steps: list
    fault: Pin
    trip: str  # where to drive the fault's far side, and to what
    also: list = field(default_factory=list)  # read and reported at each stage, not judged
    pmic: Pmic | None = None
    module: str = "wallabmc_power"  # the sequencer's log module
    measure: list = field(default_factory=list)  # (what, where, want) for a meter with the host on


@dataclass
class Scope:
    """The host rails on an oscilloscope through power on, power off and the thermal trip, for the
    timing and voltages the MCU sees only as power goods. The first rail is the reference, on
    channel 1 in every pass and the trigger; the others take the scope's other channels,
    --scope-channels of them in all, a pass at a time. Each pass powers the host on, single shot on
    the reference rising, the operator reading each rail's settled voltage, judged against its
    nominal to within tolerance, and saying whether the rails rose in the sequencer's order, each
    once, with no dip or overshoot; powers off on the reference falling, the operator saying
    whether every rail fell, the reference last, 100 ms after the rest; and powers on again for
    the trip, the operator moving channel 1 to the fault's far side as the trigger, grounding it
    and driving it high, and saying whether the rails on the other channels fell within a few
    milliseconds of the edge. What the operator notes of the timing is kept with the results. It
    starts, as the power check does, only from the host off with the idle pins as they should be,
    read by the board's power check."""

    name: str
    probes: list  # (net, nominal volts, where to probe), the first the reference
    fault: Pin
    trip: str  # the fault's far side, grounded then driven high, and the trip pass's trigger
    order: str  # the rails' order up, as the sequencer enables them, for the question
    module: str = "wallabmc_power"  # the sequencer's log module
    tolerance: float = 0.05  # of the nominal, each way


@dataclass
class CardProbe:
    """A card in a slot behind the BMC's card writer (docs/sd-card.md), probed from the shell, sd probe:
    each time the BMC brings the slot's rails up with the host in reset, reads card detect, turns the
    slot's mux, initialises the card and reads its first sector. Nothing is written. A job takes the
    host power lockout itself, so the rails this run holds are released first."""

    name: str  # the slot, as sd status names it: S2
    times: int = 3


@dataclass
class CardDetect:
    """The card taken out and put back: with it out the job must stop at card detect, and with it back
    the card must initialise again."""

    name: str


@dataclass
class CardWrite:
    """Test data the BMC makes and writes itself with sd fill, the card writer's job without an image,
    and reads back: a megabyte of each of test-sd.py's data patterns, then the image that names
    itself, which test-sd.py --check-card reads in another reader. EVERYTHING ON THE CARD IS
    OVERWRITTEN: the word yes is asked for first, or --overwrite gives it."""

    name: str
    mib: int = 64  # of the image that names itself, as test-sd.py's big


@dataclass
class FlashProbe:
    """The boot flash behind the BMC's flash writer (docs/nor.md), probed from the shell, nor probe: the
    flash's mux turned to the BMC, the ID and the size read, the mux turned back. Nothing is written."""

    name: str  # the part: U19
    answer: str  # what nor probe prints behind "flash: " for the board's part
    times: int = 3


@dataclass
class FlashWrite:
    """Four passes over every sector with nor fill, the flash writer's job with test data the BMC makes
    itself, each read back by the BMC: 00; data of its own in every page; the same again, when nothing must have to
    be written; ff, which leaves the flash blank. THE WHOLE FLASH IS OVERWRITTEN: the word yes is asked
    for first, or --overwrite gives it. One probe goes before the first pass, and no other part than
    the board's is written."""

    name: str
    answer: str  # as FlashProbe's
    mib: int = 16  # the flash's size


def button(label, looks):
    """A button for a prompt: its label, and how it looks when that is known, B2 (the black RESET
    button)."""
    return f"{label} ({looks})" if looks else label


def tmp117_id(data):
    """The DEVICE_ID register: 0x117 in the low 12 bits, the revision above."""
    return "0x117" if len(data) == 2 and (data[0] << 8 | data[1]) & 0xFFF == 0x117 else None


def tmp117_temp(data):
    """The temperature register, 7.8125 m°C a count, between 0 and 70 °C on a bench."""
    if len(data) != 2:
        return None
    raw = data[0] << 8 | data[1]
    celsius = (raw - 0x10000 if raw & 0x8000 else raw) * 0.0078125
    return f"{celsius:.1f} C" if 0 <= celsius <= 70 else None


def readable(data):
    return " ".join(f"{b:02x}" for b in data) if data else None


def eeprom_holds(head):
    """What an EEPROM holds at its start, in words."""
    if head == b"\xff" * len(head):
        return f"is blank (ff) in its first {len(head)} bytes: the write check is what shows data coming back"
    if head.startswith(b"TlvInfo\0"):
        return f"begins with a TlvInfo header (version {head[8]}, length {int.from_bytes(head[9:11], 'big')})"
    return (f"holds other data: {len(head) - head.count(0xff)} of its first {len(head)} bytes are not ff, and it "
            f"begins {head[:8].hex(' ')}")


def eeprom_marked(data):
    """Is data the write check's marker, or what a write of it that was cut off leaves."""
    return data != EEPROM_BLANK and all(byte in (0xff, mark) for byte, mark in zip(data, EEPROM_MARK))


# The PMICs on the Atlantis I2C5. Each judge takes a register byte and whether the host is on, and
# says whether it is as it should be, and what it says.


def mpm54304_vendor(data):
    """Register 0x13: the vendor ID 1000 in the top nibble, the MTP page below."""
    return f"vendor ID 1000, MTP page {data[0] & 7}" if len(data) == 1 and data[0] >> 4 == 0x8 else None


def mpm54304_mtp(data):
    """Register 0x0F, the MTP configure code: 0x01 is the -0001 part, outputs set by dividers."""
    return "0x01, the -0001 part" if data == b"\x01" else None


def mpm54304_status(byte, on):
    """Register 0x12: a power good a buck, live, and the die's thermal bits."""
    good = [f"PG{n}" for n, bit in enumerate((0x80, 0x40, 0x20, 0x10), 1) if byte & bit]
    hot = [what for what, bit in (("die over 120 C", 0x08), ("thermal shutdown", 0x04)) if byte & bit]
    ok = good == (["PG1", "PG2", "PG3", "PG4"] if on else []) and not hot
    return ok, f"status 0x{byte:02x}: " + (", ".join(good) + " good" if good else "no buck good") + "".join(", " + h for h in hot)


def tps62868_status(byte, on=None):
    """STATUS 0x05: fault flags since the last read, which clears them."""
    flags = [what for what, bit in (("thermal warning", 0x10), ("hiccup", 0x08), ("input UVLO", 0x01)) if byte & bit]
    return not flags, "flags: " + ", ".join(flags) if flags else "no fault flags"


def tps546_status(byte, on=None):
    """STATUS_BYTE 0x78 of a TPS546E25, PMBus: OFF (0x40) while it is not regulating, judged
    against the host being on when on is given; the fault bits, which latch until CLEAR_FAULTS,
    fail it. NONE OF THE ABOVE (0x01) says STATUS_WORD's high byte has more, power good among
    it, so it is reported and not judged."""
    flags = [what for what, bit in (("VOUT overvoltage", 0x20), ("IOUT overcurrent", 0x10), ("VIN undervoltage", 0x08),
                                    ("temperature", 0x04), ("communication fault", 0x02)) if byte & bit]
    off = bool(byte & 0x40)
    said = ["off" if off else "regulating"] + flags + [what for what, bit in (("busy", 0x80), ("more in STATUS_WORD", 0x01))
                                                         if byte & bit]
    return not flags and (on is None or off != on), f"STATUS_BYTE 0x{byte:02x}: " + ", ".join(said)


def tps546_secondary(byte, on=None):
    """A stacked secondary's STATUS_BYTE: its faults judged, not OFF, which the datasheet does not
    say a secondary keeps."""
    return tps546_status(byte)


class Wrong(str):
    """What a probe check says when the register is readable but not as it should be."""


def judged(judge, on=False):
    """A probe check from a judge of one register byte: its text when it passes, the text as a
    Wrong when not."""
    def check(data):
        if len(data) != 1:
            return None
        ok, text = judge(data[0], on)
        return text if ok else Wrong(text)
    return check

# The PMICs' identities and set-up, read once with the host off in the i2c group, and their readings,
# in the power group beside the status registers. Every read here is of a register that reading leaves
# alone: the TPS62868s' STATUS, cleared by a read, is the status check's, and their CONTROL register
# is write-only, so neither is read here. The TPS546E25 datasheet is SLVSHH4A, the TPS62868x's SLVSFS3B
# and the MPM54304's Rev. 1.0.


def smbus_block(data, count):
    """An SMBus block read's bytes, read as count + 1 bytes: the count the device sends first, then
    the bytes, or None when the count is not count."""
    return data[1:1 + count] if len(data) > count and data[0] == count else None


def linear11(data):
    """A PMBus LINEAR11 word, low byte first: a 5-bit exponent over an 11-bit mantissa, both two's
    complement."""
    if len(data) != 2:
        return None
    word = data[0] | data[1] << 8
    exp, man = word >> 11, word & 0x7FF
    return (man - 0x800 if man & 0x400 else man) * 2.0 ** (exp - 32 if exp & 0x10 else exp)


def tps546_vout(data):
    """A TPS546E25 output voltage word: ULINEAR16 at VOUT_MODE's fixed exponent of -9, bits 12:0."""
    return (data[0] | data[1] << 8 & 0x1F00) / 512 if len(data) == 2 else None


def tps546_device_id(data):
    """IC_DEVICE_ID 0xAD, a 6-byte block: "TI", then the part number's six digits as hex, 54 6E 25,
    then an extension. The datasheet's own default, 5449546E2500h, is printed in the other order to its
    block convention, so the reversed bytes are taken too, and said."""
    got = smbus_block(data, 6)
    if got is None:
        return None
    for order, b in (("", got), (", sent the other way round", got[::-1])):
        if b[:2] == b"TI" and b[2:5] == b"\x54\x6e\x25":
            return f"TI TPS546E25, extension 0x{b[5]:02x}{order}"
    return Wrong(f"IC_DEVICE_ID {got.hex(' ')}, not TI 54 6E 25")


def tps546_mfr_id(data):
    """MFR_ID 0x99, a 2-byte block: "TI"."""
    got = smbus_block(data, 2)
    return "TI" if got == b"TI" else (Wrong(f"MFR_ID {got.hex(' ')}") if got else None)


def tps546_device_rev(data):
    """IC_DEVICE_REV 0xAE, a 1-byte block: the power stage's version in bits 6:4, the device's
    revision below."""
    got = smbus_block(data, 1)
    return f"device revision {got[0] & 0xF}, power stage version {got[0] >> 4 & 7}" if got else None


def pmbus_revision(data):
    """PMBUS_REVISION 0x98: 0x55, PMBus 1.5 parts I and II."""
    if len(data) != 1:
        return None
    return "PMBus 1.5" if data[0] == 0x55 else Wrong(f"PMBUS_REVISION 0x{data[0]:02x}, not 0x55 (1.5)")


def tps546_vout_mode(data):
    """VOUT_MODE 0x20, fixed at 0x97: relative, linear, exponent -9, which the voltage words are
    decoded with."""
    if len(data) != 1:
        return None
    return ("0x97: LINEAR16, exponent -9" if data[0] == 0x97
            else Wrong(f"VOUT_MODE 0x{data[0]:02x}, not 0x97: the voltages read here are decoded at exponent -9"))


def tps546_phase(position):
    """PHASE 0x04: the device's stack position in bits 1:0, 0 the primary, from the MSEL1 strap."""
    def check(data):
        if len(data) != 1:
            return None
        said = f"stack position {data[0] & 3}" + (" (the primary)" if data[0] & 3 == 0 else "")
        return said if data[0] & 3 == position else Wrong(f"{said}, not {position}")
    return check


def tps546_stack(position):
    """STACK_CONFIG 0xD6: the stack's size and this device's position, from the straps, for a pair.
    The datasheet's figure puts STACK_NUMBER (01b, two devices) in bits 3:2 and the position in 1:0
    and its table the other way round, so either is taken; the pin-strapped copy is in bits 7:4."""
    want = {(position << 2) | 1, (1 << 2) | position}
    def check(data):
        if len(data) != 1:
            return None
        said = f"0x{data[0]:02x}"
        return (f"{said}: a two-device stack" if data[0] & 0xF in want
                else Wrong(f"{said}: not a two-device stack with this device at position {position}"))
    return check


def mpm54304_enables(data):
    """Register 0x0C: EN1 to EN4 in bits 7:4, each buck's enable beside the EN pin's."""
    if len(data) != 1:
        return None
    off = [f"buck {n}" for n, bit in enumerate((0x80, 0x40, 0x20, 0x10), 1) if not data[0] & bit]
    return "all four bucks enabled" if not off else Wrong(f"0x{data[0]:02x}: {', '.join(off)} disabled in the register")


def mpm54304_freq(data):
    """Register 0x0D: the bucks' switching frequency in bits 7:6, and the I2C address bits below."""
    if len(data) != 1:
        return None
    return f"{(533, 800, 1060, 1600)[data[0] >> 6]} kHz, address bits A5:A1 {data[0] & 0x1F:05b}"


def mpm54304_gpio(data):
    """Register 0x0E: the GPIO pin's function in bits 7:6, 01 power good, which MPM54304_GPIO is
    read as by the power sequencer."""
    if len(data) != 1:
        return None
    use = ("an address pin", "power good", "a GPIO output", "SYNCOUT")[data[0] >> 6]
    return (f"GPIO is {use}" if data[0] >> 6 == 1
            else Wrong(f"GPIO is {use}, not power good: the sequencer's MPM54304_GPIO power good cannot work"))


def mpm54304_mtp_rev(data):
    """Register 0x10, the MTP revision the factory or the customer stored."""
    return f"MTP revision 0x{data[0]:02x}" if len(data) == 1 else None


def mpm54304_limit(buck):
    """Register 0x01, 0x04, 0x07 or 0x0A: the buck's forced PWM (bit 6) and valley current limit
    (bits 5:4); 4.2 A and 5 A are not there for bucks 3 and 4."""
    def check(data):
        if len(data) != 1:
            return None
        code = data[0] >> 4 & 3
        said = f"{('2', '3', '4.2', '5')[code]} A valley limit, {'forced PWM' if data[0] & 0x40 else 'auto PFM/PWM'}"
        return Wrong(f"{said}: not a valid limit for buck {buck}") if buck > 2 and code > 1 else said
    return check


def mpm54304_ref(ratio):
    """Register 0x02, 0x05, 0x08 or 0x0B: the buck's reference, 550 mV and 10 mV a step in bits
    6:0, and in bit 7 whether FB is divided by 3 first. The -0001 part sets each output by its
    external divider against FB at 0.6 V, so 0.600 V and FB direct are wanted; ratio is the
    divider's, 1 + top / bottom, which gives the output."""
    def check(data):
        if len(data) != 1:
            return None
        ref = 0.55 + (data[0] & 0x7F) * 0.01
        fb = ref * (3 if data[0] & 0x80 else 1)
        said = f"reference {ref:.3f} V{', FB divided' if data[0] & 0x80 else ''}, {fb * ratio:.3f} V out through the divider"
        return said if data[0] == 0x05 else Wrong(f"{said}: not 0.600 V on FB, the -0001 part's")
    return check


def tps62868_vout(factor):
    """VOUT register 1 or 2: the voltage factor (1 for the x1A part, 2 for x2A) times 400 mV and 5 mV a
    step."""
    return lambda data: factor * (0.4 + 0.005 * data[0]) if len(data) == 1 else None


@dataclass
class Gauge:
    """A PMIC's reading over the bus in the power group, decoded to a number of unit and judged
    against a range with the host on and with it off; a range of None reports the reading without
    judging it. A device that does not answer fails when required. soft maps a stage to why a reading
    outside its range is reported there without failing, for what the datasheet leaves open."""

    what: str
    addr: int
    reg: str
    count: int
    decode: object  # bytes -> float or None
    unit: str
    on: tuple | None = None  # (low, high) with the host on
    off: tuple | None = None  # (low, high) with it off
    stages: tuple = ("on", "off")  # the stages it is read in: the TPS62868s answer only enabled
    required: bool = False
    soft: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# The BMC shell, over its websocket or over the console UART


def os_error_text(e):
    """What an OSError or a termios.error says, without the number."""
    return getattr(e, "strerror", None) or (e.args[1] if len(e.args) > 1 else str(e))


def bmc_url(arg, insecure):
    """The BMC argument split into its parts, or a ValueError saying what is wrong with it.
    http:// is refused unless insecure, as it sends the admin password in the clear. An address
    with no scheme and no port takes the scheme that probe_scheme() finds."""
    try:
        u = urlsplit(arg if "://" in arg else f"https://{arg}")
        if u.scheme not in ("http", "https") or not u.hostname or u.port == 0:
            raise ValueError
    except ValueError:
        raise ValueError(f"bad BMC {arg!r}, want address, https://address or http://address; a console is --tty") from None
    if "://" not in arg and u.port is None:
        u = urlsplit(f"{probe_scheme(u.hostname, insecure)}://{arg}")
    if u.scheme == "http" and not insecure:
        raise ValueError(f"{arg!r}: http:// sends the admin password in the clear: "
                         "give --insecure if that is meant")
    if u.path.strip("/") or u.query or u.fragment:
        raise ValueError(f"{arg!r}: the BMC takes no path")
    return u


def one_address(url):
    """url with its host's name looked up once, for its IPv4 address as test-sd.py takes it: every BMC of a
    bench may answer to one name, and an image must go where the shell is and where the image before
    went. An address stays as it is, and so does an https name, which the certificate is checked
    against. An OSError for a name that gives no address."""
    if url.scheme != "http" or ":" in url.hostname:  # an https name, or an IPv6 address
        return url
    addr = socket.gethostbyname(url.hostname)  # an IPv4 address comes back as it is
    return url._replace(netloc=addr if url.port is None else f"{addr}:{url.port}")


class WsLink:
    """The shell's websocket, /console/bmc. The log backend shares it, sending each log line as a
    frame of its own, which recv() drops."""

    def __init__(self, url, password, insecure):
        self.name = url.netloc
        self.url = f"{'ws' if url.scheme == 'http' else 'wss'}://{url.netloc}/console/bmc"
        self.password = password
        self.logs = []
        self.ssl = None
        if url.scheme == "https":
            self.ssl = ssl.create_default_context()
            if insecure:
                self.ssl.check_hostname = False
                self.ssl.verify_mode = ssl.CERT_NONE
        self.ws = None

    async def open(self):
        try:
            import websockets
            import websockets.exceptions
        except ImportError:
            raise CheckError("the websockets package is needed over the network; the console UART needs none") from None
        self.closed = websockets.exceptions.ConnectionClosed
        try:
            self.ws = await websockets.connect(self.url, ssl=self.ssl, ping_interval=None, close_timeout=2)
        except Exception as e:  # refused, unreachable, a bad handshake
            raise CheckError(f"{self.url}: {e}") from None
        await self.ws.send(f"Auth:admin_{self.password}")  # the prompt follows, or a close for a wrong password

    async def send(self, text):
        try:
            await self.ws.send(text)
        except self.closed:
            raise CheckError("the BMC closed the shell") from None  # reset, say: a CheckError as recv() gives

    async def recv(self, timeout):
        try:
            frame = await asyncio.wait_for(self.ws.recv(), timeout)
        except self.closed:
            raise CheckError("the BMC closed the shell: wrong password, or the shell is taken") from None
        frame = frame.decode(errors="replace") if isinstance(frame, bytes) else frame
        clean = ANSI.sub("", frame)
        if LOGLINE.match(clean):
            self.logs.append(clean.rstrip())
            return ""
        return frame

    async def close(self):
        if self.ws is not None:
            await self.ws.close()
            self.ws = None


class TtyLink:
    """The BMC's console UART as a tty, raw at the console's baud rate, 115200 8N1 on every board."""

    def __init__(self, dev, baud):
        self.name = dev
        self.dev = dev
        self.baud = baud
        self.fd = None
        self.saved = None  # the tty's settings from before, put back on close
        self.queue = asyncio.Queue()
        self.logs = []

    async def open(self):
        speed = getattr(termios, f"B{self.baud}", None)
        if speed is None:
            raise CheckError(f"{self.baud} baud is not a rate the tty takes")
        self.queue = asyncio.Queue()  # nothing left over from a tty that went away
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")  # a read may split a character
        try:
            self.fd = os.open(self.dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            self.saved = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
            attrs = termios.tcgetattr(self.fd)
            attrs[2] = (attrs[2] & ~(termios.CRTSCTS | termios.CSTOPB)) | termios.CLOCAL | termios.CREAD
            attrs[4] = attrs[5] = speed
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
        except (OSError, termios.error) as e:
            if self.fd is not None:
                self.restore()
                os.close(self.fd)
                self.fd = None
            raise CheckError(os_error_text(e)) from None
        asyncio.get_running_loop().add_reader(self.fd, self._readable)
        await self.send("\x03")  # Ctrl-C: the shell drops whatever was half typed on the console

    def _readable(self):
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return
        except OSError as e:
            data = e
        if not data or isinstance(data, Exception):
            # Hung up: the descriptor stays readable, so the reader goes before the one error is queued
            asyncio.get_running_loop().remove_reader(self.fd)
            self.queue.put_nowait(data if data else OSError("the tty closed"))
            return
        self.queue.put_nowait(data)

    async def send(self, text):
        data = text.encode()
        while data:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                await asyncio.sleep(0.01)
            except OSError as e:  # the tty gone: a CheckError, as recv() gives, for reopen()
                raise CheckError(os_error_text(e)) from None

    async def recv(self, timeout):
        data = await asyncio.wait_for(self.queue.get(), timeout)
        if isinstance(data, Exception):
            raise CheckError(str(data))
        return self.decoder.decode(data)

    def restore(self):
        """The tty's own settings back, for the next to use it; nothing to do when they are gone."""
        if self.saved is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSANOW, self.saved)
            except (OSError, termios.error):
                pass

    async def close(self):
        if self.fd is not None:
            asyncio.get_running_loop().remove_reader(self.fd)
            self.restore()
            os.close(self.fd)
            self.fd = None


class Shell:
    """The BMC shell on a link: run() sends a line and returns what it printed."""

    def __init__(self, link):
        self.link = link
        self.uuid = ""  # the BMC's own, once vpd show has given it: reopen() takes no other BMC's shell

    async def __aenter__(self):
        try:
            await self.open()
        except BaseException:
            await self.link.close()  # no __aexit__ after this; the tty goes back as it was
            raise
        return self

    async def __aexit__(self, *exc):
        await self.link.close()

    async def open(self):
        await self.link.open()
        # Opening the link brings a prompt by itself, the websocket's on the auth and the
        # console's on the Ctrl-C. Take it as it comes rather than ask for another, which would
        # arrive later, between a command and its answer; ask only when none comes, and then
        # let the line go quiet, so that nothing is pending when the first command goes.
        try:
            await self.run(None, timeout=3)
        except CheckError:
            await self.run("")
        await self.drain()

    async def reopen(self, timeout):
        """Open the link again after the BMC was reset or lost power: close what is left of it,
        then try until the shell answers, or until timeout seconds have passed, when a LinkLost
        says what the last try said. A LinkLost at once when the shell that answers gives another
        UUID than vpd show gave at the start: a tty's name is given out again, to another adapter
        as much as to the one that went."""
        try:
            await self.link.close()
        except Exception:
            pass
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                await self.open()
                vpd = await self.run("vpd show") if self.uuid else []  # no prompt back is no shell yet,
                if self.uuid and not any(re.match(r"BMC UUID: \S", line) for line in vpd):  # nor an answer with no UUID
                    raise CheckError(f"'vpd show' gave no UUID: {' / '.join(vpd) or 'nothing'}")
                break
            except Exception as e:  # the link's own errors as much as a CheckError
                last = e
                try:
                    await self.link.close()
                except Exception:
                    pass
            if loop.time() >= deadline:
                raise LinkLost(f"no shell back within {timeout:g} s: {last}")
            await asyncio.sleep(1)
        if self.uuid and f"BMC UUID: {self.uuid}" not in vpd:
            raise LinkLost(f"the shell that came back is not that of the BMC with UUID {self.uuid}: "
                           f"vpd show there says {' / '.join(vpd) or 'nothing'}")

    async def run(self, cmd, timeout=CMD_TIMEOUT, meanwhile=None, ready=None, flush=True):
        """Send cmd and return its output lines: without the echo, the prompt, the log lines that
        share the channel, and the escape sequences. None sends nothing and waits for a prompt.
        flush False leaves out the wait for the shell to go quiet first, for a caller that has had
        it already and times the command.
        meanwhile is awaited once the command has gone, before its answer is read: what the far
        end does while the command runs; with ready, a pattern, once the command has printed a line
        that matches it, and not at all if it never does."""
        if cmd is not None:
            if flush:
                await self.flush()
            await self.link.send(cmd + "\n")
        if meanwhile is not None and ready is None:
            await meanwhile
            meanwhile = None
        text = ""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while True:
                try:
                    text += await self.link.recv(deadline - loop.time())
                except asyncio.TimeoutError:
                    tail = ANSI.sub("", text)[-120:]
                    raise CheckError(f"{cmd!r}: no prompt back within {timeout} s: {tail!r}") from None
                clean = ANSI.sub("", text).replace("\x07", "")
                if meanwhile is not None and re.search(ready, clean, re.M):
                    await meanwhile
                    meanwhile = None
                m = PROMPT.search(clean)
                if m and (not cmd or cmd in clean[:m.start()]):  # before the echo it is one reprinted after a log line
                    break
        finally:
            if meanwhile is not None:
                meanwhile.close()  # never started: the command did not get that far
        lines = []
        for line in clean[:m.start()].replace("\r", "").split("\n"):
            # A prompt at the start of a line is one the shell reprinted after a log line, with the
            # command being typed after it; the echo is the first line, ending with the command
            reprinted = PROMPT_LINE.match(line)
            line = line[reprinted.end():].rstrip() if reprinted else line.rstrip()
            if not line:
                continue
            if LOGLINE.match(line):
                self.link.logs.append(line)
                continue
            if cmd and (reprinted or not lines) and line.endswith(cmd):
                continue
            lines.append(line)
        return lines

    async def typed(self, cmd, timeout=CMD_TIMEOUT):
        """Run a line of which no character may be lost or added, a write's offset among them, and
        return its output lines as run() does. A Ctrl-C goes first: the shell drops whatever stands
        on its line, and prompts. The line goes without its Enter, and the Enter only once the
        shell has sent, since its last prompt, the line's characters and nothing else, colours
        aside, and gone quiet: the console UART throws away what comes while its receive ring is
        full, and an offset less a digit is another offset. A log line erases what is typed, and
        the shell types it again behind a new prompt, which reads the same. A line not shown so
        within ECHO_TIMEOUT is dropped with Ctrl-C, and a CheckError says that it was not run; so
        is a line that anything else meets before its answer, the operator's Ctrl-C among it, so
        that nothing sent next is appended to it. Where the shell does not show the line dropped,
        the next key there must be Ctrl-C, not Enter: a LinkLost, which ends the run."""
        loop = asyncio.get_running_loop()
        text = ""

        def since():
            """What the shell has sent since its last prompt, colours aside; None before a prompt."""
            plain = SGR.sub("", text)
            ends = [m.end() for m in PROMPTED.finditer(plain)]
            return plain[ends[-1]:] if ends else None

        async def shows(keys, want):
            """Send keys, then read until the shell has sent want since its last prompt and nothing
            more comes for 50 ms, which a character doubled at the end would; False when not."""
            nonlocal text
            await self.link.send(keys)
            deadline = loop.time() + ECHO_TIMEOUT
            while loop.time() < deadline:
                there = since() == want
                try:
                    text += await self.link.recv(0.05 if there else deadline - loop.time())
                except asyncio.TimeoutError:
                    return there
            return False

        await self.flush()
        if not await shows("\x03", ""):
            raise CheckError(f"{cmd!r} was not run: no prompt on Ctrl-C: {ANSI.sub('', text)[-80:]!r}")
        try:
            if not await shows(cmd, cmd):
                raise CheckError(f"{cmd!r} was not run: typed, the shell showed {since()!r} for it")
            await self.link.send("\n")
            deadline = loop.time() + timeout
            while True:
                # The line as the shell ran it has a line end behind it: a prompt before that is a log line's
                clean = ANSI.sub("", text).replace("\x07", "").replace("\r", "")
                ran, m = clean.rfind(cmd + "\n"), PROMPT.search(clean)
                if ran >= 0 and m:
                    break
                try:
                    text += await self.link.recv(deadline - loop.time())
                except asyncio.TimeoutError:
                    raise CheckError(f"{cmd!r}: no prompt back within {timeout} s: {clean[-120:]!r}") from None
        except BaseException as e:
            # The line stands typed, or a part of it, or was entered and has no answer: dropped, so that
            # nothing sent next is appended to it. Behind a line that ran, Ctrl-C only brings a prompt.
            # Only a prompt read from here on shows it: what had arrived before counts for nothing
            text = ""
            try:
                dropped = await shows("\x03", "")
            except CheckError:
                dropped = False
            if not dropped:
                said = str(e) if isinstance(e, CheckError) else f"{cmd!r} was cut short"
                raise LinkLost(f"{said}, and no prompt on Ctrl-C: a line may be left typed in the BMC's shell, where the "
                               "first key must be Ctrl-C, not Enter") from None
            raise
        lines = []
        for line in clean[ran + len(cmd) + 1:m.start()].split("\n"):
            reprinted = PROMPT_LINE.match(line)  # behind a log line that followed the answer
            line = line[reprinted.end():].rstrip() if reprinted else line.rstrip()
            if LOGLINE.match(line):
                self.link.logs.append(line)
            elif line:
                lines.append(line)
        return lines

    async def drain(self, quiet=0.3):
        """Let what is still arriving go by, until the link has been quiet for a while."""
        while True:
            try:
                await self.link.recv(quiet)
            except asyncio.TimeoutError:
                return

    async def flush(self, quiet=0.02):
        """What the shell said while idle, before a command goes: a log line, and the prompt it
        printed again after it, which would otherwise end the command's answer before the answer
        came, leaving that for the next command. The log lines are kept."""
        text = ""
        while True:
            try:
                text += await self.link.recv(quiet)
            except asyncio.TimeoutError:
                break
        for line in ANSI.sub("", text).replace("\r", "").split("\n"):
            reprinted = PROMPT_LINE.match(line)  # the prompt printed again after a log line, before the next
            line = line[reprinted.end():] if reprinted else line
            if LOGLINE.match(line):
                self.link.logs.append(line.rstrip())

    def take_logs(self):
        """The log lines seen since the last call, in order: the console's inline with the output,
        the websocket's as frames of their own, kept by the link."""
        logs, self.link.logs = self.link.logs, []
        return logs

    async def ok(self, cmd):
        """Run a command that prints nothing on success, and raise what it printed on failure."""
        out = await self.run(cmd)
        if out:
            raise CheckError(f"{cmd}: {' / '.join(out)}")

    async def value(self, cmd):
        """Run a command that prints one line, and return it."""
        out = await self.run(cmd)
        if len(out) != 1:
            raise CheckError(f"{cmd}: {' / '.join(out) if out else 'no answer'}")
        return out[0]

    # The gpio shell: gpio conf <port> <pin> <i|o>[u|d][h|l][0|1], gpio get, gpio set

    async def conf(self, pin, flags):
        await self.ok(f"gpio conf {pin.port} {pin.num} {flags}")

    async def get(self, pin):
        level = await self.value(f"gpio get {pin.port} {pin.num}")
        if level not in ("0", "1"):
            raise CheckError(f"gpio get {pin.port} {pin.num}: {level}")
        return int(level)

    async def set(self, pin, level):
        await self.ok(f"gpio set {pin.port} {pin.num} {level}")

    async def hexdump(self, cmd):
        """Run a command whose output is a shell hexdump, and return the bytes."""
        out = await self.run(cmd)
        data = []
        for line in out:
            m = HEXDUMP.match(line)
            if m:
                data += [int(b, 16) for b in m.group(1).split()]
        if not data:
            raise CheckError(f"{cmd}: {' / '.join(out) if out else 'nothing read'}")
        return bytes(data)

    async def mux(self, name):
        """The mux's chosen route and its holder, from the mux shell listing; None when the build
        has no such mux, or no muxes at all."""
        line = await self.value(f"mux {name}")
        m = re.match(rf"{re.escape(name)}\s+(\S+)\s+of (.*?)(?:, on (?:no route|\S+) for (?P<owner>.*?)|, lines on (?:no route|\S+))?"
                     r"(?P<held>, not routed by hand)?$", line)
        if not m:
            if line.startswith("No mux ") or "command not found" in line:
                return None
            raise CheckError(f"mux {name}: {line}")
        chosen = "" if m.group(1) == "-" else m.group(1)  # "-" is no route chosen, and none to put back
        return chosen, m.group("owner") or ("its holders only" if m.group("held") else None)

    async def route(self, name, route):
        line = await self.value(f"mux {name} {route}")
        if line != f"{name}: {route}":
            raise CheckError(f"mux {name} {route}: {line}")


class FarTty:
    """A tty on this machine at the far end of a console, raw at a baud rate: what arrives is kept
    for read(), and write() sends. Opened for one rate and closed after it, the tty's own settings
    put back for whatever uses it next. A CheckError for a tty that cannot be opened, goes away,
    or a rate termios does not name."""

    def __init__(self, dev, baud):
        self.dev = dev
        self.baud = baud
        self.fd = None
        self.was = None
        self.got = bytearray()
        self.gone = None  # how the tty went, once it has

    async def __aenter__(self):
        speed = getattr(termios, f"B{self.baud}", None)
        if speed is None:
            raise CheckError(f"{self.baud} baud is not a rate the tty takes")
        try:
            self.fd = os.open(self.dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            raise CheckError(f"{self.dev}: {os_error_text(e)}") from None
        try:
            self.was = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
            attrs = termios.tcgetattr(self.fd)
            attrs[2] = (attrs[2] & ~(termios.CRTSCTS | termios.CSTOPB)) | termios.CLOCAL | termios.CREAD
            attrs[4] = attrs[5] = speed
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
        except (OSError, termios.error) as e:
            await self.__aexit__()
            raise CheckError(f"{self.dev}: {os_error_text(e)}") from None
        asyncio.get_running_loop().add_reader(self.fd, self._readable)
        return self

    async def __aexit__(self, *exc):
        loop = asyncio.get_running_loop()
        loop.remove_reader(self.fd)
        if self.was is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSANOW, self.was)
            except (OSError, termios.error):
                pass
        os.close(self.fd)
        self.fd = None

    def _readable(self):
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return
        except OSError as e:  # the tty gone
            data, self.gone = b"", os_error_text(e)
        if not data:  # hung up: the descriptor stays readable
            self.gone = self.gone or "hung up"
            asyncio.get_running_loop().remove_reader(self.fd)
            return
        self.got.extend(data)

    async def write(self, data, deadline):
        """Send data, by the loop time deadline: a CheckError when the tty took only part of it."""
        loop = asyncio.get_running_loop()
        left = data
        while left and loop.time() < deadline:
            try:
                left = left[os.write(self.fd, left):]
            except BlockingIOError:
                await asyncio.sleep(0.01)
            except OSError as e:
                raise CheckError(f"{self.dev}: {os_error_text(e)}") from None
        if left:
            raise CheckError(f"{self.dev} took {len(data) - len(left)} of {len(data)} bytes")

    async def read(self, n, deadline):
        """What has arrived, once n bytes have, or at the loop time deadline: all of it, the
        bytes beyond n included."""
        loop = asyncio.get_running_loop()
        while len(self.got) < n and loop.time() < deadline and not self.gone:
            await asyncio.sleep(0.02)
        if self.gone:
            raise CheckError(f"{self.dev}: {self.gone}")
        return bytes(self.got)


def pyftdi_freezes():
    """A CheckError unless pyftdi's close() takes freeze, which leaves the port as it is: an older
    pyftdi resets the channel as it closes, back to its EEPROM's mode, a UART's, which drives its
    lines."""
    from pyftdi.ftdi import Ftdi
    if "freeze" not in inspect.signature(Ftdi.close).parameters:
        raise CheckError("this pyftdi's close() resets the channel, back to its EEPROM's mode, which drives its "
                         "lines: a pyftdi whose close() takes freeze is needed")


class FtdiPins:
    """A USB bridge channel's lines in pyftdi's bitbang mode, as the tables' one-liners drive them:
    the bits made outputs are driven by write(), and no other, so that a channel's other lines, a
    reset or an eFuse's disable among them, stay inputs; read() is the levels of them all. close()
    leaves every line an input. A CheckError for a channel that cannot be opened, or without the
    pyftdi package."""

    def __init__(self, url, outputs=0):
        try:
            from pyftdi.gpio import GpioAsyncController
        except ImportError:
            raise CheckError("the pyftdi package is needed to drive a USB bridge from here") from None
        pyftdi_freezes()
        self.url = url
        self.gpio = GpioAsyncController()
        try:
            self.gpio.configure(url, direction=outputs)
        except Exception as e:  # no such device, a bad URL, the channel in use
            raise CheckError(f"{url}: {e}") from None

    def outputs(self, mask, outputs):
        """The lines in mask made outputs where outputs has their bit, and inputs where not."""
        try:
            self.gpio.set_direction(mask, outputs)
        except Exception as e:
            raise CheckError(f"{self.url}: {e}") from None

    def write(self, value):
        try:
            self.gpio.write(value)
        except Exception as e:
            raise CheckError(f"{self.url}: {e}") from None

    def read(self):
        """The channel's eight lines as a byte, inputs and outputs alike."""
        try:
            return self.gpio.read(peek=True)
        except Exception as e:
            raise CheckError(f"{self.url}: {e}") from None

    def close(self):
        """Every line an input, and left so: pyftdi's reset of the port on close would put the
        channel back in its EEPROM's mode, a UART's, which drives TXD, RTS# and DTR#, and DTR# of
        the SoC-side bridge's channel A is SYS_RSTN."""
        try:
            self.gpio.set_direction(0xff, 0)
        except Exception:  # the channel gone: nothing is driven from it now
            pass
        self.gpio.close(freeze=True)


def wrong_bytes(got, pattern):
    """How many of got differ from pattern, those beyond its end included."""
    return sum(a != b for a, b in zip(got, pattern)) + max(0, len(got) - len(pattern))


async def tty_loopback(dev, baud, pattern):
    """Send pattern out of a tty on this machine, raw at baud, and read back what comes while it goes:
    (bytes back, bytes wrong), the wrong ones counted against the pattern, and any beyond it. A
    CheckError for a tty that cannot be opened, goes away or does not take the whole pattern, or a
    rate termios does not name: nothing back from such a tty says nothing of the far end."""
    async with FarTty(dev, baud) as far:
        deadline = asyncio.get_running_loop().time() + 2 + 4 * len(pattern) * 10 / baud  # the wire time, four times over
        await far.write(pattern, deadline)
        got = await far.read(len(pattern), deadline)
    return len(got), wrong_bytes(got, pattern)


# ---------------------------------------------------------------------------
# The checks


KITS = {}  # test-sd and test-nor as modules, once loaded


def kit(name):
    """A bring-up test beside this script, test-sd or test-nor, loaded as a module when first needed:
    for its test data, which its own --check-card and reread know, and for its tables from the BMC's
    words to the explanation that its --explain prints."""
    if name not in KITS:
        spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(HERE, name + ".py"))
        KITS[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(KITS[name])
    return KITS[name]


def explained(cmd, words, step=""):
    """What follows the BMC's words in a FAIL line: where they are explained. step is the pass of
    test-nor.py that sends the same data, for a sector that does not read back: only that pass, which
    goes on behind the sector, tells the causes apart."""
    k = kit(f"test-{cmd}")
    word = words.split(", after ")[0]
    if step and word in getattr(k, "REFUSALS", ()):
        return (f" (the test {step} of scripts/bringup/test-nor.py goes on behind such a sector and says whether "
                'it is the cells, the signals or write protection: docs/nor-slt.md, "When a test fails")')
    key = {**k.TURNED_DOWN, **k.ERRORS}.get(word)
    return f" (scripts/bringup/test-{cmd}.py --explain {key})" if key else f' (docs/{cmd}-slt.md, "When a test fails")'


# The question a writer's first job of a run waits for, and what a no to it leaves the rest of its group
# as. "Those answers" are the ones to "Questions to ask first" in docs/sd-slt.md and docs/nor-slt.md,
# which each check's heading names: a board's first probe needs them
MAY = {"sd": ("May the BMC power slot {name} and probe the card in it: a card is in, and those answers allow it?",
              "not until a card is in slot {name} and those answers allow a job"),
       "nor": ("May the BMC take the boot flash: those answers allow it, and no SoC has run since the board got "
               "its power?", "not until those answers allow a job, and the board's power was cycled if a SoC "
               "has run")}


class Tester:
    def __init__(self, shell, report, ask, far_ttys=None, ftdis=None, far_i2c=None, ask_line=None,
                 scope_channels=SCOPE_CHANNELS, overwrite=(), hse_wait=None):
        self.sh = shell
        self.report = report
        self.ask = ask  # async (text, question, word) -> "y", "n" or "s" to skip; None when running --batch
        self.ask_line = ask_line  # async (prompt) -> what the operator typed; None when running --batch
        self.scope_channels = scope_channels
        self.far_ttys = far_ttys or {}  # "route/console" -> the tty on this machine at that route's far end
        self.ftdis = ftdis or {}  # a USB bridge channel's name, as the tables have it -> its pyftdi URL
        self.far_i2c = far_i2c or {}  # an I2C bus's label -> the pyftdi URL of a master at its far end
        self.rails_up = None  # the rail the power sequence is held up to, with the host off
        # A hold or a release went out without an answer seen: release again. True until start() has
        # released what a run that was killed left behind
        self.hold_sent = True
        self.eeprom_bad = set()  # the EEPROMs whose read check did not pass in this run: nothing is written to them
        self.overwrite = set(overwrite)  # the groups --overwrite named: nothing is asked for them
        self.may = set()  # the groups whose jobs the operator has allowed in this run
        self.off = {}  # group -> why the rest of its checks are skipped in this run
        self.unfit = {}  # group -> why its check that writes is not run: this run's probe check did not pass
        self.down = False  # fill() has lost the shell: it waits for the shell to come back, or gave up
        self.hse_ppm = None  # HSE's error in ppm, once the hse check has measured it closely enough in this run
        self.hse_measured = False  # whether the hse check measured it at all
        self.hse_within = 0.0  # the +/- ppm of hse_ppm
        self.hse_wait = hse_wait  # s the hse check waits, from --hse-minutes; None for as long as HSE_TARGET needs

    async def start(self):
        """Rails a run that was killed left held, released before the idle readings, which the host
        reads as off through: the usual answer is that none are. A hold typed in the shell goes
        too: the bench is this run's."""
        try:
            await self.sh.ok("power release")
        except LinkLost:
            raise
        except CheckError as e:
            if "no rails are held" not in str(e) and "command not found" not in str(e):
                self.report("FAIL", "power", "rails", f"left held: {e}: `power off` in the BMC's shell")
                return
        else:
            self.report("INFO", "power", "rails", "were held, by a run that did not finish: released")
        self.hold_sent = False

    async def hold(self, rail):
        """The power sequence held up to rail, the host in reset, for a check that needs a rail up
        with the host off: False, with a FAIL result, when the build cannot. The host is off, as
        run_checks() has seen."""
        if self.rails_up == rail:
            return True
        await self.release()
        # Recorded first: a reply lost, or Ctrl-C, leaves the hold for the end to release
        self.hold_sent = True
        try:
            await self.sh.ok(f"power hold {rail}")
        except CheckError as e:
            self.report("FAIL", "power", "rails", f"not held up to {rail}: {e}")
            return False
        self.rails_up = rail
        self.report("INFO", "power", "rails", f"held up to {rail}, the host in reset")
        return True

    async def release(self):
        """The rails held, taken down again: before a power on, a reset, and at the end."""
        if self.rails_up is None and not self.hold_sent:
            return
        self.rails_up = None
        try:
            await self.sh.ok("power release")
        except LinkLost:
            raise
        except CheckError as e:
            # Nothing was held, or this build has no hold: released all the same
            if "no rails are held" not in str(e) and "command not found" not in str(e):
                self.report("FAIL", "power", "rails", f"not released: {e}: if the reply was lost, type "
                            "`power release` in the BMC's shell; if the rails would not go down, `power off`")
                return
        self.hold_sent = False

    async def tidy(self, kind, what, doing, coro):
        """A restore at the end of a check: a FAIL result when the shell refuses it, so that the
        check's own error, if one got here, is not replaced. A lost link is raised as ever."""
        try:
            await coro
        except LinkLost:
            raise
        except CheckError as e:
            self.report("FAIL", kind, what, f"{doing}: {e}")

    def unattended(self, check):
        """Whether a check that is otherwise all hands runs with nobody at the bench: its far end
        is a device on this machine, named on the command line, and so is taken as set up."""
        if isinstance(check, (UartPath, UartFar)):
            return f"{check.route}/{check.console}" in self.far_ttys
        if isinstance(check, External):
            return check.channel in self.ftdis
        return False

    async def hands(self, kind, what, text):
        """Ask the operator to do something; a SKIP result when they, or --batch, decline: the
        operator's s says nothing of why, --batch is nobody at the bench."""
        if self.ask is None:
            self.report("SKIP", kind, what, "needs hands")
            return False
        if await self.ask(text) != "y":
            self.report("SKIP", kind, what, "")
            return False
        return True

    async def seen(self, kind, what, question):
        """Ask the operator whether something is so: True or False, or None with a SKIP result when
        they, or --batch, decline."""
        answer = "s" if self.ask is None else await self.ask(question, question=True)
        if answer == "s":
            self.report("SKIP", kind, what, "needs hands" if self.ask is None else "")
            return None
        return answer == "y"

    async def read(self, c):
        await self.sh.conf(c.pin, "i" + c.flags)
        if c.hold and self.ask is not None:
            if not await self.hands("read", c.pin.name, f"Leave {button(c.hold, c.looks)} released, then press Enter"):
                return
        await self.read_level(c, c.expect, f" while {c.hold} is released" if c.hold else "")
        if c.hold:
            # The buttons are the BMC's reset button: held ten seconds, src/button.c clears the
            # settings and reboots, which the heading says, the read taking well under that
            if not await self.hands("read", f"{c.pin.name} with {c.hold} held",
                                    f"Hold {button(c.hold, c.looks)} and press Enter, then let it go"):
                return
            await self.read_level(c, c.held, f" while {c.hold} is held")

    async def read_level(self, c, expect, when):
        """Read the pin and judge it against expect, or report it when there is none."""
        level = await self.sh.get(c.pin)
        if expect is None:
            self.report("INFO", "read", c.pin.name, f"reads {level}{when}")
        elif level == expect:
            self.report("PASS", "read", c.pin.name, f"reads {level}{when}")
        else:
            self.report("FAIL", "read", c.pin.name, f"reads {level}{when}, expected {expect}")

    async def sensor(self, c):
        line = await self.sh.value("sensors show")
        m = SENSOR.match(line)
        if m is None:
            raise CheckError(f"sensors show: {line}")
        value = float(m.group(2))
        if c.low <= value <= c.high:
            self.report("PASS", "sensor", c.name, f"reads {value:g} C, between {c.low:g} and {c.high:g}")
        else:
            self.report("FAIL", "sensor", c.name, f"reads {value:g} C, outside {c.low:g} to {c.high:g}")

    async def uptime_read(self):
        """The BMC's uptime against this computer's clock: of HSE_READS reads, the one with the
        quickest round trip, as (uptime in s, this computer's time at the middle of the read, the
        round trip in s)."""
        best = None
        for _ in range(HSE_READS):
            await self.sh.flush()  # its 20 ms of quiet outside the time: the round trip is the command's
            before = time.monotonic()
            up = await self.uptime(flush=False)
            after = time.monotonic()
            if best is None or after - before < best[2]:
                best = (up, (before + after) / 2, after - before)
        return best

    async def hse(self, c):
        """The uptime read twice, minutes apart, against this computer's clock, which NTP disciplines:
        the uptime's drift is HSE's error. The uptime was read at some instant within the read's round
        trip, and is in whole ms, so each end is known to half its round trip and 1 ms."""
        up0, t0, trip0 = await self.uptime_read()
        wait = round(self.hse_wait or min(max((trip0 + 0.002) / (HSE_TARGET * 1e-6), HSE_WAIT[0]), HSE_WAIT[1]))
        print(f"  .. measuring {c.name} against this computer's clock: {wait} s", flush=True)
        done, last = 0, up0
        while done < wait:
            step = min(HSE_POLL, wait - done)
            await asyncio.sleep(step)
            done += step
            up = await self.uptime()
            if up <= last:
                raise CheckError(f"the BMC's uptime went from {last:.3f} s to {up:.3f} s: it reset during the measurement")
            last = up
            if wait > 600 and done % 600 == 0 and done < wait:
                print(f"  .. {done // 60} of {wait // 60} minutes", flush=True)
        up1, t1, trip1 = await self.uptime_read()
        took = t1 - t0
        if up1 <= up0:
            raise CheckError(f"the BMC's uptime went from {up0:.3f} s to {up1:.3f} s: it reset during the measurement")
        ppm = ((up1 - up0) / took - 1) * 1e6
        within = ((trip0 + trip1) / 2 + 0.002) / took * 1e6
        ntp = await asyncio.to_thread(ntp_said)
        said = (f"runs {ppm_num(abs(ppm))} +/- {ppm_num(within)} ppm {'slow' if ppm < 0 else 'fast'}, measured over a "
                f"{took:.0f} second interval against this computer's clock. {ntp}")
        slow = (". The reads are quicker on the console, with --tty"
                if min(trip0, trip1) > 0.01 and not isinstance(self.sh.link, TtyLink) else "")
        self.hse_measured = True
        if within <= c.ppm:  # known well enough to take out of what is measured against it
            self.hse_ppm, self.hse_within = ppm, within
        # Judged only where the uncertainty cannot change the verdict, either way
        if abs(ppm) - within > c.ppm:
            self.report("FAIL", "clock", c.name, f"{said}Outside the {c.ppm:g} ppm limit: check the crystal or its "
                        "load capacitors. This clock runs Zephyr's time systems")
        elif abs(ppm) + within <= c.ppm:
            self.report("PASS", "clock", c.name, f"{said}Within the {c.ppm:g} ppm limit")
        elif within > c.ppm:
            self.report("SKIP", "clock", c.name, f"{said}Too uncertain to judge against the {c.ppm:g} ppm limit{slow}")
        else:
            self.report("SKIP", "clock", c.name, f"{said}Too near the {c.ppm:g} ppm limit to judge{slow}")

    async def lse(self, c):
        """Start the crystal and measure it, each reported on its own, with the RTC's clock."""
        cmd = f"clock lse {c.drive} {c.timeout}"
        out = await self.sh.run(cmd, timeout=CMD_TIMEOUT + c.timeout / 1000)
        rtc = next((m.group(1) for line in out for m in [LSE_RTC.match(line)] if m), None)
        started = next((m for line in out for m in [LSE_STARTED.match(line)] if m), None)
        stuck = next((m for line in out for m in [LSE_STUCK.match(line)] if m), None)
        measured = next((m for line in out for m in [LSE_MEASURED.match(line)] if m), None)
        if rtc is None or not (started or stuck):
            raise CheckError(f"{cmd}: {' / '.join(out) or 'no answer'} (the test build has the clock command)")
        on = f"; the RTC runs from {rtc}" + ("" if rtc == "LSE" else ", until the devicetree moves it to LSE")
        if stuck:
            self.report("FAIL", "clock", c.name, f"does not start within {stuck.group(1)} ms at drive {stuck.group(2)}: "
                        f"the crystal, its load capacitors, or its traces; clock lse high tries the highest drive{on}")
            return
        if started.group(1) is None:
            self.report("PASS", "clock", c.name, f"runs already, at drive {started.group(2)}{on}")
        else:
            self.report("PASS", "clock", c.name, f"starts in {started.group(1)} ms at drive {started.group(2)}{on}")
        if measured is None:
            self.report("FAIL", "clock", c.name, f"not measured: {' / '.join(out[-1:])}")
            return
        hz, ppm = measured.group(1), float(measured.group(2))
        said = f"runs at {hz} Hz, {ppm_off(ppm)} against HSE. "
        within = 0.0  # what HSE's own error, taken out, leaves uncertain
        if self.hse_ppm is not None:  # HSE's own error taken out: the crystal's against true time
            ppm = (1 + ppm * 1e-6) * (1 + self.hse_ppm * 1e-6) * 1e6 - 1e6
            within = self.hse_within
            said += (f"With HSE's own error, measured in this run, taken out: {ppm_num(abs(ppm))} +/- "
                     f"{ppm_num(within)} ppm {'slow' if ppm < 0 else 'fast'}. ")
        elif self.hse_measured:
            said += "HSE's own error was not known closely enough in this run to take out. "
        else:
            said += "HSE itself was not measured in this run. "
        # Judged, as HSE is, only where HSE's uncertainty cannot change the verdict
        if abs(ppm) - within > c.ppm:
            self.report("FAIL", "clock", c.name, f"{said}Outside the {c.ppm:g} ppm limit: check the crystal or its "
                        "load capacitors")
        elif abs(ppm) + within <= c.ppm:
            self.report("PASS", "clock", c.name, f"{said}Within the {c.ppm:g} ppm limit")
        else:
            self.report("SKIP", "clock", c.name, f"{said}Too near the {c.ppm:g} ppm limit to judge")

    async def mux_lines(self, c):
        """Route the mux everywhere it goes, and have the select lines read at the mux, or read
        them back without an operator."""
        found = await self.sh.mux(c.mux)
        if found is None:
            self.report("SKIP", "mux", c.mux, "is not on this build")
            return
        chosen, holder = found
        if holder:
            self.report("SKIP", "mux", c.mux, f"is held by {holder}")
            return
        lines = " ".join(p.name for p in c.lines)
        by_meter = bool(c.at) and self.ask is not None
        try:
            for route, state in c.states.items():
                await self.sh.route(c.mux, route)
                bits = [(state >> bit) & 1 for bit in range(len(c.lines))]
                want = "".join(map(str, bits))
                if by_meter:
                    levels = " and ".join(f"{at} {'high' if bit ^ pin.low else 'low'}"
                                          for at, pin, bit in zip(c.at, c.lines, bits))
                    seen = await self.seen("mux", c.mux, f"On {route}: is {levels}?")
                    if seen is None:
                        return
                    self.report("PASS" if seen else "FAIL", "mux", c.mux,
                                f"on {route}, {'seen' if seen else 'not seen'} at the mux: {levels}")
                    continue
                got = "".join([str(await self.sh.get(pin)) for pin in c.lines])
                if got == want:
                    self.report("PASS", "mux", c.mux, f"on {route}, {lines} read back {got}")
                else:
                    self.report("FAIL", "mux", c.mux, f"on {route}, {lines} read back {got}, expected {want}")
        finally:
            if chosen:
                await self.tidy("mux", c.mux, f"not put back on {chosen}", self.sh.route(c.mux, chosen))

    async def switch(self, c):
        """The select lines as inputs, the operator working the sections."""
        what = f"{c.name} ({c.mux} mux)"
        found = await self.sh.mux(c.mux)
        if found is None:
            self.report("SKIP", "switch", what, "is not on this build")
            return
        chosen, holder = found
        if holder:
            self.report("SKIP", "switch", what, f"is held by {holder}")
            return
        if not await self.hands("switch", what, f"{READY}: {c.mux} is left to the switch until this is done"):
            return
        lines = " ".join(p.name for _, p, _ in c.sections)
        try:
            for _, pin, _ in c.sections:
                await self.sh.conf(pin, "i")  # no pull: the board's pull-ups and the switch decide the level
            n = len(c.sections)
            for pattern in sorted({(1,) * n, (0,) * n} | {tuple(int(i == j) for j in range(n)) for i in range(n)}):
                setting = ", ".join(f"{sec} {'ON' if on else 'OFF'}" for (sec, _, _), on in zip(c.sections, pattern))
                if not await self.hands("switch", what, f"Set {c.name} to {setting}, then press Enter"):
                    return
                got = "".join([str(await self.sh.get(pin)) for _, pin, _ in c.sections])
                want = "".join("0" if on else "1" for on in pattern)  # ON grounds the line
                if got == want:
                    self.report("PASS", "switch", what, f"at {setting}, {lines} read {got}")
                else:
                    self.report("FAIL", "switch", what, f"at {setting}, {lines} read {got}, expected {want}")
        finally:
            # The sections first: an output driven high into a section that is still ON would source
            # current through its resistor. Not confirmed, the pins stay inputs and the route unset.
            # No return from here, which would swallow an exception on its way out, a lost link's too.
            left = (f"{c.name} not confirmed at {c.restore}: the lines are left as inputs; set it so, then "
                    f"restart the BMC to have {c.mux} driven again")
            try:
                confirmed = self.ask is None or await self.ask(
                    f"Set {c.name} to {c.restore}, then press Enter: the {c.mux} mux drives its lines again, "
                    f"on {chosen}") == "y"
            except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
                # A second Ctrl-C, stdin closed, a SIGINT from elsewhere: quitting, with what is left said
                self.report("FAIL", "switch", what, left)
                raise
            if not confirmed:
                self.report("FAIL", "switch", what, left)
            else:
                # Outputs again, with the polarity the mux driver configured, each tried, then the route drives them
                for _, pin, low in c.sections:
                    try:
                        await self.sh.conf(pin, "ol" if low else "o")
                    except CheckError as e:
                        self.report("FAIL", "switch", what, f"{pin.name} not an output again: {e}")
                if chosen:
                    await self.tidy("switch", what, f"{c.mux} not put back on {chosen}", self.sh.route(c.mux, chosen))

    async def drive(self, c):
        """Both levels in turn, each reported on its own: one wrong says the polarity, both say
        the pin."""
        if self.ask is None:
            # Not driven at all with nobody to look: SYS_RSTN is one of these
            self.report("SKIP", "drive", c.pin.name, "needs hands")
            return
        was = None
        try:
            if not c.owned:
                await self.sh.conf(c.pin, "o")
            was = await self.sh.get(c.pin)
            for level in (1 - was, was):
                await self.sh.set(c.pin, level)
                driven = "high" if level else "low"
                want = c.high if level else c.low
                seen = await self.seen("drive", f"{c.pin.name} driven {driven}",
                                       f"{c.pin.name} is driven {driven}: is {c.where} {want}?")
                if seen is None:
                    return
                back = await self.sh.get(c.pin)
                if back != level:
                    self.report("FAIL", "drive", c.pin.name, f"driven {driven} reads back {back}: shorted?")
                elif seen:
                    self.report("PASS", "drive", c.pin.name, f"driven {driven}, {c.where} is {want}")
                else:
                    self.report("FAIL", "drive", c.pin.name, f"driven {driven}, {c.where} is not {want}")
        finally:
            # The firmware's own output as it was, once read; a pin it leaves alone, undriven again
            if not c.owned:
                await self.tidy("drive", c.pin.name, "not an input again", self.sh.conf(c.pin, "i"))
            elif was is not None:
                await self.tidy("drive", c.pin.name, f"not put back to {was}", self.sh.set(c.pin, was))

    async def bench(self, c):
        """What the operator does at the bench, and whether what should follow is seen, with a pin of
        the firmware's set first and put back."""
        if self.ask is None:
            self.report("SKIP", "drive", c.name, "needs hands")
            return
        url = self.ftdis.get(c.channel)
        was = pins = None
        try:
            if c.pin is not None:
                was = await self.sh.get(c.pin)
                await self.sh.set(c.pin, c.level)
            if url is not None:  # the script does what do says, the line driven for as long as the question takes
                pins = FtdiPins(url, 1 << c.bit)
                pins.write(c.drive << c.bit)
                did = f"{c.channel} bit {c.bit} driven {'high' if c.drive else 'low'} from here"
            else:
                if not await self.hands("drive", c.name, f"{c.do}, then press Enter"):
                    return
                did = c.do
            seen = await self.seen("drive", c.name, c.question)
            if seen is None:
                return
            self.report("PASS" if seen else "FAIL", "drive", c.name, f"{did}: {'yes' if seen else 'no'}, {c.question}")
        finally:
            if pins is not None:
                pins.close()
            if was is not None:
                await self.tidy("drive", c.name, f"{c.pin.name} not put back to {was}", self.sh.set(c.pin, was))

    async def watch(self, c):
        seen = await self.seen("drive", c.pin.name, f"Watch {c.where}: does it {c.what}?")
        if seen is None:
            return
        if seen:
            self.report("PASS", "drive", c.pin.name, f"{c.where} is seen to {c.what}, as the firmware drives it")
        else:
            self.report("FAIL", "drive", c.pin.name, f"{c.where} does not {c.what}")

    async def pins_input(self, *pins):
        """The pins inputs with no pull again, whatever a check did or failed to do with them: each
        is tried, and one not put back is a FAIL of its own."""
        for pin in pins:
            try:
                await self.sh.conf(pin, "i")
            except CheckError as e:
                self.report("FAIL", "loop", pin.name, f"not an input again: {e}")

    async def loop(self, c):
        """Not connected, neither pin moves the other, against its pull; connected, each follows
        the other, high and low, each direction reported on its own."""
        what = f"{c.a.name} and {c.b.name}"
        if not await self.hands("loop", what, f"With {c.ends[0]} and {c.ends[1]} not connected, press Enter"):
            return
        if c.idle is not None:
            await self.loop_shifted(c, what)
            return
        for src, dst in ((c.a, c.b), (c.b, c.a)):
            got = []
            try:
                await self.sh.conf(src, "o")
                for level, pull in ((1, "d"), (0, "u")):
                    await self.sh.conf(dst, "i" + pull)  # the pull the other way: a short shows
                    await self.sh.set(src, level)
                    got.append(await self.sh.get(dst))
            finally:
                await self.pins_input(src, dst)
            if got == [0, 1]:
                self.report("PASS", "loop", dst.name, f"does not follow {src.name} not connected")
            else:
                self.report("FAIL", "loop", dst.name, f"reads {got[0]} with {src.name} high and {got[1]} with it "
                            "low, not connected: shorted?")
        if not await self.hands("loop", what, f"{connect(c.ends)}, then press Enter"):
            return
        for src, dst in ((c.a, c.b), (c.b, c.a)):
            got = []
            try:
                await self.sh.conf(dst, "i")
                await self.sh.conf(src, "o")
                for level in (1, 0):
                    await self.sh.set(src, level)
                    got.append(await self.sh.get(dst))
            finally:
                await self.pins_input(src, dst)
            if got == [1, 0]:
                self.report("PASS", "loop", dst.name, f"follows {src.name} high and low")
            else:
                self.report("FAIL", "loop", dst.name, f"reads {got[0]} with {src.name} high and {got[1]} with it low")

    async def loop_shifted(self, c, what):
        """Loop through level shifters, whose pull-ups the MCU's pulls cannot beat: a line held at
        idle by them, the other driven away from idle, then both ways connected, then released."""
        away = 1 - c.idle
        for src, dst in ((c.a, c.b), (c.b, c.a)):
            try:
                await self.sh.conf(dst, "i")
                await self.sh.conf(src, "o")
                await self.sh.set(src, away)
                got = await self.sh.get(dst)
            finally:
                await self.pins_input(src, dst)
            if got == c.idle:
                self.report("PASS", "loop", dst.name, f"stays {c.idle} with {src.name} at {away}, not connected")
            else:
                self.report("FAIL", "loop", dst.name, f"reads {got} with {src.name} at {away}, not connected: shorted?")
        if not await self.hands("loop", what, f"{connect(c.ends)}, then press Enter"):
            return
        try:
            for src, dst in ((c.a, c.b), (c.b, c.a)):
                got = []
                try:
                    await self.sh.conf(dst, "i")
                    await self.sh.conf(src, "o")
                    for level in (1, 0):
                        await self.sh.set(src, level)
                        got.append(await self.sh.get(dst))
                finally:
                    await self.pins_input(src, dst)
                if got == [1, 0]:
                    self.report("PASS", "loop", dst.name, f"follows {src.name} high and low{c.via and ' ' + c.via}")
                else:
                    self.report("FAIL", "loop", dst.name, f"reads {got[0]} with {src.name} high and {got[1]} with it "
                                f"low{c.via and ' ' + c.via}")
        finally:
            # Not left on for the checks that follow; the operator's word for it, nothing to read it by
            await self.put_back("loop", what, f"Take the connection between {c.ends[0]} and {c.ends[1]} off")

    async def put_back(self, kind, what, restore):
        """Have the operator put the board back after a check, asked again until it is: the checks
        after it would run on the wrong connections. A Ctrl-C at the prompt, stdin closed, or a SIGINT
        from elsewhere stops the run with a failure that says what is left. Run from a finally: no
        return from here, which would swallow an exception on its way out."""
        text = f"{restore}, then press Enter"
        while True:
            try:
                if await self.ask(text) == "y":
                    break
            except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
                # A second Ctrl-C, stdin closed, a SIGINT from elsewhere: quitting, with what is left said
                self.report("FAIL", kind, what, f"not confirmed: {restore[0].lower() + restore[1:]}")
                raise
            text = (f"The run does not go on until the board is put back: {restore}, then press Enter, "
                    "or Ctrl-C to stop the run")

    async def external(self, c):
        await self.sh.conf(c.pin, "i")
        url = self.ftdis.get(c.channel)
        if url is not None:
            await self.external_driven(c, url)
            return
        if not await self.hands("external", c.pin.name, f"With {c.where} undriven, press Enter"):
            return
        before = await self.sh.get(c.pin)
        self.report("INFO", "external", c.pin.name, f"reads {before} undriven")
        drive = "low" if before else "high"
        if not await self.hands("external", c.pin.name, f"Drive {c.where} {drive}, {c.how}, then press Enter"):
            return
        after = await self.sh.get(c.pin)
        if after != before:
            self.report("PASS", "external", c.pin.name, f"reads {after} driven {drive} from {c.where}")
        else:
            self.report("FAIL", "external", c.pin.name, f"still reads {before} driven {drive} from {c.where}")

    async def external_driven(self, c, url):
        """The line driven from here, through the bridge's channel on its USB: the pin read with
        every line of the channel an input, with the line driven the other way, and with it an
        input again."""
        pins = FtdiPins(url)  # every line an input
        try:
            before = await self.sh.get(c.pin)
            self.report("INFO", "external", c.pin.name, f"reads {before} with {c.where} undriven")
            level = 1 - before
            drive = "high" if level else "low"
            pins.outputs(1 << c.bit, 1 << c.bit)
            pins.write(level << c.bit)
            after = await self.sh.get(c.pin)
            if after != before:
                self.report("PASS", "external", c.pin.name, f"reads {after} driven {drive} from {c.where}")
            else:
                self.report("FAIL", "external", c.pin.name, f"still reads {before} driven {drive} from {c.where}")
            pins.outputs(1 << c.bit, 0)
            back = await self.sh.get(c.pin)
            if back == before:
                self.report("PASS", "external", c.pin.name, f"reads {back} again with {c.where} released")
            else:
                self.report("FAIL", "external", c.pin.name, f"reads {back} with {c.where} released, not {before} as before")
        finally:
            pins.close()

    async def i2c(self, c):
        """Each device expected on the bus reported as answering or not, whatever else answers
        reported too, then each probe, then the bus again at each speed."""
        expect = c.expect
        if c.need:
            if self.ask is None:
                self.report("SKIP", "i2c", c.bus, f"needs hands: whether {c.need}")
                return
            answer = await self.ask(f"{c.need}?", question=True)
            if answer == "s":
                self.report("SKIP", "i2c", c.bus, "")
                return
            if answer != "y":
                self.report("SKIP", "i2c", c.bus, f"not until {c.need}")
                return
        found = await self.i2c_scan(c.bus)
        if found is None:
            return
        known = {**c.maybe, **(c.expect or {})}
        for addr, what in sorted((expect or {}).items()):
            if addr in found:
                self.report("PASS", "i2c", c.bus, f"0x{addr:02x} {what} answers")
            else:
                self.report("FAIL", "i2c", c.bus, f"0x{addr:02x} {what} does not answer")
        extra = sorted(found - (expect or {}).keys())
        if extra:
            names = ", ".join(f"0x{a:02x}" + (f" {known[a]}" if a in known else "") for a in extra)
            self.report("PASS" if expect is None else "INFO", "i2c", c.bus,
                        f"{names} answer{'s' if len(extra) == 1 else ''}{' too' if expect else ''}")
        elif not expect:
            self.report("FAIL" if expect is None else "INFO", "i2c", c.bus, "nothing answers")
        for name, addr, reg, count, check in c.probes:
            if addr not in found:
                continue
            try:
                data = await self.sh.hexdump(f"i2c read {c.bus} {addr:02x} {reg} {count:x}")
            except CheckError as e:
                self.report("FAIL", "i2c", c.bus, f"{name}: {e}")
                continue
            seen = check(data)
            if seen and not isinstance(seen, Wrong):
                self.report("PASS", "i2c", c.bus, f"{name}: {seen}")
            else:
                self.report("FAIL", "i2c", c.bus, f"{name}: {seen or 'read ' + readable(data)}")
        if expect and c.speeds:
            try:
                await self.i2c_speeds(c, expect, found)
            finally:
                await self.tidy("i2c", c.bus, f"speed not put back to {c.speed}",
                                self.sh.ok(f"i2c speed {c.bus} {c.speed}"))

    async def i2c_loop(self, c):
        """The connection made, the bus scanned and probed from this end, the board put back."""
        bus = c.scan.bus
        if not await self.hands("i2c", bus, f"{c.setup}, then press Enter"):
            return
        try:
            await self.i2c(c.scan)
        finally:
            await self.put_back("i2c", bus, c.restore)

    async def i2c_loop_target(self, c):
        """The connection made and the target registered, the target scanned for, written and
        read from the master's bus, then the target unregistered and the board put back."""
        if not await self.hands("i2c", c.bus, f"{c.setup}, then press Enter"):
            return
        try:
            if not await self.target_register(c.bus, c.target):
                return
            try:
                await self.i2c_into_target(c)
            finally:
                await self.target_unregister(c.bus, c.target, c.addr, c.target_bus)
        finally:
            await self.put_back("i2c", c.bus, c.restore)

    async def i2c_into_target(self, c):
        """The scan for the target, and the writes to it and reads from it, from the master's bus."""
        found = await self.i2c_scan(c.bus)
        if found is None:
            return
        target = f"0x{c.addr:02x}, the BMC's target on {c.target_bus},"
        names = ", ".join(f"0x{a:02x}" for a in sorted(found - {c.addr}))
        if found == {c.addr}:
            self.report("PASS", "i2c", c.bus, f"finds {target} and nothing else")
        elif c.addr in found:
            self.report("FAIL", "i2c", c.bus, f"finds {target} and {names} too")
        else:
            self.report("FAIL", "i2c", c.bus, f"does not find {target[:-1]}: "
                        f"{names + ' answer' if names else 'nothing answers'}")
            return
        for seed in (0x5A, 0xA5):
            data = bytes((seed ^ (i * 29)) & 0xFF for i in range(16))
            try:
                for offset in (0, 8):
                    await self.sh.ok(f"i2c write {c.bus} {c.addr:02x} {offset:02x} "
                                     + " ".join(f"{byte:02x}" for byte in data[offset:offset + 8]))
                back = await self.sh.hexdump(f"i2c read {c.bus} {c.addr:02x} 00 {len(data):x}")
                part = await self.sh.hexdump(f"i2c read {c.bus} {c.addr:02x} 08 {len(data) - 8:x}")
            except CheckError as e:
                self.report("FAIL", "i2c", c.bus, f"the BMC's target stops answering: {e}")
                return
            if back != data or part != data[8:]:
                self.report("FAIL", "i2c", c.bus, f"wrote {readable(data)} at 0 to the BMC's target, read back "
                            f"{readable(back)}, and {readable(part)} from 8")
                return
        self.report("PASS", "i2c", c.bus, f"16 bytes written to the BMC's target on {c.target_bus} and read back, "
                    "twice over, and the last 8 from offset 8")

    async def i2c_far(self, c):
        """The BMC a target on the bus while a master at the far end scans it and writes and
        reads it, at each speed."""
        url = self.far_i2c.get(c.bus)
        if url is None:
            self.report("SKIP", "i2c", c.bus, f"needs --far-i2c {c.bus}=URL, {c.where}")
            return
        # With nobody at the bench, the master is taken as connected
        if self.ask is not None and not await self.hands("i2c", c.bus, f"With {c.where}, {READY[0].lower() + READY[1:]}"):
            return
        if not await self.target_register(c.bus, c.target):
            return
        stop = threading.Event()
        try:
            for hz, name in c.speeds:
                status = "FAIL" if hz <= c.speed else "INFO"
                task = asyncio.ensure_future(asyncio.to_thread(self.i2c_far_speed, c, url, hz, name, status, stop))
                try:
                    await asyncio.shield(task)
                except CheckError as e:
                    self.report(status, "i2c", c.bus, f"at {name}, from the far master: {e}")
                except asyncio.CancelledError:
                    # Ctrl-C: the thread told to stop and waited for, however long its transfer
                    # takes, the FTDI closed before the target is unregistered and the rails go
                    # down; a second Ctrl-C ends the wait, to quit
                    stop.set()
                    await asyncio.wait([task])
                    raise
        finally:
            await self.target_unregister(c.bus, c.target, c.addr, c.bus)

    async def target_register(self, what, target):
        """The BMC made the test build's EEPROM target: False with a result line when not."""
        try:
            out = await self.sh.run(f"i2c target register {target}")
        except LinkLost:
            raise
        except (CheckError, KeyboardInterrupt, asyncio.CancelledError):
            # No answer, or a Ctrl-C while it ran: the BMC may have registered the target all the
            # same, and would answer on the bus in the checks after. Unregistered, a refusal of
            # that saying only that it was not; never after a refusal of the register, which may
            # be of a target that something else registered
            try:
                await self.sh.run(f"i2c target unregister {target}")
            except CheckError:
                pass
            raise
        if not any("Successfully registered" in line for line in out):
            self.report("FAIL", "i2c", what, f"the BMC's target {target} not registered: {' / '.join(out) or 'no answer'}")
            return False
        return True

    async def target_unregister(self, what, target, addr, bus):
        """The target unregistered, the bus the BMC's to drive again, a result line when not."""
        out = await self.sh.run(f"i2c target unregister {target}")
        if not any("Successfully unregistered" in line for line in out):
            self.report("FAIL", "i2c", what, f"the BMC's target {target} not unregistered, so the BMC answers at "
                        f"0x{addr:02x} on {bus} until it reboots: {' / '.join(out) or 'no answer'}")

    def i2c_far_speed(self, c, url, hz, name, status, stop):
        """One speed from the far master: a scan, and the writes and reads; blocking USB I/O, run
        off the event loop, which sets stop to have it end early. A CheckError for a master that
        cannot be opened, for no pyftdi, or for a stop."""
        try:
            from pyftdi.i2c import I2cController, I2cNackError
        except ImportError:
            raise CheckError("the pyftdi package is needed for a master at the far end") from None
        pyftdi_freezes()
        master = I2cController()
        try:
            # The STM32 stretches the clock while its interrupt takes a byte: the master must wait
            master.configure(url, frequency=hz, clockstretching=True)
        except Exception as e:  # no such device, a bad URL, the channel in use
            raise CheckError(f"{url}: {e}") from None
        try:
            found = []
            for addr in range(0x08, 0x78):
                if stop.is_set():
                    raise CheckError("stopped")
                if master.poll(addr, write=True):
                    found.append(addr)
            names = ", ".join(f"0x{a:02x}" for a in found if a != c.addr)
            if found == [c.addr]:
                self.report("PASS", "i2c", c.bus, f"at {name}, the far master finds 0x{c.addr:02x}, the BMC's target, "
                            "and nothing else")
            elif c.addr in found:
                self.report(status, "i2c", c.bus, f"at {name}, the far master finds 0x{c.addr:02x}, the BMC's target, "
                            f"and {names} too")
            else:
                self.report(status, "i2c", c.bus, f"at {name}, the far master does not find 0x{c.addr:02x}, the BMC's "
                            f"target: {names + ' answer' if names else 'nothing answers'}")
                return
            port = master.get_port(c.addr)
            for seed in (0x5A, 0xA5):
                if stop.is_set():
                    raise CheckError("stopped")
                data = bytes((seed ^ (i * 29)) & 0xFF for i in range(16))
                try:
                    port.write_to(0, data)
                    back = port.read_from(0, len(data))
                    part = port.read_from(8, len(data) - 8)
                except I2cNackError as e:
                    self.report(status, "i2c", c.bus, f"at {name}, the BMC's target stops acknowledging the far master: {e}")
                    return
                if back != data or part != data[8:]:
                    self.report(status, "i2c", c.bus, f"at {name}, wrote {readable(data)} at 0 from the far master, read "
                                f"back {readable(back)}, and {readable(part)} from 8")
                    return
            self.report("PASS", "i2c", c.bus, f"at {name}, 16 bytes written to the BMC's target from the far master and "
                        "read back, twice over, and the last 8 from offset 8")
        except Exception as e:  # the FTDI gone, an I/O error
            if isinstance(e, CheckError):
                raise
            raise CheckError(str(e)) from None
        finally:
            # Released and left so: pyftdi's reset of the port on close would put the FT232H back in
            # its EEPROM's mode, a UART's, which drives AD0 and AD2, SCL and SDA here, high
            try:
                from pyftdi.ftdi import Ftdi
                master.ftdi.set_bitmode(0, Ftdi.BitMode.BITBANG)  # every line an input
            except Exception:  # the FTDI gone: nothing is driven from it now
                pass
            master.close(freeze=True)

    async def i2c_alert(self, c):
        """The alert armed, seen, disarmed and cleared, each end reported on its own."""
        what = f"{c.name} alert"
        await self.sh.conf(c.pin, "i" + c.flags)
        if await self.sh.get(c.pin):
            self.report("FAIL", "i2c", c.bus, f"{what} is asserted before it is armed: {c.pin.name} reads 1")
            return
        try:
            try:
                await self.sh.ok(f"i2c write {c.bus} {c.addr:02x} {c.arm}")
            except CheckError as e:  # a lost reply may be a write that went: disarmed below
                self.report("FAIL", "i2c", c.bus, f"{what}: {e}")
                return
            took = await self.pin_becomes(c.pin, 1, c.within)
            if took is None:
                self.report("FAIL", "i2c", c.bus, f"{what} does not assert within {c.within:g} s of its limit "
                            f"lowered: {c.pin.name} still reads 0")
            elif took > c.within:
                self.report("FAIL", "i2c", c.bus, f"{what} asserts only {took:.1f} s after its limit is lowered, "
                            f"past the {c.within:g} s it has: {c.pin.name} reads 1")
            else:
                self.report("PASS", "i2c", c.bus, f"{what} asserts {took:.1f} s after its limit is lowered: "
                            f"{c.pin.name} reads 1")
        finally:
            try:
                await self.sh.ok(f"i2c write {c.bus} {c.addr:02x} {c.disarm}")
            except CheckError as e:
                self.report("FAIL", "i2c", c.bus, f"{what} not disarmed: {e}")
            if c.clear:
                await self.tidy("i2c", c.bus, f"{what} not cleared",
                                self.sh.hexdump(f"i2c read {c.bus} {c.addr:02x} {c.clear}"))
        took = await self.pin_becomes(c.pin, 0, c.within)
        if took is None:
            self.report("FAIL", "i2c", c.bus, f"{what} stays asserted {c.within:g} s after its limit is put back: "
                        f"{c.pin.name} still reads 1")
        elif took > c.within:
            self.report("FAIL", "i2c", c.bus, f"{what} clears only {took:.1f} s after its limit is put back, "
                        f"past the {c.within:g} s it has: {c.pin.name} reads 0")
        else:
            self.report("PASS", "i2c", c.bus, f"{what} clears with its limit put back: {c.pin.name} reads 0")

    async def pin_becomes(self, pin, level, within):
        """Read the pin until it reads level: the seconds that took, past within when the read that saw
        it came back late, or None once within have passed without it."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            hit = await self.sh.get(pin) == level
            took = loop.time() - start
            if hit:
                return took
            if took >= within:
                return None
            await asyncio.sleep(0.2)

    async def i2c_scan(self, bus, level="FAIL"):
        """The addresses that answer a scan of the bus, or None with a line at level, FAIL unless
        said otherwise, when there is no scan to read."""
        out = await self.sh.run(f"i2c scan {bus}", timeout=30)
        found = set()
        for line in out:
            m = re.match(r"^([0-9a-f]0): (.*)$", line)
            if m:
                found |= {int(t, 16) for t in m.group(2).split() if t != "--"}
        if not any(line.endswith(f"devices found on {bus}") for line in out):
            self.report(level, "i2c", bus, f"scan: {' / '.join(out) if out else 'no answer'}")
            return None
        return found

    async def i2c_speeds(self, c, expect, found):
        """Scan and probe the bus again at each speed: the devices that answered must still, and
        their reads still make sense. A shortfall at or below the devicetree's speed fails, the
        speed refused, the scan or a device; above it the devices may not be rated for it, and
        any of those is reported."""
        for code, name in c.speeds:
            level = "FAIL" if code <= c.speed else "INFO"
            try:
                out = await self.sh.run(f"i2c speed {c.bus} {code}")
                if out:
                    self.report(level, "i2c", c.bus, f"at {name}: {' / '.join(out)}")
                    continue
                now = await self.i2c_scan(c.bus, level)
            except CheckError as e:  # the scan timed out, say
                self.report(level, "i2c", c.bus, f"at {name}: {e}")
                continue
            if now is None:
                continue
            short = [f"0x{a:02x} {expect[a]}" for a in sorted(expect.keys() - now)]
            # An optional device that answered at the first speed is wanted at each
            short += [f"0x{a:02x} gone" for a in sorted((found - now) - expect.keys())]
            ran = 0
            for pname, addr, reg, count, check in c.probes:
                if addr not in now or addr not in found:
                    continue
                ran += 1
                try:
                    data = await self.sh.hexdump(f"i2c read {c.bus} {addr:02x} {reg} {count:x}")
                except CheckError:
                    short.append(f"{pname} unreadable")
                    continue
                seen = check(data)
                if not seen or isinstance(seen, Wrong):
                    short.append(f"{pname} {seen or 'read ' + readable(data)}")
            if not short:
                self.report("PASS", "i2c", c.bus, f"at {name}, {len(now)} answer and "
                            f"{ran} reads are good")
            else:
                self.report(level, "i2c", c.bus, f"at {name}, missing or wrong: " + ", ".join(short))

    # The EEPROM through its driver

    async def eeprom_there(self, c, typed=False):
        """The eeprom shell has the device, at the table's size: False with a result line when not."""
        out = await (self.sh.typed if typed else self.sh.run)(f"eeprom size {c.dev}")
        if f"{c.size} bytes" in out:  # a log line that fell into the echo leaves a line before it
            return True
        said = " / ".join(out) or "no answer"
        if "not found" in said:  # the command, or the device
            self.report("SKIP", "eeprom", c.dev, f"is not on this build: eeprom size {c.dev} says {said}")
        else:
            self.report("FAIL", "eeprom", c.dev, f"is not of {c.size} bytes: eeprom size {c.dev} says {said}")
        return False

    async def eeprom_read(self, c, offset, count, typed=False):
        """count bytes of the EEPROM from offset, through eeprom read: the bytes of the rows behind
        the line that names the offset and the count asked for, the shell's own word for what it
        ran; a CheckError with what the shell said otherwise. typed: as Shell.typed() types."""
        cmd = f"eeprom read {c.dev} {offset:#x} {count}"
        out = await (self.sh.typed if typed else self.sh.run)(cmd)
        reading = f"Reading {count} bytes from EEPROM, offset {offset}..."
        out = out[out.index(reading):] if reading in out else out  # not an earlier line's late answer
        data = b"".join(bytes.fromhex(m.group(1)) for m in map(HEXDUMP.match, out) if m)
        said = " / ".join(line for line in out if not HEXDUMP.match(line) and line != reading)
        if reading not in out or (len(data) != count and "EEPROM read failed" not in said):
            raise CheckError(f"read of {count} bytes at {offset:#x} was not answered as asked: {said or 'no answer'}")
        if len(data) != count:
            raise CheckError(f"read of {count} bytes at {offset:#x} gave {len(data)}: {said}")
        return data

    async def eeprom(self, c):
        self.eeprom_bad.add(c.dev)  # until both ends have read well
        if not await self.eeprom_there(c):
            return
        got = {}
        for n, (offset, end) in enumerate(((0, "start"), (c.size - 256, "end"))):
            where = f"its {end}, {offset:#x}" + (f" (bus address 0x{c.at[n]:02x})" if c.at else "")
            try:
                first = await self.eeprom_read(c, offset, 256)
                again = await self.eeprom_read(c, offset, 256)
            except LinkLost:
                raise
            except CheckError as e:
                self.report("FAIL", "eeprom", c.dev, f"at {where}: {e}" + (
                    f"; the scan of {c.bus} says what answers there" if "EEPROM read failed" in str(e) else ""))
                continue
            if first != again:
                at = next(i for i in range(256) if first[i] != again[i])
                self.report("FAIL", "eeprom", c.dev, f"two reads of 256 bytes at {where} differ, with nothing written "
                            f"between them: at {offset + at:#x} {first[at]:02x}, then {again[at]:02x}")
                continue
            self.report("PASS", "eeprom", c.dev, f"256 bytes at {where} read the same twice")
            got[end] = first
        if len(got) == 2:
            self.eeprom_bad.discard(c.dev)
        if "start" in got:
            self.report("INFO", "eeprom", c.dev, eeprom_holds(got["start"]))
        tail = got.get("end", EEPROM_BLANK)[-4:]
        if tail != EEPROM_BLANK:
            self.report("INFO", "eeprom", c.dev, f"holds {tail.hex(' ')} in its last 4 bytes: " + (
                "the marker of a write check that was cut off, which its next run removes: --test EEPROM"
                if eeprom_marked(tail)
                else "not the write check's marker, so it will not write there"))

    async def eeprom_write(self, c):
        last, alias = c.size - 4, c.size // 2 - 4  # the last four bytes, and where they are without the top address bit
        # The two lines that write: no other is typed
        mark, blank = (f"eeprom write {c.dev} {last:#x} " + " ".join(f"{byte:#04x}" for byte in data)
                       for data in (EEPROM_MARK, EEPROM_BLANK))
        if c.dev in self.eeprom_bad:  # no write behind reads that went wrong a moment ago
            self.report("SKIP", "eeprom", c.dev, "not written: its read check did not pass in this run")
            return
        if not await self.eeprom_there(c, typed=True):
            return
        try:
            # Read twice before anything is written: no write on a bus that gives two answers, and
            # what the part holds afterwards is judged against these
            end, before = await self.eeprom_read(c, c.size - 256, 256, True), await self.eeprom_read(c, alias, 4, True)
            if (await self.eeprom_read(c, c.size - 256, 256, True), await self.eeprom_read(c, alias, 4, True)) != (end, before):
                raise CheckError(f"two reads of its last 256 bytes, or of the 4 at {alias:#x}, differ, with nothing "
                                 "written between them")
            held = end[-4:]
            if held != EEPROM_BLANK and not eeprom_marked(held):
                self.report("SKIP", "eeprom", c.dev, f"not written: its last 4 bytes hold {held.hex(' ')}, not blank and "
                            "not this check's marker")
                return
            holds = "are blank (ff)" if held == EEPROM_BLANK else f"hold {held.hex(' ')}, the marker of a run that was cut off"
            if sys.stdin.isatty():  # a key pressed before the question stands is no answer to it
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
            seen = await self.seen("eeprom", c.dev, f"Its last 4 bytes, at {last:#x}, {holds}: write "
                                   f"{EEPROM_MARK.hex(' ')} there, and ff again?")
            if not seen:
                if seen is False:
                    self.report("SKIP", "eeprom", c.dev, "not written: not wanted")
                return
            # And once more behind the answer, however long it took
            if (await self.eeprom_read(c, last, 4, True), await self.eeprom_read(c, alias, 4, True)) != (held, before):
                raise CheckError(f"its last 4 bytes, or the 4 at {alias:#x}, are not what they were before the question")
        except LinkLost:
            raise
        except CheckError as e:
            self.report("FAIL", "eeprom", c.dev, f"not written: {e}")
            return
        lost = done = False
        # Said before the first line that writes: a run that is killed prints no more
        self.report("INFO", "eeprom", c.dev, f"is written now: its last 4 bytes may hold {EEPROM_MARK.hex(' ')} until this "
                    "check says that they are ff again")
        try:
            if held != EEPROM_BLANK:  # the marker of a run that was cut off: blank first, so that the new one is a change
                await self.eeprom_put(c, blank, EEPROM_BLANK, last)
                self.report("INFO", "eeprom", c.dev, f"the marker that a run which was cut off left, {held.hex(' ')}, "
                            "is removed: this run's marker is written next")
            await self.eeprom_put(c, mark, EEPROM_MARK, last)
            self.report("PASS", "eeprom", c.dev, f"last 4 bytes took {EEPROM_MARK.hex(' ')}, read back")
            # In here, so that a Ctrl-C while the bytes are made ff still has eeprom_left() to come
            await self.eeprom_put(c, blank, EEPROM_BLANK, last)
            self.report("PASS", "eeprom", c.dev, "last 4 bytes are ff again, read back")
            done = True
        except LinkLost:
            raise
        except CheckError as e:
            said = str(e)
            self.report("FAIL", "eeprom", c.dev, said)
            # A marker that the BMC says went out, and is not what it says or where it says
            lost = f"write of {EEPROM_MARK.hex(' ')}" in said and ("Verify failed" in said or "that the BMC verified" in said)
        finally:
            if not done:  # a write refused, a reply lost, a BMC that restarted, Ctrl-C
                await self.eeprom_left(c, last, alias, before, blank, lost)

    async def eeprom_put(self, c, line, data, last):
        """Type a line that writes data to the EEPROM's last four bytes, and read them back, which the
        shell's own Verify OK does not replace; a CheckError when either is not as it should be."""
        out = await self.sh.typed(line)
        if "Verify OK" not in out:
            said = [text for text in out if text not in (f"Writing {len(data)} bytes to EEPROM...", "Verifying...")]
            raise CheckError(f"write of {data.hex(' ')} at {last:#x}: {' / '.join(said) or 'no answer'}")
        got = await self.eeprom_read(c, last, 4, True)
        if got != data:
            raise CheckError(f"{last:#x} holds {got.hex(' ')} after a write of {data.hex(' ')} that the BMC verified")

    async def eeprom_left(self, c, last, alias, before, blank, lost):
        """Behind a write check that did not reach its end: the last four bytes made ff where they
        are not, and one line of what the part holds then, from reads and not from what the check
        meant to do. A Ctrl-C in here quits, as anywhere."""
        why = ""  # what a write of ff said, where the shell did not verify it
        try:
            found = now = await self.eeprom_read(c, last, 4, True)
            if now != EEPROM_BLANK:
                out = await self.sh.typed(blank)  # judged by the read behind it
                said = [text for text in out if text not in ("Writing 4 bytes to EEPROM...", "Verifying...")]
                why = "" if "Verify OK" in out else f" ({' / '.join(said) or 'no answer'})"
                now = await self.eeprom_read(c, last, 4, True)
            if now != EEPROM_BLANK:  # twice, before it is said
                once, now = now, await self.eeprom_read(c, last, 4, True)
                if now != once:
                    raise CheckError(f"two reads of them differ: {once.hex(' ')}, then {now.hex(' ')}")
            after = await self.eeprom_read(c, alias, 4, True)
            if after != before:  # and so here
                after = await self.eeprom_read(c, alias, 4, True)
        except CheckError as e:  # a console that is lost too, which ends the run behind this line
            self.report("FAIL", "eeprom", c.dev, f"last 4 bytes may hold the marker {EEPROM_MARK.hex(' ')}: they could "
                        f"not be read or made ff, or the 4 at {alias:#x} not read ({e}); run --test EEPROM again: this "
                        "check removes its own marker first")
            if isinstance(e, LinkLost):
                raise
            return
        if after != before:
            self.report("FAIL", "eeprom", c.dev, f"4 bytes at {alias:#x} changed from {before.hex(' ')} to {after.hex(' ')}: "
                        f"a write went to another address, and the check leaves them so; its last 4 bytes read {now.hex(' ')}")
        elif now != EEPROM_BLANK:
            self.report("FAIL", "eeprom", c.dev, f"last 4 bytes hold {now.hex(' ')}: a write of ff did not make them "
                        f"blank{why}; " + ("run --test EEPROM again: this check removes its own marker first"
                                           if eeprom_marked(now) else
                                           "they are not this check's marker: another run will not write there"))
        elif found != EEPROM_BLANK:
            self.report("INFO", "eeprom", c.dev, f"last 4 bytes held {found.hex(' ')} and are ff again, read back")
        else:
            self.report("INFO", "eeprom", c.dev, "last 4 bytes read ff: " + (
                "the marker that was sent is not there, and may be elsewhere in the part" if lost else
                "nothing is left written"))

    def held(self, kind, what, results, fmt, top):
        """The line that closes a sweep of rates: the highest rate held with every rate below it,
        and the first above it that was not; top says what the highest rate tried is."""
        stable = None
        for rate, ok in results:
            if not ok:
                break
            stable = rate
        lost = next((rate for rate, ok in results if not ok), None)
        if stable is None:
            self.report("INFO", kind, what, "holds no rate tried")
        elif lost is None:
            self.report("INFO", kind, what, f"holds every rate to {fmt(stable)}, {top}")
        else:
            self.report("INFO", kind, what, f"holds every rate to {fmt(stable)}, and not {fmt(lost)}")

    # The links to the host, looped at their far end

    async def jtag(self, c):
        """Each line in turn connected to TDO at the far end, the BMC's loop through it, and then,
        with the chain's mux on USB, the bridge's: the line driven from here when --ftdi names the
        channel, or TDI alone by the operator's one-liner."""
        usb, url, chosen = c.usb, None, None
        if usb is not None:
            url = self.ftdis.get(usb.channel)
            found = await self.sh.mux(usb.mux)
            if found is None:
                self.report("SKIP", "jtag", f"{c.chain} by {usb.route}", f"has no {usb.mux} mux on this build")
                usb = None
            elif found[1]:
                self.report("SKIP", "jtag", f"{c.chain} by {usb.route}", f"{usb.mux} is held by {found[1]}")
                usb = None
            else:
                chosen = found[0]
        on = None  # the line connected to TDO
        routed = False  # the mux put on the USB route, once, for the bridge's half
        try:
            for line, pin, far in c.lines:
                what = f"{c.chain} {line}"
                if not await self.hands("jtag", what, f"{connect((far, c.tdo))}, then press Enter" if on is None else
                                        f"Disconnect {on} and connect {far} to {c.tdo}, then press Enter"):
                    continue
                on = far
                out = await self.sh.run(f"jtag loop {c.chain} {line} {c.bits}")
                m = next((m for m in map(JTAG_LOOP.match, out) if m), None)
                if m is None:
                    self.report("FAIL", "jtag", c.chain, f"{line}: {' / '.join(out) if out else 'no answer'}")
                else:
                    bits, wrong, first, us = (int(x) if x is not None else None for x in m.groups())
                    rate = f" at {bits / us:.2g} Mbit/s" if us else ""
                    if wrong:
                        self.report("FAIL", "jtag", c.chain, f"{line}, {pin.name} to TDO: {wrong} of {bits} bits wrong, "
                                    f"the first bit {first}{rate}")
                    else:
                        self.report("PASS", "jtag", c.chain, f"{line}, {pin.name} to TDO: {bits} bits back{rate}")
                if usb is None or line not in usb.bits:
                    continue
                # The route change too: a reply lost, or Ctrl-C, after the BMC made it. jtag loop
                # holds the mux on the BMC's route while it runs, whatever it is left on here
                if not routed:
                    routed = True  # first: the BMC may have made the route though no reply comes
                    await self.sh.route(usb.mux, usb.route)
                if url is not None:
                    await self.jtag_usb_line(c, usb, url, line)
                elif line == "tdi":
                    await self.jtag_usb_hand(c, usb)
        finally:
            if routed and chosen:
                await self.tidy("jtag", c.chain, f"{usb.mux} not put back on {chosen}", self.sh.route(usb.mux, chosen))

    async def jtag_usb_line(self, c, usb, url, line):
        """The line driven high and low from the bridge's channel, TDO read there."""
        what = f"{c.chain} {line} by {usb.route}"
        bit, tdo = usb.bits[line], usb.bits["tdo"]
        try:
            pins = FtdiPins(url, 1 << bit)
        except CheckError as e:
            self.report("FAIL", "jtag", what, f"from {usb.where}: {e}")
            return
        got = []
        try:
            for level in (1, 0):
                pins.write(level << bit)
                got.append(pins.read() >> tdo & 1)
        except CheckError as e:
            self.report("FAIL", "jtag", what, f"from {usb.where}: {e}")
            return
        finally:
            pins.close()
        if got == [1, 0]:
            self.report("PASS", "jtag", what, f"from {usb.where}: TDO follows it high and low")
        else:
            self.report("FAIL", "jtag", what, f"from {usb.where}: TDO reads {got[0]} with it high and {got[1]} with it low")

    async def jtag_usb_hand(self, c, usb):
        """TDI driven from the bridge by the operator, who says whether TDO followed."""
        what = f"{c.chain} tdi by {usb.route}"
        seen = await self.seen("jtag", what, f"Drive TDI high, then low, from {usb.how}: does TDO read 1, then 0?")
        if seen is None:
            return
        if seen:
            self.report("PASS", "jtag", what, f"TDO follows TDI driven from {usb.where}")
        else:
            self.report("FAIL", "jtag", what, f"TDO does not follow TDI driven from {usb.where}")

    async def uart(self, c):
        if not await self.hands("uart", c.console, READY):
            return
        held = []
        for baud in sorted({c.baud, *c.bauds}):
            ok = await self.uart_run(c.console, c.console, baud, "FAIL" if baud <= c.baud else "INFO")
            held.append((baud, ok))
        self.held("uart", c.console, held, lambda r: f"{r} baud", "the fastest tried")

    async def uart_cross(self, c):
        if not await self.hands("uart", f"{c.a} and {c.b}", READY):
            return
        held = {(c.a, c.b): [], (c.b, c.a): []}
        for baud in sorted({c.baud, *c.bauds}):
            status = "FAIL" if baud <= c.baud else "INFO"
            for src, dst in held:
                held[src, dst].append((baud, await self.uart_run(src, dst, baud, status)))
        for (src, dst), results in held.items():
            self.held("uart", f"{src} to {dst}", results, lambda r: f"{r} baud", "the fastest tried")

    async def uart_path(self, c):
        what = f"{c.console} by {c.route}"
        key = f"{c.route}/{c.console}"
        dev = self.far_ttys.get(key)
        if dev is None and self.ask is None:
            self.report("SKIP", "uart", what, f"needs --far-tty {key}=DEV, {c.port}, or someone with a terminal on it")
            return
        if dev is not None:
            try:
                os.close(os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK))
            except OSError as e:
                self.report("FAIL", "uart", what, f"{dev}: {e.strerror}")
                return
        found = await self.sh.mux(c.mux)
        if found is None:
            self.report("SKIP", "uart", what, f"has no {c.mux} mux on this build")
            return
        chosen, holder = found
        if holder:
            self.report("SKIP", "uart", what, f"{c.mux} is held by {holder}")
            return
        if dev is not None:  # with nobody at the bench, the tty is taken as set up
            ready = self.ask is None or await self.hands("uart", what, f"With {dev} free, {READY[0].lower() + READY[1:]}")
        else:
            ready = await self.hands("uart", what, f"Plug in {c.port}, and open that tty in a terminal at {c.baud} baud "
                                     f"with local echo off (screen DEV {c.baud}), then press Enter")
        if not ready:
            return
        try:  # the route change too: a reply lost, or Ctrl-C, after the BMC made it
            await self.sh.route(c.mux, c.route)
            if dev is not None:
                held = []
                for baud in sorted({c.baud, *c.bauds}):
                    held.append((baud, await self.tty_run(dev, baud, what, "FAIL" if baud <= c.baud else "INFO")))
                self.held("uart", what, held, lambda r: f"{r} baud", "the fastest tried")
                await self.sh.route(c.mux, c.off)
                await self.tty_cut(dev, c.baud, what, c.off)
                return
            seen = await self.seen("uart", what, "Type a few characters in the terminal: do they come back?")
            if seen is None:
                return
            self.report("PASS" if seen else "FAIL", "uart", what,
                        f"on {c.route} at {c.baud} baud, typed characters {'come' if seen else 'do not come'} back through the loop")
            await self.sh.route(c.mux, c.off)
            seen = await self.seen("uart", what, "Type again: does nothing come back now?")
            if seen is None:
                return
            self.report("PASS" if seen else "FAIL", "uart", what,
                        f"on {c.off}, {'nothing comes back: the mux switches' if seen else 'characters still come back: the mux does not switch'}")
        finally:
            if chosen:
                await self.tidy("uart", what, f"{c.mux} not put back on {chosen}", self.sh.route(c.mux, chosen))

    async def tty_cut(self, dev, baud, what, off):
        """The far tty with the mux put on another route: a pattern sent, nothing must come back."""
        try:
            back, _ = await tty_loopback(dev, baud, bytes(range(256)))
        except CheckError as e:
            self.report("FAIL", "uart", what, f"on {off}: {e}")
            return
        if back == 0:
            self.report("PASS", "uart", what, f"on {off}, nothing back through {dev} at {baud} baud: the mux switches")
        else:
            self.report("FAIL", "uart", what, f"on {off}, {back} bytes back through {dev} at {baud} baud: the mux does not switch")

    async def tty_run(self, dev, baud, what, status):
        """One loop through a tty on this machine at the rate, reported; status is what a loss is.
        Returns whether every byte came back."""
        pattern = bytes(range(256)) * UART_LOOP_PASSES
        try:
            back, wrong = await tty_loopback(dev, baud, pattern)
        except CheckError as e:
            self.report(status, "uart", what, f"at {baud} baud: {e}")
            return False
        if back == len(pattern) and not wrong:
            self.report("PASS", "uart", what, f"at {baud} baud, {back} bytes back through {dev}")
            return True
        self.report(status, "uart", what, f"at {baud} baud, {back} of {len(pattern)} bytes back through {dev}, {wrong} wrong")
        return False

    async def uart_far(self, c):
        what = f"{c.console} and its far tty"
        key = f"{c.route}/{c.console}"
        dev = self.far_ttys.get(key)
        if dev is None:
            self.report("SKIP", "uart", what, f"needs --far-tty {key}=DEV, {c.port}")
            return
        try:
            os.close(os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK))
        except OSError as e:
            self.report("FAIL", "uart", what, f"{dev}: {e.strerror}")
            return
        # With nobody at the bench, the tty is taken as connected
        if self.ask is not None and not await self.hands("uart", what, f"With {dev} connected, {READY[0].lower() + READY[1:]}"):
            return
        out, back = [], []
        for baud in sorted({c.baud, *c.bauds}):
            status = "FAIL" if baud <= c.baud else "INFO"
            out.append((baud, await self.far_send(c, dev, baud, what, status)))
            back.append((baud, await self.far_recv(c, dev, baud, what, status)))
        self.held("uart", f"{c.console} to the tty", out, lambda r: f"{r} baud", "the fastest tried")
        self.held("uart", f"{c.console} from the tty", back, lambda r: f"{r} baud", "the fastest tried")

    async def far_send(self, c, dev, baud, what, status):
        """console send at the rate, the pattern read at the tty, reported; status is what a loss
        is. Returns whether every byte came."""
        wire = len(UART_PATTERN) * 10 / baud
        try:
            async with FarTty(dev, baud) as far:
                out = await self.sh.run(f"console send {c.console} {baud} {UART_LOOP_BYTES} {UART_LOOP_PASSES}",
                                        timeout=CMD_TIMEOUT + 2 * wire)
                # The last bytes are off the wire once the command returns; the USB's latency remains
                got = await far.read(len(UART_PATTERN), asyncio.get_running_loop().time() + 1)
        except LinkLost:
            raise
        except CheckError as e:
            self.report(status, "uart", what, f"at {baud} baud, to the tty: {e}")
            return False
        m = next((m for m in map(UART_SEND.match, out) if m), None)
        not_put_back = any("could not put" in line for line in out)
        if m is None or not_put_back:
            self.report("FAIL" if m or not_put_back else status, "uart", what,
                        f"at {baud} baud, to the tty: {' / '.join(out) if out else 'no answer'}")
            return False
        sent = int(m.group(2))
        wrong = wrong_bytes(got, UART_PATTERN)
        if sent == len(UART_PATTERN) == len(got) and not wrong:
            self.report("PASS", "uart", what, f"at {baud} baud, {sent} bytes to the tty")
            return True
        short = f"{sent} of {len(UART_PATTERN)} bytes sent, " if sent != len(UART_PATTERN) else ""
        self.report(status, "uart", what, f"at {baud} baud, {short}{len(got)} of {sent} bytes at the tty, {wrong} wrong")
        return False

    async def far_recv(self, c, dev, baud, what, status):
        """console recv at the rate, the pattern written at the tty while it waits, reported; status
        is what a loss is. Returns whether every byte came."""
        wire = len(UART_PATTERN) * 10 / baud
        timeout_ms = int(2000 + 1000 * wire)

        async def feed(far):
            await far.write(UART_PATTERN, asyncio.get_running_loop().time() + 2 + 4 * wire)

        try:
            async with FarTty(dev, baud) as far:
                out = await self.sh.run(f"console recv {c.console} {baud} {UART_LOOP_BYTES} {UART_LOOP_PASSES} {timeout_ms}",
                                        timeout=CMD_TIMEOUT + timeout_ms / 1000 + 2 * wire, meanwhile=feed(far),
                                        ready=r"^\S+ at \d+ baud: waiting\r?$")
        except LinkLost:
            raise
        except CheckError as e:
            # The tty's side failing leaves console recv waiting out its timeout: its prompt first,
            # or the next command goes to a shell that is still busy
            try:
                await self.sh.run(None, timeout=CMD_TIMEOUT + timeout_ms / 1000)
            except CheckError:
                pass
            self.report(status, "uart", what, f"at {baud} baud, from the tty: {e}")
            return False
        m = next((m for m in map(UART_RECV.match, out) if m), None)
        not_put_back = any("could not put" in line for line in out)
        if m is None or not_put_back:
            self.report("FAIL" if m or not_put_back else status, "uart", what,
                        f"at {baud} baud, from the tty: {' / '.join(out) if out else 'no answer'}")
            return False
        _, want, back, wrong = (int(x) for x in m.groups()[:4])
        errors = m.group(5) or ""
        if back == want and not wrong and not errors:
            self.report("PASS", "uart", what, f"at {baud} baud, {back} bytes from the tty")
            return True
        self.report(status, "uart", what, f"at {baud} baud, {back} of {want} bytes from the tty, {wrong} wrong{errors}")
        return False

    async def uart_run(self, src, dst, baud, status):
        """One console loop at the rate, from src to dst, reported; status is what a loss is.
        Returns whether every byte came back."""
        what = src if src == dst else f"{src} to {dst}"
        wire = UART_LOOP_BYTES * UART_LOOP_PASSES * 10 / baud  # seconds on the wire, the ISR filling the FIFO
        out = await self.sh.run(f"console loop {src} {baud} {UART_LOOP_BYTES} {dst} {UART_LOOP_PASSES}",
                                timeout=CMD_TIMEOUT + 4 * wire)
        m = next((m for m in map(UART_LOOP.match, out) if m), None)
        not_put_back = any("could not put" in line for line in out)
        if m is None or not_put_back:
            # A rate not put back leaves the console wrong whatever the pattern did: a failure at any rate
            self.report("FAIL" if m or not_put_back else status, "uart", what,
                        f"at {baud} baud: {' / '.join(out) if out else 'no answer'}")
            return False
        _, sent, back, wrong = (int(x) for x in m.groups()[:4])
        errors = m.group(5) or ""
        asked = UART_LOOP_BYTES * UART_LOOP_PASSES
        if sent == asked and back == sent and not wrong and not errors:
            self.report("PASS", "uart", what, f"at {baud} baud, {sent} bytes back")
            return True
        short = f"{sent} of {asked} bytes sent, " if sent != asked else ""
        self.report(status, "uart", what, f"at {baud} baud, {short}{back} of {sent} bytes back, {wrong} wrong{errors}")
        return False

    # The host power sequence: the shell's power on and off, and what the pins, the log and the
    # PMICs say at each stage

    async def power(self, c):
        await self.release()  # the sequence runs from nothing
        state = await self.sh.value("power state")
        if not state.endswith(": off"):
            self.report("SKIP", "power", "power on", f"not tried: {state.lower()}; power the host off first")
            return
        if not await self.power_pins(c, "idle", reset=1, goods=0, outs=0):
            self.report("SKIP", "power", "power on", "not tried: the idle pins are wrong, and the rails must "
                        "not ramp against a handshake that is already high")
            return
        if not await self.hands("power", "power on", f"{READY}: the host rails power on"):
            return
        pmic = c.pmic is not None and await self.ask(f"{c.pmic.need}?", question=True) == "y"
        try:
            await self.power_stages(c, pmic)
        finally:
            # Powered off whatever the stages did, and before anything else that could fail: a power
            # on that failed and backed out can leave a rail's enable asserted while the state reads
            # off, and power off is the sequencer's retry; already off, it does nothing and says nothing
            try:
                out = await self.sh.run("power off", timeout=POWER_TIMEOUT)
            except LinkLost:
                raise
            except CheckError as e:
                out = [str(e)]
            if out:
                self.report("FAIL", "power", "power off", f"at the end: {' / '.join(out)}")

    async def power_stages(self, c, pmic):
        """Power on and read each stage, trip or power off, and read again."""
        logs = await self.power_logs(c, "power on")
        if logs is None:
            return
        self.power_steps(c, logs)
        for _, msg in logs:
            if msg.endswith("asserted at reset release"):
                self.report("INFO", "power", "power on", f"{msg}: the shifter's pull-up with no SoC driving it")
        await self.power_pins(c, "on", reset=0, goods=1, outs=1)
        if pmic:
            await self.power_pmic(c, "on", True)
            await self.power_telemetry(c, "on")
        for what, where, want in c.measure:
            seen = await self.seen("power", what, f"Measure {where} with the host on: is it {want}?")
            if seen is not None:
                self.report("PASS" if seen else "FAIL", "power", what, f"{where} is {'' if seen else 'not '}{want}")
        off = await self.power_fault(c)
        if not off and await self.power_logs(c, "power off") is None:
            return
        await self.power_pins(c, "off", reset=1, goods=0, outs=0)
        if pmic:
            await self.power_pmic(c, "off", False)
            await self.power_telemetry(c, "off")

    async def power_logs(self, c, cmd):
        """Run power on or off and return the sequencer's log as (seconds, message), or None with
        a FAIL result when the shell or the log says it did not happen."""
        want = f"System Power State changed to: {cmd.split()[1].upper()}"
        self.sh.take_logs()
        out = await self.sh.run(cmd, timeout=POWER_TIMEOUT)
        await self.settle()
        logs = [(t, msg) for t, module, msg in filter(None, map(log_entry, self.sh.take_logs())) if module == c.module]
        if out or not any(msg == want for _, msg in logs):
            said = out + [msg for _, msg in logs if "fail" in msg or " good " in msg]
            self.report("FAIL", "power", cmd, " / ".join(said) if said else f"did not log '{want}'")
            return None
        self.report("PASS", "power", cmd, f"logged '{want}'")
        return logs

    async def settle(self):
        """The BMC's log is deferred: its thread writes a line out within a second of it, or
        once ten are waiting, so the tail of a command's log can follow the prompt. Wait, and
        read what came."""
        await asyncio.sleep(1.2)
        await self.sh.run("")

    def power_steps(self, c, logs):
        """The sequencer's step log against the expected order, with the time each step took."""
        steps = step_gaps(logs)
        if not steps:
            self.report("FAIL", "power", "power on", "logged no steps, so the order is not checked: the sequencer's "
                        "debug log is off or lost; the board validation build compiles it in (CONFIG_APP_BOARD_TEST), "
                        "and over the network it needs an image built with "
                        "CONFIG_LOG_RUNTIME_DEFAULT_LEVEL=4, or --tty")
            return
        names = [name for name, _ in steps]
        if names != c.steps:
            self.report("FAIL", "power", "power on", f"logged the steps {', '.join(names)}; expected {', '.join(c.steps)}")
            return
        gaps = ", ".join(f"{name} +{ms} ms" for name, ms in steps)
        self.report("PASS", "power", "power on", f"logged its {len(steps)} steps in order: {gaps}")

    async def power_pins(self, c, stage, reset, goods, outs):
        """Read the reset, power goods and handshakes, and say which are not as the stage wants."""
        wrong = []
        for pins, want in ((c.goods, goods), (c.outs, outs)):
            for pin in pins:
                level = await self.sh.get(pin)
                if level != want:
                    wrong.append(f"{pin} reads {level}")
        level = await self.sh.get(c.reset)
        if level != reset:
            wrong.append(f"{c.reset} reads {level}")
        also = ""
        for pin in [*c.also, c.fault]:
            also += f"; {pin} reads {await self.sh.get(pin)}"
        if wrong:
            self.report("FAIL", "power", "pins", f"{STAGE[stage]}: {', '.join(wrong)}, wanting reset {reset}, goods {goods}, "
                        f"handshakes {outs}{also}")
        else:
            self.report("PASS", "power", "pins", f"{STAGE[stage]}: reset {'asserted' if reset else 'released'}, "
                        f"{len(c.goods)} power goods {'high' if goods else 'low'}, handshakes {'high' if outs else 'low'}{also}")
        return not wrong

    async def power_pmic(self, c, stage, on):
        """Read each PMIC's status register and judge it for the host being on or off."""
        bad, said = [], []
        for what, addr, reg, judge, required in c.pmic.reads:
            try:
                data = await self.sh.hexdump(f"i2c read {c.pmic.bus} {addr:02x} {reg} 1")
            except CheckError:
                (bad if required else said).append(f"{what} no answer")
                continue
            ok, text = judge(data[0], on)
            (said if ok else bad).append(f"{what} {text}")
        self.report("FAIL" if bad else "PASS", "power", "PMICs", f"{STAGE[stage]}: " + "; ".join(bad + said))

    async def power_telemetry(self, c, stage):
        """Read each PMIC reading the stage has, and judge it against its range for the stage."""
        for g in c.pmic.telemetry:
            if stage not in g.stages:
                continue
            what = f"{g.what}, {STAGE[stage]}"
            try:
                data = await self.sh.hexdump(f"i2c read {c.pmic.bus} {g.addr:02x} {g.reg} {g.count:x}")
            except CheckError as e:
                self.report("FAIL" if g.required else "INFO", "power", "telemetry", f"{what}: no answer ({e})")
                continue
            value = g.decode(data)
            if value is None:
                self.report("FAIL", "power", "telemetry", f"{what}: read {readable(data)}, not a reading")
                continue
            span = g.on if stage == "on" else g.off
            seen = f"{what}: {value:.3f} {g.unit}" if abs(value) < 100 else f"{what}: {value:.1f} {g.unit}"
            if span is None:
                self.report("INFO", "power", "telemetry", seen)
            elif span[0] <= value <= span[1]:
                self.report("PASS", "power", "telemetry", f"{seen}, within {span[0]:g} to {span[1]:g}")
            else:
                soft = g.soft.get(stage)
                self.report("INFO" if soft else "FAIL", "power", "telemetry",
                            f"{seen}, wanting {span[0]:g} to {span[1]:g}" + (f" ({soft})" if soft else ""))

    async def power_fault(self, c):
        """Trip the fault from its far side: grounded first, since with no SoC the shifter's
        pull-up holds it high and the sequencer acts on a rising edge alone, then driven high.
        Returns whether the host is off afterwards."""
        what = f"{c.fault.signal} trip"
        if self.ask is None:  # --batch: SKIP, nobody there to have put a ground on
            return await self.hands("power", what, f"Ground {c.trip}, then press Enter")
        try:
            # The prompt inside: the ground may be on when it is skipped or Ctrl-C ends it
            if not await self.hands("power", what, f"Ground {c.trip}, then press Enter"):
                return False
            off = await self.power_driven(c, what)
        finally:
            # Not left on, however the trip ended: with the host off the 1.8 V would feed an unpowered
            # shifter, and a ground holds the fault. The pins are read again next, and later checks
            # power the shifter's rails
            await self.power_trip_off(c, what)
        if not off:
            off = await self.power_released(c, what)
        return off

    async def power_trip_off(self, c, what):
        """Have the trip's drive taken off, asked again until it is: the run does not go on with it
        there. A Ctrl-C at the prompt, stdin closed, or a SIGINT from elsewhere, which cancels the
        task, stops the run with a failure that says what may be left. Run from a finally: no return
        from here, which would swallow an exception."""
        text = f"Take the ground or the 1.8 V off {c.trip}, then press Enter"
        while True:
            try:
                if await self.ask(text) == "y":
                    break
            except (KeyboardInterrupt, EOFError, asyncio.CancelledError):  # the last: a SIGINT from elsewhere
                self.report("FAIL", "power", what, f"not confirmed taken off {c.trip}: a ground or 1.8 V left there "
                            "feeds the shifter or holds the fault; take it off before the host or its rails are "
                            "powered again")
                raise
            text = (f"The run does not go on with a ground or 1.8 V on {c.trip}: take it off, then press Enter, "
                    "or Ctrl-C to stop the run")

    async def power_released(self, c, what):
        """The fault's far side let go with the host not tripped, as when the 1.8 V was skipped: the
        shifter's pull-up then gives it its rising edge, which can trip it. Returns whether the host
        is off, waited for, the log's tail too, when the trip was logged."""
        await self.settle()
        logs = [msg for t, module, msg in filter(None, map(log_entry, self.sh.take_logs())) if module == c.module]
        trip = next((msg for msg in logs if msg.endswith("asserted, powering off")), None)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + POWER_TIMEOUT
        while True:
            state = await self.sh.value("power state")
            if trip is None or state.endswith(": off") or loop.time() >= deadline:
                break
            await asyncio.sleep(0.5)
        if not state.endswith(": off"):
            return False
        self.report("INFO", "power", what, f"the host went off once {c.trip} was let go, the pull-up's rising edge: "
                    + (trip or "logged no trip"))
        return True

    async def power_driven(self, c, what):
        """The fault grounded at its far side, then driven high: returns whether the host is off."""
        level = await self.sh.get(c.fault)
        if level:
            self.report("FAIL", "power", what, f"{c.fault.signal} reads 1 with its far side grounded: the drive "
                        "does not reach it")
            return False
        self.report("PASS", "power", what, f"{c.fault.signal} reads 0 with its far side grounded")
        state = await self.sh.value("power state")
        if not state.endswith(": on"):  # a bounce on the way to ground is a rising edge too
            self.report("FAIL", "power", what, f"{state.lower()} once {c.fault.signal} is grounded: tripped on the way?")
            return state.endswith(": off")
        self.sh.take_logs()  # the trip's lines are those from here
        if not await self.hands("power", what, "Now drive it to 1.8 V, then press Enter"):
            return False
        return await self.power_trip(c)

    async def power_trip(self, c):
        """With the fault driven at its far side, see the host powered off: the state read until it is
        off, or POWER_TIMEOUT has passed, then the log once its tail has come. Returns whether the
        host is off afterwards."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + POWER_TIMEOUT
        while True:
            state = await self.sh.value("power state")
            if state.endswith(": off") or loop.time() >= deadline:
                break
            await asyncio.sleep(0.5)
        await self.settle()  # the deferred log: its lines follow the state by up to a second
        times = {msg: t for t, module, msg in filter(None, map(log_entry, self.sh.take_logs())) if module == c.module}
        trip = next((msg for msg in times if msg.endswith("asserted, powering off")), None)
        off = "System Power State changed to: OFF"
        if trip is None or off not in times or not state.endswith(": off"):
            self.report("FAIL", "power", f"{c.fault.signal} trip", f"{state.lower()}; logged: {' / '.join(times) or 'nothing'}")
            return state.endswith(": off")
        self.report("PASS", "power", f"{c.fault.signal} trip", f"{trip}, off {round((times[off] - times[trip]) * 1000)} ms later")
        return True

    # The host rails on an oscilloscope, the operator reading it

    async def scope(self, c):
        await self.release()  # the sequence runs from nothing
        state = await self.sh.value("power state")
        if not state.endswith(": off"):
            self.report("SKIP", "power", "scope", f"not tried: {state.lower()}; power the host off first")
            return
        # The idle pins as the board's power check reads them, the same reason to stop
        power = next((p for table in BOARDS.values() if any(x is c for x in table) for p in table
                      if isinstance(p, Power)), None)
        if power is None:
            self.report("SKIP", "power", "scope", "not tried: no power check on this board to read the idle pins by")
            return
        if not await self.power_pins(power, "idle", reset=1, goods=0, outs=0):
            self.report("SKIP", "power", "scope", "not tried: the idle pins are wrong, and the rails must not ramp "
                        "against a handshake that is already high")
            return
        ref, *others = c.probes
        per_pass = max(1, self.scope_channels - 1)
        groups = [others[i:i + per_pass] for i in range(0, len(others), per_pass)]
        try:
            for n, group in enumerate(groups, 1):
                rails = [ref, *group]
                probes = "; ".join(f"channel {i} on {net} at {where}" for i, (net, _, where) in enumerate(rails, 1))
                if not await self.hands("power", "scope", f"Pass {n} of {len(groups)}: put {probes}; single shot, "
                                        f"triggered on channel 1 rising at {ref[1] / 2:g} V, 200 ms a division; "
                                        "then press Enter"):
                    return
                if not await self.scope_pass(c, rails, n):
                    return
        finally:
            # Powered off whatever the passes did, as the power check does; already off, it says nothing
            try:
                out = await self.sh.run("power off", timeout=POWER_TIMEOUT)
            except LinkLost:
                raise
            except CheckError as e:
                out = [str(e)]
            if out:
                self.report("FAIL", "power", "power off", f"at the end: {' / '.join(out)}")

    async def scope_pass(self, c, rails, n):
        """One set of rails on the scope through power on, power off and the trip. Returns
        whether the host is off and the next pass can go."""
        what = f"rails (pass {n})"
        logs = await self.power_logs(c, "power on")
        if logs is None:
            return False
        steps = step_gaps(logs)
        if steps:
            self.report("INFO", "power", what, "the enables went " + ", ".join(f"{name} +{ms} ms" for name, ms in steps))
        for net, nominal, where in rails if n == 1 else rails[1:]:  # the reference read once
            volts = await self.scope_volts(what, net, nominal, c.tolerance)
            if volts is None:
                return False
        seen = await self.seen("power", what, f"Did the rails rise in order, {c.order}, each once, with no dip or "
                               f"overshoot past {c.tolerance:.0%}?")
        if seen is None:
            return False
        self.report("PASS" if seen else "FAIL", "power", what,
                    f"power on: the rails {'rise' if seen else 'do not rise'} in order, each once, within {c.tolerance:.0%}")
        await self.scope_note(what, "power on")
        if not await self.hands("power", what, "Re-arm the scope, triggered on channel 1 falling, then press Enter"):
            return False
        if await self.power_logs(c, "power off") is None:
            return False
        seen = await self.seen("power", what, f"Did every rail fall, {rails[0][0]} last, about 100 ms after the others, "
                               "and none rise again?")
        if seen is None:
            return False
        self.report("PASS" if seen else "FAIL", "power", what,
                    f"power off: {'every rail falls, ' + rails[0][0] + ' last' if seen else 'the rails do not fall as they should'}")
        await self.scope_note(what, "power off")
        # The trip: the host on again, the fault's far side grounded first, as the power check does,
        # since the shifter's pull-up holds it high and the sequencer acts on a rising edge alone
        if not await self.hands("power", what, f"Move channel 1 to {c.trip}, the trigger on it rising at 0.9 V, 2 ms a "
                                "division; then press Enter"):
            return False
        if await self.power_logs(c, "power on") is None:
            return False
        try:
            # The prompt inside: the ground may be on when it is skipped or Ctrl-C ends it
            if not await self.hands("power", what, f"Ground {c.trip}, then press Enter"):
                return False
            level = await self.sh.get(c.fault)
            if level:
                self.report("FAIL", "power", what, f"{c.fault.signal} reads 1 with its far side grounded: the drive "
                            "does not reach it")
                return False
            state = await self.sh.value("power state")
            if not state.endswith(": on"):
                self.report("FAIL", "power", what, f"{state.lower()} once {c.fault.signal} is grounded: tripped on the way?")
                return False
            self.sh.take_logs()  # the trip's lines are those from here
            if not await self.hands("power", what, "Re-arm the scope, single shot, then drive it to 1.8 V, then press "
                                    "Enter"):
                return False
            off = await self.power_trip(c)
            seen = await self.seen("power", what, f"Did the rails on channels 2 to {len(rails)} fall within a few "
                                   f"milliseconds of the {c.fault.signal} edge?")
            if seen is not None:
                self.report("PASS" if seen else "FAIL", "power", what,
                            f"trip: the rails {'fall' if seen else 'do not fall'} within milliseconds of {c.fault.signal}")
                await self.scope_note(what, "the trip")
            return off
        finally:
            # Not left on, as in the power check: the next pass and the checks after it power the host
            # and the shifter's rails again, and the 1.8 V would feed an unpowered shifter meanwhile
            await self.power_trip_off(c, what)

    async def scope_volts(self, what, net, nominal, tolerance):
        """The rail's settled voltage as the operator reads it off the scope, judged against its
        nominal: the volts, 0 for a reading skipped, or None when the operator skips the check."""
        low, high = nominal * (1 - tolerance), nominal * (1 + tolerance)
        while True:
            text = (await self.ask_line(f"  >> {net}: its settled voltage on the scope, in V [a number, Enter to skip "
                                        "it, or s to skip the check] ")).strip().lower()
            if text in ("s", "skip"):
                self.report("SKIP", "power", what, f"{net} not read")
                return None
            if not text:
                self.report("SKIP", "power", what, f"{net} not read")
                return 0
            try:
                volts = float(text.rstrip("v").strip())
                break
            except ValueError:
                print("  A number of volts, as 1.79")
        if low <= volts <= high:
            self.report("PASS", "power", what, f"{net} settles at {volts:g} V, {nominal:g} V nominal")
        else:
            self.report("FAIL", "power", what, f"{net} settles at {volts:g} V, outside {low:.3g} to {high:.3g} V")
        return volts

    async def scope_note(self, what, when):
        """What the operator saw of the timing, kept as an INFO line when there is anything."""
        note = (await self.ask_line(f"  >> Ramp times, order, or anything else seen at {when} [Enter for nothing] ")).strip()
        if note:
            self.report("INFO", "power", what, f"{when}, seen: {note}")

    # The card slot and the boot flash, through the BMC's writers: every job is typed in the shell, the
    # writes too, of test data that the BMC makes itself

    async def writer(self, cmd, name, write=False):
        """Before a check through a writer, one that writes or not: its status lines, or None with a SKIP
        line where the check does not run. The rails this run holds are released first: a job takes the
        host power lockout itself, which has one holder, and a card is handled with its slot unpowered. A
        job found there is asked to stop and waited for. Then the question of MAY, which a y or an n
        answers for the writer in this run, and --overwrite beforehand."""
        why = self.off.get(cmd) or (self.unfit.get(cmd) if write else None)
        if why:
            self.report("SKIP", cmd, name, why)
            return None
        if self.ask is None and cmd not in self.overwrite:
            self.report("SKIP", cmd, name, f"needs somebody to say that the BMC may start a job, or --overwrite {cmd}, "
                        "which also lets the group's write check OVERWRITE")
            return None
        await self.release()
        out = await self.idle(cmd, name)
        if out is None:
            self.report("SKIP", cmd, name, f"is not on this build: its shell has no {cmd} command")
            return None
        if cmd not in self.overwrite and cmd not in self.may:
            question, until = (text.format(name=name) for text in MAY[cmd])
            ok = await self.seen(cmd, name, question)
            if not ok:
                if ok is False:
                    self.off[cmd] = f"not run: {until}, as answered earlier in this run"
                    self.report("SKIP", cmd, name, until)
                return None
            self.may.add(cmd)
        self.sh.take_logs()  # what the BMC logs from here on is this check's
        return out

    async def idle(self, cmd, name, abort=True):
        """The writer with no job: its status lines then, or None where the build has no such command. A
        job still there is asked to stop, unless abort is False, and waited for, JOB_WAIT seconds; an
        INFO line says how one that was stopped ended. A CheckError for one that stays: only a reset of
        the BMC ends it, and the rest of both groups is skipped in this run."""
        loop = asyncio.get_running_loop()
        was = end = None
        booted = loop.time() + 30  # a BMC still in its boot says nothing of its writers: ask again until it does
        while True:
            out = await self.sh.run(f"{cmd} status")
            if "must wait for boot to finish" in out and loop.time() < booted:
                await asyncio.sleep(1)
                continue
            if any("command not found" in line for line in out):
                return None
            state = next((m.group(1) for m in map(STATUS.match, out) if m), None)
            if state is None:
                raise CheckError(f"{cmd} status: {' / '.join(out) or 'no answer'}")
            if state == "idle":
                if was and abort:
                    last = next((line for line in out if line.startswith("last job: ")), "no last job")
                    self.report("INFO", cmd, name, f"had a job still {was}: asked to stop; {last}")
                return out
            if end is None:
                was, end = state, loop.time() + JOB_WAIT[cmd]
                print(f"  .. {NOUN[cmd]} {name}: a job is {state}: waiting up to {JOB_WAIT[cmd]} s for it to end",
                      flush=True)
                if abort:
                    await self.sh.run(f"{cmd} abort")
            elif loop.time() >= end:
                self.off["sd"] = self.off["nor"] = (f"not run: a job is stuck in the BMC ({cmd} status: {state}), "
                                                    "which keeps host power locked out: reset the BMC")
                raise CheckError(f"a job is stuck in the BMC, {state}: only a reset of the BMC ends it, and until "
                                 f'then host power on is refused; docs/{cmd}-slt.md, "If a job is stuck", has '
                                 "the order to do it in")
            await asyncio.sleep(1)

    async def probe(self, cmd, name):
        """One sd probe or nor probe, which returns when the job is over: (what answered, None), or (None,
        the BMC's words for a job that failed or was not taken)."""
        try:
            out = await self.sh.run(f"{cmd} probe", timeout=PROBE_WAIT)
            if any("still running" in line for line in out):  # the shell gave the job 30 s: a card that sends no data
                out = await self.idle(cmd, name, abort=False)
        except (KeyboardInterrupt, asyncio.CancelledError):
            print(f"  .. stopped: the BMC's probe may still be running{', the slot powered' if cmd == 'sd' else ''}: "
                  f"`{cmd} status` in its shell says idle once it is over", flush=True)
            raise
        why = next((m.group(1) for m in map(NOT_DONE.search, out) if m), None)
        found = next((m.group(1) for m in map(FOUND.match, out) if m), None)
        if why is None and found is None:
            now = await self.sh.run(f"{cmd} status")
            if "last job: none" in now or "must wait for boot to finish" in now:  # only a boot forgets the job
                raise CheckError("the BMC reset during the probe: it knows of no job any more "
                                 f"(scripts/bringup/test-{cmd}.py --explain reset)")
            raise CheckError(f"{cmd} probe: {' / '.join(out) or 'no answer'}")
        return (None, why) if why else (found, None)

    async def failed(self, cmd, words, step=""):
        """What follows the BMC's words in a FAIL line: where they are explained, and what the BMC logged
        meanwhile, each line once, the first two and the last two, as test-sd.py shows them."""
        try:
            await self.settle()
        except LinkLost:
            raise
        except CheckError:  # no shell just now, as after a reset: the words are reported all the same
            pass
        # The web server's lines are about its clients, not about the card or the flash
        said = list(dict.fromkeys(e[2] for line in self.sh.take_logs()
                                  if (e := log_entry(line)) and not e[1].startswith("wallabmc_http")
                                  and ("<err>" in line or "<wrn>" in line or TROUBLE.search(e[2]))))
        said = said[:2] + said[2:][-2:]
        return explained(cmd, words, step) + (f"; the BMC logged: {' / '.join(said)}" if said else "")

    async def agreed(self, cmd, name, loss):
        """Leave to overwrite: the word yes, typed at a terminal, or --overwrite. A key pressed by habit must
        not start it. False, with a SKIP line, without it."""
        if cmd in self.overwrite:
            return True
        answer = await self.ask(f"{loss} of the BMC on {self.sh.link.name} IS OVERWRITTEN with test data: "
                                "overwrite it?", word="yes")
        if answer == "y":
            return True
        self.report("SKIP", cmd, name, "not overwritten: " + (
            "not agreed to" if answer == "s" else f"there is no terminal to agree at, and no --overwrite {cmd}"))
        return False

    async def fill(self, cmd, size, pattern, seed, doing):
        """One write of test data that the BMC makes itself, typed as sd fill or nor fill and followed in
        the writer's status until it is over: (the last job's line, the seconds it took). Its CRC-32 must
        be that of test_data() of test-sd.py, which makes the same bytes. A CheckError with the BMC's
        words for a job that was not taken or that failed."""
        loop = asyncio.get_running_loop()
        want = f"crc32 {zlib.crc32(kit('test-sd').test_data(pattern, size, seed)):08x}"
        words = f"{cmd} fill {size} {pattern}" + (f" {seed}" if pattern in ("random", "named") else "")
        print(f"  .. {NOUN[cmd]} {doing}", flush=True)
        began = loop.time()
        try:
            out = await self.sh.run(words, timeout=PROBE_WAIT)
        except LinkLost:
            raise
        except CheckError as e:  # the shell went away: open it again for the cleanup, which ends a job begun
            self.down = True
            await self.sh.reopen(60)  # a LinkLost ends the run, as after any reset
            self.down = False
            raise CheckError(f"{e}; the shell is open again, and the command is not typed again") from None
        except (KeyboardInterrupt, asyncio.CancelledError):
            # The shell may still be in the command, which waits up to 30 s for the job to start: the
            # cleanup's status and abort would queue behind it and time out, and the write go on after
            # the run. An Enter's prompt first, which comes once the command is over, or at once if
            # it was never sent; a second Ctrl-C quits without it
            print(f"  .. stopped: waiting up to {PROBE_WAIT} s for the BMC's shell to have started the job, so "
                  "that it can be ended", flush=True)
            try:
                await self.sh.run("", timeout=PROBE_WAIT)
            except CheckError:  # the cleanup says what it finds
                pass
            raise
        m = next(filter(None, map(FILL_FAILED.search, out)), None)
        if m:
            raise CheckError(m.group(1) + (f", {m.group(2)}" if m.group(2) else ""))
        if not any("bytes of test data" in line or "still starting" in line for line in out):
            raise CheckError(f"{words}: {' / '.join(out) or 'no answer'}")
        while True:
            if loop.time() - began > WRITE_WAIT:
                raise CheckError(f"nothing more: it did not end in {WRITE_WAIT} s")
            await asyncio.sleep(1)
            try:
                out = await self.sh.run(f"{cmd} status")
            except LinkLost:
                raise
            except CheckError:  # the shell went away, as when the BMC resets
                self.down = True
                await self.sh.reopen(60)  # a LinkLost ends the run, as after any reset
                self.down = False
                out = await self.sh.run(f"{cmd} status")
            if "last job: none" in out or "must wait for boot to finish" in out:  # only a boot forgets the job
                raise CheckError("the BMC reset during the write: it knows of no job any more")
            state = next((m.group(1) for m in map(STATUS.match, out) if m), None)
            if state is None:
                raise CheckError(f"{cmd} status: {' / '.join(out) or 'no answer'}")
            if state.endswith("(stalled)"):
                raise CheckError(f"the job has not moved for 15 s: {cmd} status says {state}")
            if state == "idle":
                break
        last = next((line.removeprefix("last job: ") for line in out if line.startswith("last job: ")), "nothing")
        m = FILL_FAILED.match(last)
        if m:
            raise CheckError(m.group(1) + (f", {m.group(2)}" if m.group(2) else ""))
        if not last.startswith("ok, ") or want not in last:
            raise CheckError(f"{last}, where test-sd.py's test data has {want}")
        return last, loop.time() - began

    async def card_probe(self, c):
        if await self.writer("sd", c.name) is None:
            return
        self.off["sd"] = "not run: this run's probe of the card failed"  # until it has passed
        cards = []
        for i in range(c.times):
            found, why = await self.probe("sd", c.name)
            if why:
                self.report("FAIL", "sd", c.name, f"probe {i + 1} of {c.times}: the BMC says: {why}"
                            f"{await self.failed('sd', why)}")
                # The card detect check says more about a card that is not seen or does not answer, so it
                # still runs behind those; behind any other failure nothing more of the group runs
                if why in ("no card", "card init failed"):
                    del self.off["sd"]
                    self.unfit["sd"] = f"not run: this run's probe of the card failed: {why}"
                else:
                    self.off["sd"] += f": {why}"
                return
            cards.append(found)
        detect = await self.card_detected()
        if len(set(cards)) != 1:
            self.report("FAIL", "sd", c.name, f"the card's size changed from probe to probe: {'; '.join(cards)} "
                        "(scripts/bringup/test-sd.py --explain read)")
        else:
            del self.off["sd"]
            self.report("PASS", "sd", c.name, f"answers {c.times} probes: a card of {cards[0]} each time, " +
                        (f"card detect reads {detect}" if detect else "this image reads no card detect"))

    async def card_detected(self):
        """What the last job read on card detect, 0 or 1 as sd status prints it; None on an image that
        reads none."""
        return next((m.group(1) for m in map(DETECT.match, await self.sh.run("sd status")) if m), None)

    async def card_detect(self, c):
        """The verdicts of test-sd.py's detect, from one probe with the card out and two with it back."""
        if await self.writer("sd", c.name) is None:
            return
        if not await self.hands("sd", c.name, f"Take the card out of slot {c.name}, then press Enter"):
            return
        found, out = await self.probe("sd", c.name)
        out_detect = await self.card_detected()
        if found:
            self.report("FAIL", "sd", c.name, "a card answered with the card to be out: was it out when Enter was "
                        "pressed? Nothing is said of card detect")
        elif out not in ("no card", "card init failed"):
            self.report("FAIL", "sd", c.name, f"with the card out, the BMC says: {out}{await self.failed('sd', out)}")
        elif out == "no card":
            self.report("PASS", "sd", c.name, f"with the card out, card detect reads {out_detect} and the job stops "
                        "at no card")
        # Asked whatever was found: the check that follows wants a card
        if not await self.hands("sd", c.name, f"Put the card back into slot {c.name}, then press Enter"):
            return
        if out not in ("no card", "card init failed"):
            return
        # A card pushed into a socket can reset the BMC, and a driver fresh from a boot proves nothing
        # about one that has failed an init
        try:
            status = await self.sh.run("sd status")
        except LinkLost:
            raise
        except CheckError:
            await self.sh.reopen(60)
            status = await self.sh.run("sd status")
        if "last job: none" in status or "must wait for boot to finish" in status:
            self.report("FAIL", "sd", c.name, "the BMC reset when the card was put back: it knows of no job any more "
                        "(scripts/bringup/test-sd.py --explain reset)")
            return
        self.sh.take_logs()  # what the BMC logged with the card out is not what it logs now
        for _ in range(2):
            found, back = await self.probe("sd", c.name)
            if back:
                break
        back_detect = await self.card_detected()
        if out_detect is None and back_detect is None and not back:
            self.report("SKIP", "sd", c.name, "this image reads no card detect: with the card out the BMC says card "
                        "init failed, with it back the card initialises twice")
        elif out == "card init failed" and back == "no card":
            self.report("FAIL", "sd", c.name, "card detect reads the wrong way round: with the card out the BMC went "
                        "on and failed to initialise a card, with it in the BMC says no card "
                        "(scripts/bringup/test-sd.py --explain detect)")
        elif out == "card init failed" and out_detect is not None:
            self.report("FAIL", "sd", c.name, f"with the card out, card detect still reads {out_detect}: the BMC went "
                        "on and failed to initialise a card (scripts/bringup/test-sd.py --explain detect)")
        elif back:
            self.report("FAIL", "sd", c.name, f"with the card back in, the BMC says: {back}{await self.failed('sd', back)}")
        else:
            self.report("PASS", "sd", c.name, f"with the card back in, card detect reads {back_detect} and the card "
                        f"initialises twice: {found}")

    async def card_write(self, c):
        if await self.writer("sd", c.name, write=True) is None or not await self.agreed(
                "sd", c.name, f"EVERYTHING ON THE CARD IN SLOT {c.name}"):
            return
        images = [(f"pattern {name}, 1 MiB", MIB, pattern, seed) for name, pattern, seed in SD_PATTERNS]
        images.append((f"image of {c.mib} MiB", c.mib * MIB, "named", c.mib))
        good, sent = 0, False  # the images that went well, and whether the data of one reached the card
        try:
            for i, (what, size, pattern, seed) in enumerate(images):
                if i == len(SD_PATTERNS) and good < i:
                    # Some patterns pass and others do not: single data lines, which the kit explains
                    self.report("INFO", "sd", c.name, f"{good} of {i} patterns were written and read back" + (
                        ": those that fail say what the data lines cannot carry (scripts/bringup/test-sd.py "
                        "--explain pattern)" if good else "") + "; the image is not written")
                    break
                try:
                    last, took = await self.fill("sd", size, pattern, seed, f"{c.name}: {what}")
                except LinkLost:
                    self.report("INFO", "sd", c.name, "may hold part of an image, with zeros in its first sector, if "
                                "the write had begun: write the card again before the SoC boots from it")
                    raise
                except CheckError as e:
                    self.report("FAIL", "sd", c.name, f"{what}: the BMC says: {e}{await self.failed('sd', str(e))}")
                    if not str(e).startswith(DATA_ERRORS):
                        break  # not the data's: the next image would say the same
                    sent = True
                    continue
                good, sent = good + 1, True
                self.report("PASS", "sd", c.name, f"{what} written and read back in {took:.0f} s: {last}")
            if good == len(images):
                self.report("INFO", "sd", c.name, "holds an image that names itself: scripts/bringup/test-sd.py "
                            "--check-card DEV compares the card with it in another reader (docs/sd-slt.md, step 4); "
                            "write the card again before the SoC boots from it")
            elif sent:
                self.report("INFO", "sd", c.name, "holds test data, with zeros in its first sector where a write "
                            "did not end well: write the card again before the SoC boots from it")
            else:
                self.report("INFO", "sd", c.name, "may hold part of the test data, with zeros in its first sector, if the "
                            "write had begun: write the card again before the SoC boots from it")
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("  .. stopped: the card may hold test data, with zeros in its first sector where a write did not "
                  "end; " + ("no shell is left to end the BMC's job through" if self.down else "the BMC's job is "
                             "being ended") + ", and a second Ctrl-C quits and keeps nothing of this run", flush=True)
            raise
        finally:
            if not self.down:  # with no shell nothing can be asked to stop
                await self.tidy("sd", c.name, "its job not ended", self.idle("sd", c.name))

    async def flash_probe(self, c):
        out = await self.writer("nor", c.name)
        if out is None:
            return
        fresh = "last job: none" in out  # no job since the BMC booted
        # As test-nor.py takes it: the status names a flash once a job has reached one, until the next job
        # starts. With none named, the first probe here may be the job that starts the BMC's flash driver
        first = not any(map(FOUND.match, out))
        # Until the board's own part has answered: as test-nor.py, which ends its run at any other answer
        self.unfit["nor"] = "not run: this run's probe of the flash failed"
        found = [await self.probe("nor", c.name) for _ in range(c.times)]
        answers, whys = [a for a, _ in found], [w for _, w in found]
        if all(a == c.answer for a in answers):
            del self.unfit["nor"]
            self.report("PASS", "nor", c.name, f"answers {c.times} probes: {c.answer} each time" +
                        ("; the first was the flash writer's first job since the BMC booted" if fresh else ""))
        elif whys[0] and len(set(whys)) == 1:
            self.report("FAIL", "nor", c.name, f"the BMC says: {whys[0]}, {c.times} times"
                        f"{await self.failed('nor', whys[0])}")
            self.unfit["nor"] = f"not run: this run's probe of the flash failed: {whys[0]}"
        elif first and whys[0] == "no flash" and answers[1] and len(set(answers[1:])) == 1:
            self.report("FAIL", "nor", c.name, "no flash answered the first probe, before which the BMC's status "
                        f"showed no job that had reached the flash, and the next {c.times - 1} found {answers[1]} "
                        "(scripts/bringup/test-nor.py --explain cold)")
            if answers[1] == c.answer:
                del self.unfit["nor"]  # the flash driver has started, and the board's part answers
            else:
                self.unfit["nor"] = f"not run: this run's probe found another part than this board's: {answers[1]}"
        elif answers[0] and len(set(answers)) == 1:
            self.report("FAIL", "nor", c.name, f"answers {answers[0]}, {c.times} times: this board's part answers "
                        f"{c.answer} (scripts/bringup/test-nor.py --explain part)")
            self.unfit["nor"] = f"not run: this run's probe found another part than this board's: {answers[0]}"
        else:
            said = "; ".join(a or f"the BMC says: {w}" for a, w in found)
            self.report("FAIL", "nor", c.name, f"did not answer the same way each time: {said} "
                        "(scripts/bringup/test-nor.py --explain unstable)")

    async def flash_write(self, c):
        if await self.writer("nor", c.name, write=True) is None or not await self.agreed(
                "nor", c.name, "THE WHOLE BOOT FLASH"):
            return
        # The check that probes may not be of this run, or have passed in an earlier one: nothing goes to a
        # flash that has not just answered as the board's part, whose sectors the passes would not be
        found, why = await self.probe("nor", c.name)
        if found != c.answer:
            self.report("SKIP", "nor", c.name, "not run: its probe " + (
                f"of the flash failed: {why}{explained('nor', why)}" if why else
                f"found another part than this board's: {found} (scripts/bringup/test-nor.py --explain part)"))
            return
        size = c.mib * MIB
        passes = (("zero", "00 in every sector", "00", 0),
                  ("unique", "data of its own in every page", "random", 1),
                  ("reread", "the same data again", "random", 1),
                  ("erase", "ff in every sector", "ff", 0))
        try:
            for step, what, pattern, seed in passes:
                try:
                    last, took = await self.fill("nor", size, pattern, seed, f"{c.name}: {what}")
                except LinkLost:
                    self.report("INFO", "nor", c.name, "may hold test data, the passes behind this one not run: write "
                                "the boot images with scripts/nor-write.py before the host is powered on")
                    raise
                except CheckError as e:
                    self.report("FAIL", "nor", c.name, f"{what}: the BMC says: {e}"
                                f"{await self.failed('nor', str(e), step)}")
                    break
                m = SECTORS.search(last)
                if m is None:
                    raise CheckError(f"{what}: nor status says: {last}")
                written, unchanged = int(m.group(1)), int(m.group(2))
                if step == "reread" and written:
                    self.report("FAIL", "nor", c.name, f"{what}: {written} sectors differed and were written again "
                                "(scripts/bringup/test-nor.py --explain changed)")
                    break
                if step == "reread":
                    self.report("PASS", "nor", c.name, f"{what}: nothing to write, all {unchanged} sectors hold "
                                "their own")
                elif not written:
                    self.report("INFO", "nor", c.name, f"{what}: every sector held it already, which shows nothing: "
                                f"{unchanged} unchanged")
                else:
                    self.report("PASS", "nor", c.name, f"{what}: {written} sectors written in {took:.0f} s" +
                                (f", {unchanged} held it already" if unchanged else ""))
            else:
                self.report("INFO", "nor", c.name, "is blank: write the boot images with scripts/nor-write.py before "
                            "the host is powered on")
                return
            self.report("INFO", "nor", c.name, "may hold test data, the passes behind this one not run: write the "
                        "boot images with scripts/nor-write.py before the host is powered on")
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("  .. stopped: the boot flash may hold part of the test data: write the boot images before the host "
                  "is powered on; " + ("no shell is left to end the BMC's job through" if self.down else "the BMC's "
                                       "job is being ended") + ", and a second Ctrl-C quits and keeps nothing of this run",
                  flush=True)
            raise
        finally:
            if not self.down:  # with no shell nothing can be asked to stop
                await self.tidy("nor", c.name, "its job not ended", self.idle("nor", c.name))

    # The MCU's reset: the shell gone and back

    async def reset(self, c):
        what = f"{c.button} ({c.signal})"
        # A BMC that boots with auto power-on enabled powers the host on, which a bench with
        # the socket empty or jumpered for the checks above is not set up for
        out = await self.sh.run("config show")
        auto = next((m for m in map(AUTO_POWERON.match, out) if m), None)
        if auto is not None and auto.group(1) != "0":
            self.report("SKIP", "reset", what, "auto power-on is enabled: the BMC would power the host on "
                        "when it boots again; config host auto_poweron disable first")
            return
        if auto is None and not any("command not found" in line for line in out):  # no config, no auto power-on
            self.report("SKIP", "reset", what, f"could not confirm auto power-on is off: config show said "
                        f"{' / '.join(out) or 'nothing'}")
            return
        await self.release()  # a BMC reset drops them anyway, and the lockout with it
        before = await self.uptime()  # read before the prompt: the button may follow Enter at once
        if not await self.hands("reset", what, f"Press Enter, then press {button(c.button, c.looks)} within {RESET_WAIT} s"):
            return
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            try:
                up = await self.uptime()
            except CheckError:  # the shell went away: the reset, and the wait for the boot
                await self.sh.reopen(c.boot)
                up = await self.uptime()
                break
            if up < before:  # reset and back between two reads
                break
            before = up
            if loop.time() - start > RESET_WAIT:
                self.report("FAIL", "reset", what, f"no reset seen within {RESET_WAIT} s: still up {up:.0f} s")
                return
            await asyncio.sleep(0.5)
        since = loop.time() - start
        if up <= since:
            self.report("PASS", "reset", what, f"the BMC booted again: up {up:.1f} s, its shell back {since:.0f} s "
                        "after Enter")
        else:
            self.report("FAIL", "reset", what, f"the BMC is up {up:.0f} s, longer than the {since:.0f} s since Enter: "
                        "not reset")

    async def uptime(self, flush=True):
        """The BMC's uptime in seconds, from the kernel shell; flush as Shell.run() takes it."""
        out = await self.sh.run("kernel uptime", flush=flush)
        m = UPTIME.match(out[0]) if len(out) == 1 else None
        if m is None:
            raise CheckError(f"kernel uptime: {' / '.join(out) or 'no answer'}")
        return int(m.group(1)) / 1000

    def missing(self, check):
        """Why a check whose far end is a device on this machine cannot run without it: said before
        the rails are held for nothing. The check's own method says the same when called."""
        key = f"{getattr(check, 'route', '')}/{getattr(check, 'console', '')}"
        if isinstance(check, UartFar) and key not in self.far_ttys:
            return f"needs --far-tty {key}=DEV, {check.port}"
        if isinstance(check, UartPath) and key not in self.far_ttys and self.ask is None:
            return f"needs --far-tty {key}=DEV, {check.port}, or someone with a terminal on it"
        if isinstance(check, I2cFar) and check.bus not in self.far_i2c:
            return f"needs --far-i2c {check.bus}=URL, {check.where}"
        return None

    async def run(self, check):
        kind = KIND_OF[type(check)]
        method = METHOD.get(type(check), kind)
        try:
            rail = getattr(check, "rails", "")
            if self.ask is None and isinstance(check, HANDS_ONLY) and not self.unattended(check):
                self.report("SKIP", kind, describe(check), "needs hands")  # before it touches anything
                return
            missing = self.missing(check)
            if missing:
                self.report("SKIP", kind, describe(check), missing)
                return
            if rail and not await self.hold(rail):
                self.report("SKIP", kind, describe(check), f"needs the rails held up to {rail}")
                return
            await getattr(self, method)(check)
        except LinkLost as e:  # nothing more can run
            self.report("FAIL", kind, describe(check), str(e))
            raise
        except EOFError:  # stdin closed at a prompt: nothing more can be asked
            raise
        except CheckError as e:
            self.report("FAIL", kind, describe(check), str(e))
        except Exception as e:  # a fault in a check must not end the run: say so, and go on
            self.report("FAIL", kind, describe(check), f"{type(e).__name__}: {e}")


# The checks that are all the operator's doing: with no operator, --batch, they ask for nothing
# One whose far end is a device named on the command line runs without them: Tester.unattended()
HANDS_ONLY = (Switch, Drive, Watch, Bench, Loop, External, EepromWrite, JtagLoop, UartLoop, UartCross, Scope, Reset,
              CardDetect, I2cLoop, I2cLoopTarget)

KIND_OF = {Read: "read", Sensor: "sensor", Hse: "clock", Lse: "clock", MuxLines: "mux", Switch: "switch", Drive: "drive", Watch: "drive", Bench: "drive",
           Loop: "loop", External: "external",
           I2cBus: "i2c", I2cAlert: "i2c", I2cFar: "i2c", Eeprom: "eeprom", EepromWrite: "eeprom", JtagLoop: "jtag",
           UartLoop: "uart",
           UartCross: "uart", UartPath: "uart", UartFar: "uart", Power: "power", Scope: "power", Reset: "reset",
           CardProbe: "sd", CardDetect: "sd", CardWrite: "sd", FlashProbe: "nor", FlashWrite: "nor", I2cLoop: "i2c",
           I2cLoopTarget: "i2c"}
# The Tester method that runs a check, where it is not the group's name
METHOD = {Hse: "hse", Lse: "lse", MuxLines: "mux_lines", Watch: "watch", Bench: "bench", I2cAlert: "i2c_alert", I2cFar: "i2c_far",
          EepromWrite: "eeprom_write", Scope: "scope", UartCross: "uart_cross", UartPath: "uart_path",
          UartFar: "uart_far", CardProbe: "card_probe", CardDetect: "card_detect", CardWrite: "card_write",
          FlashProbe: "flash_probe", FlashWrite: "flash_write", I2cLoop: "i2c_loop",
          I2cLoopTarget: "i2c_loop_target"}


def ntp_said():
    """What this computer's clock is worth, which the HSE check is against: NTP's word through
    timedatectl as a sentence and a space, or nothing where it cannot say."""
    try:
        sync = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    if sync == "yes":
        return "This computer's clock is NTP-synchronised. "
    if sync == "no":
        return "This computer's clock is not NTP-synchronised, and may be tens of ppm off itself. "
    return ""


def ppm_num(ppm):
    """A ppm figure as the clock checks give it: whole, or to a tenth below 10."""
    return f"{ppm:.0f}" if ppm >= 10 else f"{ppm:.1f}"


def ppm_off(ppm):
    """An error in ppm in words: 0.3 ppm fast."""
    return f"{ppm_num(abs(ppm))} ppm {'slow' if ppm < 0 else 'fast'}"


def connect(link):
    """What to do with a connection, (x, y)."""
    return f"Connect {link[0]} to {link[1]}"


def named(pin):
    """The pin with its signal: PD10 (STM32_ID0)."""
    return f"{pin.name} ({pin.signal})" if pin.signal else pin.name


def title(check):
    """What a check tests, in a few words: the detail is in the check's class docstring, and in
    docs/board-test.md."""
    if isinstance(check, Read):
        pull = {"u": " with pull-up", "d": " with pull-down"}.get(check.flags, "")
        return f"input {named(check.pin)}{pull}, " + ("reported" if check.expect is None else f"expected {check.expect}")
    if isinstance(check, Sensor):
        return f"sensor {check.name}"
    if isinstance(check, Hse):
        return f"crystal {check.name} against this computer's clock"
    if isinstance(check, Lse):
        return f"LSE crystal {check.name} started and measured"
    if isinstance(check, MuxLines):
        return f"mux {check.mux} select lines"
    if isinstance(check, Switch):
        return f"switch {check.name}"
    if isinstance(check, Drive):
        return f"GPIO {named(check.pin)} driven high and low"
    if isinstance(check, Watch):
        return f"GPIO {named(check.pin)} watched"
    if isinstance(check, Bench):
        return check.name
    if isinstance(check, Loop):
        return f"GPIO {named(check.a)} and {named(check.b)} connected" + (f" {check.via}" if check.via else "")
    if isinstance(check, External):
        return f"input {named(check.pin)} driven from {check.bridge}"
    if isinstance(check, I2cBus):
        return f"I2C bus {check.bus} ({check.name})"
    if isinstance(check, I2cAlert):
        return f"{check.name} alert on {named(check.pin)}"
    if isinstance(check, I2cFar):
        return f"I2C bus {check.bus} ({check.name}) from its far end"
    if isinstance(check, I2cLoop):
        return f"I2C bus {check.scan.bus} ({check.scan.name}) looped"
    if isinstance(check, I2cLoopTarget):
        return f"I2C bus {check.bus} ({check.name}) looped to the BMC's target on {check.target_bus}"
    if isinstance(check, Eeprom):
        return f"EEPROM {check.dev} ({check.name}) read at both ends"
    if isinstance(check, EepromWrite):
        return f"EEPROM {check.dev} ({check.name}) last 4 bytes written and made blank again"
    if isinstance(check, JtagLoop):
        return f"JTAG chain {check.chain} looped"
    if isinstance(check, UartLoop):
        return f"console {check.console} looped"
    if isinstance(check, UartCross):
        return f"consoles {check.a} and {check.b} connected"
    if isinstance(check, UartPath):
        return f"console {check.console} by {check.route}"
    if isinstance(check, UartFar):
        return f"console {check.console} with a tty at its far end"
    if isinstance(check, Reset):
        return f"reset button {check.button}"
    if isinstance(check, Power):
        return f"{check.name} on and off"
    if isinstance(check, Scope):
        return f"{check.name} on the scope"
    if isinstance(check, CardProbe):
        return f"SD slot {check.name} card probed"
    if isinstance(check, CardDetect):
        return f"SD slot {check.name} card detect, the card out and in"
    if isinstance(check, CardWrite):
        return f"SD slot {check.name} card written and read back"
    if isinstance(check, FlashProbe):
        return f"boot flash {check.name} probed"
    if isinstance(check, FlashWrite):
        return f"boot flash {check.name} written and read back, every sector"
    raise TypeError(check)


def steps(check):
    """What the operator does for a check, one step a line, in order; nothing for a check that
    needs no hands. What the script does by itself, the rails held say, is said as it happens.
    A check says what it needs set up, never what the one before it left: the board stays as
    each check's steps put it, so checks with the same set-up come one after the other."""
    out = []
    if isinstance(check, Read):
        if check.hold:
            out.append(f"Leave {button(check.hold, check.looks)} released until asked")
            out.append(f"Hold {check.hold} when asked, and let it go once its reading prints (held ten seconds, "
                       "it clears the BMC's settings and reboots it)")
    elif isinstance(check, MuxLines):
        if check.at:
            out.append(f"Put a meter on {', then '.join(check.at)}, as each prompt says")
    elif isinstance(check, Switch):
        out.append(f"Set {check.name} sections {' and '.join(str(n) for n, _, _ in check.sections)} as each prompt says")
        out.append(f"Leave {check.name} at {check.restore} at the end")
    elif isinstance(check, Drive):
        out.append(check.do or f"Put a meter on {check.where}")
    elif isinstance(check, Watch):
        out.append(f"Watch {check.where}")
    elif isinstance(check, Bench):
        out.append(check.do if not check.channel else f"{check.do}, or name the channel with --ftdi {check.channel}=URL "
                   "and it is driven from here")
        out.append(f"Answer: {check.question}")
    elif isinstance(check, Loop):
        out.append(f"Leave {check.ends[0]} and {check.ends[1]} not connected until asked")
        out.append(f"{connect(check.ends)} when asked")
        if check.idle is not None:
            out.append("Take the connection off when asked")
    elif isinstance(check, External):
        out.append(f"Leave {check.where} undriven until asked")
        out.append(f"Drive {check.where} when asked, {check.how}, or name the channel with --ftdi {check.channel}=URL "
                   "and it is driven from here")
    elif isinstance(check, I2cBus):
        if check.need:
            out.append(f"Answer whether {check.need}")
    elif isinstance(check, (I2cLoop, I2cLoopTarget)):
        out.append(f"{check.setup} when asked")
        out.append(f"{check.restore} when asked")
    elif isinstance(check, I2cFar):
        out.append(f"Connect {check.where}")
        out.append(f"Name it with --far-i2c {check.bus}=URL")
        out.append("Take the master off once the check has ended, before the next one wires the same pins")
    elif isinstance(check, EepromWrite):
        out.append("Answer whether its last 4 bytes may be written: a marker, read back, and ff again; n leaves them "
                   "as they are")
        out.append("Leave the BMC's reset and the board's power alone until the check has ended")
    elif isinstance(check, JtagLoop):
        on = None
        for _, _, far in check.lines:
            out.append(f"{connect((far, check.tdo))} when asked" if on is None else
                       f"Disconnect {on} and connect {far} to {check.tdo} when asked")
            on = far
        if check.usb:
            out.append(f"Name {check.usb.where} with --ftdi {check.usb.channel}=URL for each line to be driven from it "
                       f"through {check.usb.mux} on {check.usb.route} too, or drive TDI from it when asked, {check.usb.how}, "
                       "and answer whether TDO followed")
    elif isinstance(check, UartLoop):
        out.append(connect(check.link))
    elif isinstance(check, UartCross):
        out.extend(f"{connect(link)}, and nothing else to either" for link in check.links)
    elif isinstance(check, UartPath):
        out.append(connect(check.link))
        out.append(f"Plug in {check.port}")
        out.append(f"Name that tty with --far-tty {check.route}/{check.console}=DEV and leave it free, or open it in a "
                   f"terminal at {check.baud} baud with local echo off and answer the prompts")
    elif isinstance(check, UartFar):
        out.append("Take the loop's wire off the console's pads first: the tty drives one of them")
        out.append(f"Connect {check.port}")
        out.append("Take the tty off the pads once the check has ended, before the next one wires them")
        out.append(f"Name that tty with --far-tty {check.route}/{check.console}=DEV and leave it free")
    elif isinstance(check, Reset):
        out.append(f"Press {button(check.button, check.looks)} when asked, within {RESET_WAIT} s")
    elif isinstance(check, Power):
        out.append("Turn 12 V on")
        out.append("Put J17 at 2-5")
        out.append("Leave the socket empty, or fit a SoC meant to run")
        if check.pmic:
            out.append(f"Answer whether {check.pmic.need}")
        for what, where, want in check.measure:
            out.append(f"Measure {where} when asked: {want}")
        out.append(f"Ground {check.trip} when asked")
        out.append("Drive it to 1.8 V when asked")
    elif isinstance(check, Scope):
        ref, *others = check.probes
        out.append("Turn 12 V on")
        out.append("Put J17 at 2-5")
        out.append("Leave the socket empty, or fit a SoC meant to run")
        out.append(f"Put the scope's channel 1 on {ref[0]} at {ref[2]}, the trigger, and its other channels on the "
                   f"rails each pass names (--scope-channels says how many): " +
                   ", ".join(f"{net} at {where}" for net, _, where in others))
        out.append("Read each rail's settled voltage off the scope when asked, and say whether the rails rose and fell in order")
        out.append(f"Move channel 1 to {check.trip} for each pass's trip, ground it and drive it to 1.8 V when asked")
    elif isinstance(check, (CardProbe, CardDetect, CardWrite)):
        out.append('Have the answers to questions 1 and 2 of docs/sd-slt.md, "Questions to ask first": each job powers '
                   "part of the host with the SoC in reset, and the first probe leaves the MCU's pull-ups on the "
                   "card's lines until the BMC is reset")
        if isinstance(check, CardProbe):
            out.append(f"Fit a card in slot {check.name} before you answer: the slot has no power then, and this "
                       "check writes nothing")
        elif isinstance(check, CardDetect):
            out.append(f"Take the card out of slot {check.name} when asked: the slot has no power then")
            out.append("Put it back when asked")
        else:
            out.append(f"Have a card of {check.mib} MiB or more in slot {check.name}: EVERYTHING ON IT IS OVERWRITTEN "
                       "with test data")
            out.append(f"Type yes when asked: six patterns of a megabyte, then {check.mib} MiB, about two minutes at "
                       "the rates of the stand-in of docs/sd-nucleo.md")
    elif isinstance(check, (FlashProbe, FlashWrite)):
        out.append('Have the answers to questions 1 and 2 of docs/nor-slt.md, "Questions to ask first": from its first '
                   "probe on, the BMC drives the flash's write-protect pin low and its reset pin high whenever it "
                   "has the flash")
        out.append("If a SoC has run since the board got its power, answer n when asked, cycle the board's power "
                   "after this run and take this check in a run of its own, --only nor: the flash may not answer the "
                   "BMC otherwise")
        if isinstance(check, FlashWrite):
            out.append("Have the host's boot images at hand: THE WHOLE FLASH IS OVERWRITTEN, and left blank")
            out.append("Type yes when asked: four passes over every sector, about twelve minutes at the rates of the "
                       "stand-in of docs/nor-nucleo.md")
            out.append("Keep the host off afterwards until the boot images are written")
    return out


def heading(check):
    """The lines said before a check runs: its title, then what the operator does, one line each."""
    return [f"Test: {title(check)}."] + [f"* {step}" for step in steps(check)]


def describe(check):
    """A check's name, as its result lines say it."""
    if isinstance(check, Bench):
        return check.name
    if isinstance(check, Loop):
        return f"{check.a.name} and {check.b.name}"
    if isinstance(check, UartCross):
        return f"{check.a} and {check.b}"
    if isinstance(check, UartPath):
        return f"{check.console} by {check.route}"
    if isinstance(check, UartFar):
        return f"{check.console} and its far tty"
    if isinstance(check, Switch):
        return f"{check.name} ({check.mux} mux)"
    if isinstance(check, (I2cBus, I2cAlert, I2cFar)):
        return check.bus
    if isinstance(check, (Eeprom, EepromWrite)):
        return check.dev
    if isinstance(check, Power):
        return "power"
    if isinstance(check, Scope):
        return "scope"
    if isinstance(check, Reset):
        return f"{check.button} ({check.signal})"
    if isinstance(check, I2cLoop):
        return check.scan.bus
    if isinstance(check, I2cLoopTarget):
        return check.bus
    if hasattr(check, "pin"):
        return check.pin.name
    for attr in ("name", "mux", "bus", "chain", "console"):
        if hasattr(check, attr):
            return str(getattr(check, attr))
    raise TypeError(check)


# ---------------------------------------------------------------------------
# The boards. Pins are the MCU's; the signal names are the schematics'.

# The SLT's console UARTs at the 1.8 V pins of their shifter U89, where they are looped: the
# socket's contacts are out of reach at the bench, and the 1.8 V nets have no other pad (sheet 48).
# Each is named from the SoC's side: its TX, which U89 takes in toward the MCU's RX, then its RX,
# which U89 drives from the MCU's TX. A tty standing in for the SoC sends on the first and listens
# on the second
HOST_PADS = ("U89 pin 5 (UART1_TXD_1V8)", "U89 pin 7 (UART1_RXD_1V8)")
RCPU_PADS = ("U89 pin 4 (UART0_TXD_1V8)", "U89 pin 6 (UART0_RXD_1V8)")
# The rail the power sequence is held up to, the host in reset, for the checks that need DVDD_1V8,
# the SoC-side level shifters' supply, or DVDD_3V3, the SD slot's: step 3, the MPM54304's rails
HOLD3 = "MPM54304_EN"

# Atlantis SLT: boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst has the pin map. The expectations
# are for the host off, slot S2 empty and nothing on the headers: the SoC-side shifters are unpowered
# then, so the lines through them say nothing until the host rails are up.
ATLANTIS_SLT = [
    # First: Y12, the 8 MHz HSE crystal, which every time and frequency the BMC measures is against,
    # against this computer's clock; then Y13, 32.768 kHz, against Y12
    Hse("Y12 (HSE)", 50),
    Lse("Y13", 100),
    Read(Pin("PD10", "STM32_ID0"), 0, "board ID strap, low on the SLT"),
    Read(Pin("PD11", "STM32_ID1"), 0, "board ID strap, low on the SLT"),
    Read(Pin("PD3", "Sensor_ALERT"), 0, "TMP117 alert, active low, 4.7K pull-up: 0 is no alert", flags="l"),
    Read(Pin("PG8", "user button B2"), 0, "active low, MCU pull-up: 0 is released", flags="ul", hold="B2", held=1,
         looks="the MCU user button"),
    Read(Pin("PF10", "MPM54304_GPIO"), 0, "power good, low while MPM54304_EN is low", flags="u"),
    Read(Pin("PG6", "PWR_GOOD_5V"), 0, "low with the host off"),
    Read(Pin("PC7", "PG_PH1"), 0, "low with VCORE off"),
    Read(Pin("PC6", "PG_PH2"), None, "the secondary TPS546E25's power good, undefined in a stacked pair"),
    Read(Pin("PG7", "PWR_GOOD_LPDDR5"), 0, "low with the host off"),
    Read(Pin("PA10", "PWR_GOOD_0V9"), 0, "low with the host off"),
    Read(Pin("PC0", "FT232_GPIO"), None, "U42 ADBUS5 through R815; never driven"),
    Read(Pin("PE4", "ETH_MII_INTR"), None, "the PHY's interrupt"),
    Read(Pin("PA15"), 1, "JTDI, R810 4.7K pull-up and nothing else"),
    Read(Pin("PB4"), 1, "NJTRST, R811 4.7K pull-up and nothing else"),
    # Not connected: each follows the MCU's own pull, which shows it is not shorted
    Read(Pin("PB3"), 1, "not connected, follows the pull-up", flags="u"),
    Read(Pin("PB3"), 0, "not connected, follows the pull-down", flags="d"),
    Read(Pin("PC13"), 1, "not connected, follows the pull-up", flags="u"),
    Read(Pin("PC13"), 0, "not connected, follows the pull-down", flags="d"),
    Sensor("die temperature", "the STM32's own sensor", 0, 80),
    # The select lines, as the gpio-mux controllers and wallabmc,mux nodes in atlantis_wallabmc.dtsi,
    # read at the mux chips: the SN74CB3Q3253s' S0 is pin 14 and S1 pin 2, the same lines on each
    # chip of a chain, so the first chip of each; the TS3A27518Es' IN1 is pin 24, IN2 pin 14 and EN
    # pin 20. The UART mux is not read here: the console checks drive it to each endpoint instead.
    MuxLines("JTAG-RCPU", [Pin("PA5", "SYS_JTAG0_SEL0"), Pin("PA6", "SYS_JTAG0_SEL1")], {"USB": 0, "BMC": 1, "Header": 2},
             at=("U58 pin 14 (S0)", "U58 pin 2 (S1)")),
    MuxLines("JTAG-Ascalon", [Pin("PA11", "SYS_JTAG1_SEL0"), Pin("PA12", "SYS_JTAG1_SEL1")],
             {"USB": 0, "BMC": 1, "Header": 2}, at=("U75 pin 14 (S0)", "U75 pin 2 (S1)")),
    # EN is the enable, active low, so it reads 1 connected and 0 for off, which leaves the selects
    # where they were: bmc's, read after it; the meter sees it low connected and high for off
    MuxLines("BootFlash", [Pin("PE6", "QSPI_MUX_IN1"), Pin("PE7", "QSPI_MUX_IN2"), Pin("PE5", "QSPI_MUX_EN", low=True)],
             {"SoC": 4, "BMC": 7, "Off": 3}, at=("U21 pin 24 (IN1)", "U21 pin 14 (IN2)", "U21 pin 20 (EN)")),
    # One section a select line, ON grounds it through 499R, OFF leaves the 4.7K pull-up. SYS_UART_SEL0
    # is the active-low line of its mux.
    # Left as hardware.rst says: the JTAG switches all ON, the FT4232 through MCUboot, which drives
    # nothing, and SW4 all OFF, the BMC through MCUboot by SEL1's hog, with no current into a section
    Switch("SW2", "JTAG-RCPU", [(1, Pin("PA5", "SYS_JTAG0_SEL0"), False), (2, Pin("PA6", "SYS_JTAG0_SEL1"), False)],
           "all ON (the FT4232 through MCUboot)"),
    Switch("SW3", "JTAG-Ascalon", [(1, Pin("PA11", "SYS_JTAG1_SEL0"), False), (2, Pin("PA12", "SYS_JTAG1_SEL1"), False)],
           "all ON (the FT4232 through MCUboot)"),
    Switch("SW4", "UART", [(1, Pin("PD15", "SYS_UART_SEL0"), True), (2, Pin("PD14", "SYS_UART_SEL1"), False)],
           "all OFF (the BMC through MCUboot)"),
    # Outputs to measure: the spare pins reach test points M24-M32 (schematic sheet 53)
    *(Drive(Pin(p), f"test point {tp}") for p, tp in (("PA0", "M24"), ("PB15", "M25"), ("PB10", "M26"),
                                                       ("PB9", "M27"), ("PB5", "M28"), ("PD4", "M29"),
                                                       ("PD7", "M30"), ("PF5", "M31"), ("PG14", "M32"))),
    # The firmware's status LED, which its boot thread blinks for as long as it runs
    Watch(Pin("PG15", "DS4"), "blink O K in Morse, three dashes, then dash dot dash", "the green LED DS4"),
    # GPIO11 and GPIO12 reach J53 pins 3 and 1 on the MCU's side of their shifter U61: with the host
    # off, whose shifter's pull-ups would otherwise fight the check's pull
    Loop(Pin("PD1", "GPIO11_3V3"), Pin("PD0", "GPIO12_3V3"), ("J53 pin 3", "J53 pin 1")),
    # The USB bridges' spare lines, from the computer on their USB. Both are FT4232Hs and the lines are on
    # channel A of each, beside the SoC JTAG0 lines and SYS_RSTN (U73) or the MCU's SWD lines (U42),
    # so drive them in pyftdi's bitbang mode, which makes outputs of the chosen bits alone, never in
    # MPSSE mode, which takes ADBUS0-3 as well. The script does so itself with the channel named,
    # --ftdi U73A=ftdi://ftdi:4232h:SERIAL/1; by hand, with the bridge's serial number in the URL,
    # or one bridge plugged in:
    #   python3 -c "from pyftdi.gpio import GpioAsyncController as G; g = G();
    #               g.configure('ftdi://ftdi:4232h/1', direction=0xc0); g.write(0x40)"
    External(Pin("PF3", "FT4232_GPIO2"), "the SoC-side bridge", "U73 channel A ADBUS6 (J71)", "bit 6 in pyftdi", "U73A", 6),
    External(Pin("PF4", "FT4232_GPIO3"), "the SoC-side bridge", "U73 channel A ADBUS7 (J71)", "bit 7 in pyftdi", "U73A", 7),
    External(Pin("PC0", "FT232_GPIO"), "the STM32-side bridge", "U42 channel A ADBUS5 (J39)",
             "bit 5 in pyftdi, direction 0x20", "U42A", 5),
    # The buses, by the MCU's peripheral: I2C6 is i2c2, the SoC link I2C2 is i2c1, the PMIC bus I2C5 is i2c4
    I2cBus("i2c2", "I2C6", {0x49: "TMP117 U41", 0x56: "M24M01 U24", 0x57: "M24M01 upper half"}, [
        ("TMP117 device ID", 0x49, "0f", 2, tmp117_id),
        ("TMP117 temperature", 0x49, "00", 2, tmp117_temp),
        # The shell sends an address byte per pair of digits: two, as the M24M01 takes
        ("M24M01 first bytes", 0x56, "0000", 16, readable),
    ], speeds=I2C_SPEEDS, speed=2),  # the TMP117 is rated to 400 kHz, the bus runs at it
    # The TMP117's T_HIGH limit (0x02) taken to 0 C, which the next conversion, within its second,
    # must raise the alert at; put back to its 192 C default, and the flags cleared by a read of the
    # configuration register (0x01). The limit registers are EEPROM-backed, but the EEPROM is locked
    # unless unlocked first, so the writes change the running values alone.
    I2cAlert("i2c2", 0x49, "TMP117 U41", Pin("PD3", "Sensor_ALERT"), "l", arm="02 00 00", disarm="02 60 00", clear="01 2"),
    # The identity EEPROM through the firmware's AT24 driver, behind the scan of its bus above: its two
    # ends are in the part's two halves, which answer at 0x56 and 0x57. Then, on a yes, its last four
    # bytes written and made blank again. docs/eeprom-slt.md has what each result means, by pin
    Eeprom("eeprom0", "M24M01 U24", 0x20000, "i2c2", (0x56, 0x57)),
    EepromWrite("eeprom0", "M24M01 U24", 0x20000),
    I2cBus("i2c1", "I2C2 to the SoC through U67", {}),
    # The PMICs run from 12 V and P3V3, so they answer with the host off. The MPM54304's registers
    # reset only on its input UVLO; whether the TPS62868s answer with their enables low is not known.
    # The VCORE pair answers at 0x0D, the stack's common address, U22's 22.1K strap through J23 1-2,
    # and U2, the secondary, at 0x1D, its own address from R172's 0R (sheet 41; the TPS546E25
    # datasheet's Table 6-4 pairs these for two phases, Tables 6-5 and 6-6 give the addresses)
    I2cBus("i2c4", "I2C5, the PMIC bus", {0x68: "MPM54304 U53", 0x0d: "TPS546E25 U22, the VCORE stack (J23 1-2)",
                                          0x1d: "TPS546E25 U2, the VCORE secondary"}, [
        ("MPM54304 vendor ID", 0x68, "13", 1, mpm54304_vendor),
        ("MPM54304 MTP code", 0x68, "0f", 1, mpm54304_mtp),
        ("MPM54304 status", 0x68, "12", 1, judged(mpm54304_status)),
        ("TPS628681 status", 0x49, "05", 1, judged(tps62868_status)),
        ("TPS628682 status", 0x41, "05", 1, judged(tps62868_status)),
        ("TPS546E25 U22 status", 0x0d, "78", 1, judged(tps546_status)),
        ("TPS546E25 U2 status", 0x1d, "78", 1, judged(tps546_secondary)),
        # The bucks' set-up from their registers, which the MTP loads at the input's UVLO: the -0001
        # part sets each output with its divider against FB at 0.6 V (sheet 43: R714/R715 24K/12K,
        # R818/R819 68K/15K, R820/R821 24K/12K, R716/R717 12K/36K)
        ("MPM54304 enables", 0x68, "0c", 1, mpm54304_enables),
        ("MPM54304 frequency", 0x68, "0d", 1, mpm54304_freq),
        ("MPM54304 GPIO pin", 0x68, "0e", 1, mpm54304_gpio),
        ("MPM54304 MTP revision", 0x68, "10", 1, mpm54304_mtp_rev),
        ("MPM54304 buck 1 (DVDD_1V8) limit", 0x68, "01", 1, mpm54304_limit(1)),
        ("MPM54304 buck 1 (DVDD_1V8) reference", 0x68, "02", 1, mpm54304_ref(1 + 24 / 12)),
        ("MPM54304 buck 2 (DVDD_3V3) limit", 0x68, "04", 1, mpm54304_limit(2)),
        ("MPM54304 buck 2 (DVDD_3V3) reference", 0x68, "05", 1, mpm54304_ref(1 + 68 / 15)),
        ("MPM54304 buck 3 (AVDD_1V8) limit", 0x68, "07", 1, mpm54304_limit(3)),
        ("MPM54304 buck 3 (AVDD_1V8) reference", 0x68, "08", 1, mpm54304_ref(1 + 24 / 12)),
        ("MPM54304 buck 4 (AVDD_0V8) limit", 0x68, "0a", 1, mpm54304_limit(4)),
        ("MPM54304 buck 4 (AVDD_0V8) reference", 0x68, "0b", 1, mpm54304_ref(1 + 12 / 36)),
        # The VCORE pair's identities, their PMBus, the voltage format the power group's readings are
        # decoded with, and where each sits in the stack; block reads are read as their count byte
        # and the bytes after it. The TPS62868s answer only enabled, so they are read in the power group
        ("TPS546E25 U22 IC_DEVICE_ID", 0x0d, "ad", 7, tps546_device_id),
        ("TPS546E25 U22 MFR_ID", 0x0d, "99", 3, tps546_mfr_id),
        ("TPS546E25 U22 IC_DEVICE_REV", 0x0d, "ae", 2, tps546_device_rev),
        ("TPS546E25 U22 PMBUS_REVISION", 0x0d, "98", 1, pmbus_revision),
        ("TPS546E25 U22 VOUT_MODE", 0x0d, "20", 1, tps546_vout_mode),
        ("TPS546E25 U22 PHASE", 0x0d, "04", 1, tps546_phase(0)),
        ("TPS546E25 U22 STACK_CONFIG", 0x0d, "d6", 1, tps546_stack(0)),
        ("TPS546E25 U2 IC_DEVICE_ID", 0x1d, "ad", 7, tps546_device_id),
        ("TPS546E25 U2 IC_DEVICE_REV", 0x1d, "ae", 2, tps546_device_rev),
        ("TPS546E25 U2 PHASE", 0x1d, "04", 1, tps546_phase(1)),
        ("TPS546E25 U2 STACK_CONFIG", 0x1d, "d6", 1, tps546_stack(1)),
    ], need="J67 and J68 are jumpered 1-2, the MCU on the PMIC bus",
        maybe={0x49: "TPS628681 U51", 0x41: "TPS628682 U52"},
        speeds=I2C_SPEEDS, speed=1),  # the PMICs take 3.4 MHz, the bus runs at 100 kHz
    # From here the rails are held to step 3, the host in reset: DVDD_1V8 for the shifters to the SoC
    # side, DVDD_3V3 for the SD slot. The PMIC bus above is read before, with its bucks off.
    # SYS_RSTN is the x16 slot's PERST# with J81 fitted and J51 open, the other way up: high asserts the reset through Q1.
    # U73's DTR# (ADBUS4) is OR'd into SYS_RSTN, so a J71 cable to a host can hold it low whatever PG5 does
    Drive(Pin("PG5", "SYS_RSTN_3V3"), "the x16 slot PERST# (J81 fitted, J51 open) or U100's input, with J71 "
          "unplugged", owned=True, high="low", low="high", rails=HOLD3),
    # The bridge's half of the reset: U73 ADBUS4, FT4232_SYS_RSTN_3V3, is OR'd with PG5 into Q1, so with
    # PG5 low it alone puts the SoC in reset. Driven in pyftdi's bitbang mode, bit 4, by the script
    # with --ftdi U73A or by the operator
    Bench("SYS_RSTN from U73", "Drive the SoC-side bridge's SYS_RSTN line, U73 channel A ADBUS4, high "
          "(pyftdi direction 0x10, write 0x10)", "is SYS_RSTN low at R533, Q1's drain (sheet 8)?",
          pin=Pin("PG5", "SYS_RSTN_3V3"), level=0, rails=HOLD3, channel="U73A", bit=4),
    Read(Pin("PG0", "TJ_MAX_3V3"), 1, "U61's pull-up with no SoC driving it, DVDD_1V8 up", rails=HOLD3),
    Read(Pin("PA8", "SDIO0_DET"), None, "S1 card detect, 1 is a card, its pull-up on DVDD_3V3", flags="l", rails=HOLD3),
    Read(Pin("PA9", "SDIO1_DET"), None, "S2 card detect, 1 is a card, its pull-up on DVDD_3V3", flags="l", rails=HOLD3),
    # The SoC GPIOs through their shifters, in pairs on adjacent channels, wired together on the SoC
    # side: each driven from the MCU and read back through the other channel, both ways, so both
    # directions of all four channels. The TXS0108Es' own pull-ups hold both sides high when
    # nothing drives them, once OE is up on DVDD_1V8 (sheet 46), stronger than the MCU's pulls
    Loop(Pin("PA3", "GPIO2_3V3"), Pin("PA4", "GPIO8_3V3"), ("U67 pin 8 (GPIO2)", "U67 pin 9 (GPIO8)"),
         idle=1, via="through U67", rails=HOLD3),
    Loop(Pin("PD1", "GPIO11_3V3"), Pin("PD0", "GPIO12_3V3"), ("U61 pin 5 (GPIO11)", "U61 pin 6 (GPIO12)"),
         idle=1, via="through U61", rails=HOLD3),
    # The SoC link from the SoC's side of U67, the BMC answering as the test build's EEPROM: the
    # scan above finds nothing on it, which says nothing of the lines. The master must be at
    # 1.8 V, DVDD_1V8 being U67's supply there, and honour clock stretching: an FT232H with its
    # VCCIO at 1.8 V, AD0 to SCL, AD1 and AD2 to SDA, AD7 to SCL
    I2cFar("i2c1", "I2C2 to the SoC through U67", "i2c1_target", 0x50,
           "an I2C master at 1.8 V on the SoC side of U67: SCL to U67 pin 1 (I2C2_SCL_1V8), SDA to U67 pin 3 "
           "(I2C2_SDA_1V8), ground to ground, an FT232H with VCCIO at 1.8 V and AD7 wired to SCL", rails=HOLD3),
    # The same link with nothing off the board: wired on U67's SoC side to the SoC's I2C4, which J67 and
    # J68 at 2-3 put on the PMIC bus, so the MCU's I2C1 finds the PMICs through both of the SoC's I2C
    # paths, two TXS0108E channels in series on each line. At 2-3 the bus's only pull-ups are U67's
    # own, as the SoC will have them; at the devicetree's 100 kHz alone. The bucks are on, the rails held
    I2cLoop(I2cBus("i2c1", "I2C2 to the SoC through U67, to the PMIC bus",
                   {0x68: "MPM54304 U53", 0x0d: "TPS546E25 U22, the VCORE stack",
                    0x1d: "TPS546E25 U2, the VCORE secondary"}, [
                       ("MPM54304 vendor ID", 0x68, "13", 1, mpm54304_vendor),
                       ("MPM54304 MTP code", 0x68, "0f", 1, mpm54304_mtp),
                   ], maybe={0x49: "TPS628681 U51", 0x41: "TPS628682 U52"}),
            "Move J67 and J68 to 2-3, the SoC's I2C4 on the PMIC bus, and wire U67 pin 1 (I2C2_SCL_1V8) to U67 pin 4 "
            "(I2C4_SCL_1V8) and U67 pin 3 (I2C2_SDA_1V8) to U67 pin 5 (I2C4_SDA_1V8)",
            "Take the wires off U67 and put J67 and J68 back to 1-2, the MCU on the PMIC bus", rails=HOLD3),
    # The same link the other way, the BMC its target, as the host-control protocol has it: the MCU's
    # I2C5 reaches U67's I2C4 channels with J67 and J68 wired pin 1 to pin 3, the PMIC bus on pin 2
    # left out, and the same two wires take it to I2C2 and back to the MCU's I2C1, where the BMC
    # answers as the test build's EEPROM. Two TXS0108E channels in series on each line; at 100 kHz
    I2cLoopTarget("i2c4", "I2C5, through U67 to I2C2 and the SoC link", "i2c1", "i2c1_target", 0x50,
                  "Take the jumpers off J67 and J68 and wire pin 1 to pin 3 on each, the MCU's I2C5 to the SoC's "
                  "I2C4, and wire U67 pin 1 (I2C2_SCL_1V8) to U67 pin 4 (I2C4_SCL_1V8) and U67 pin 3 (I2C2_SDA_1V8) "
                  "to U67 pin 5 (I2C4_SDA_1V8)",
                  "Take the wires off U67 and off J67 and J68, and put J67 and J68's jumpers back at 1-2, the MCU on "
                  "the PMIC bus", rails=HOLD3),
    # U20 on SD slot S2, wired like the boot flash's, runs on DVDD_3V3: its select pins are not driven
    # high into it unpowered
    MuxLines("SD", [Pin("PG3", "SDIO_MUX_IN1"), Pin("PG4", "SDIO_MUX_IN2"), Pin("PE8", "SDIO_MUX_EN", low=True)],
             {"SoC": 4, "BMC": 7, "Off": 3}, at=("U20 pin 24 (IN1)", "U20 pin 14 (IN2)", "U20 pin 20 (EN)"), rails=HOLD3),
    # The links to the host, looped at their shifters' 1.8 V pins, the socket's side: the JTAG chains
    # through their muxes and the shifters U77 and U64, TDO back through U88; the console UARTs through
    # the UART mux and U89. The STM32's USART3 is the SoC's UART1, the Host console, and USART2 is
    # UART0, the RCPU console. The shifters are TSSOP-16s, 0.65 mm pitch: a micro-grabber a pin.
    # Each chain's loop, and through each connection its USB route as well: the bridge U73 driving
    # the line and reading TDO at the same pads, in pyftdi's bitbang mode as the external checks
    # are, which drives the chosen bit alone. Its channel A is JTAG0, TCK0 ADBUS0, TDI0 ADBUS1,
    # TDO0 ADBUS2, TMS0 ADBUS3 and TRST0 ADBUS5 (sheet 55), with SYS_RSTN on ADBUS4; channel B is
    # JTAG1, the same bits 0 to 3 and no TRST, with the 12 V eFuse's disable on BDBUS7: both of
    # those are left inputs. The script drives the lines with --ftdi U73A=URL and U73B=URL; by
    # hand TDI, the last line, is left on TDO, and the direction is 0x02, TDI, and no more:
    #   python3 -c "from pyftdi.gpio import GpioAsyncController as G; g = G();
    #               g.configure('ftdi://ftdi:4232h/1', direction=0x02); g.write(2);
    #               print(g.read() >> 2 & 1); g.write(0); print(g.read() >> 2 & 1)"
    JtagLoop("Ascalon", [("tck", Pin("PG10", "STM32_JTAG1_TCK"), "U77 pin 4 (ASC_JTGTCK)"),
                         ("tms", Pin("PG9", "STM32_JTAG1_TMS"), "U77 pin 6 (ASC_JTGTMS)"),
                         ("trst", Pin("PG13", "STM32_JTAG1_TRST"), "U77 pin 7 (ASC_JTGTRSTN)"),
                         ("tdi", Pin("PG11", "STM32_JTAG1_TDI"), "U77 pin 5 (ASC_JTGTDI)")],
             tdo="U88 pin 5 (ASC_JTGTDO)", rails=HOLD3,
             usb=JtagUsb("JTAG-Ascalon", "U73B", {"tck": 0, "tdi": 1, "tdo": 2, "tms": 3}, "U73 channel B (J71)",
                         "U73 channel B, ftdi://ftdi:4232h/2, TDI BDBUS1 as direction 0x02 and TDO bit 2, BDBUS7 "
                         "left an input")),
    JtagLoop("RCPU", [("tck", Pin("PF12", "STM32_JTAG0_TCK"), "U64 pin 4 (JTAG_TCK_SOC_1V8)"),
                      ("tms", Pin("PF11", "STM32_JTAG0_TMS"), "U64 pin 6 (JTAG_TMS_SOC_1V8)"),
                      ("trst", Pin("PF15", "STM32_JTAG0_TRST"), "U64 pin 7 (JTAG_TRSTN_SOC_1V8)"),
                      ("tdi", Pin("PF13", "STM32_JTAG0_TDI"), "U64 pin 5 (JTAG_TDI_SOC_1V8)")],
             tdo="U88 pin 4 (JTAG_TDO_SOC_1V8)", rails=HOLD3,
             usb=JtagUsb("JTAG-RCPU", "U73A", {"tck": 0, "tdi": 1, "tdo": 2, "tms": 3, "trst": 5}, "U73 channel A (J71)",
                         "U73 channel A, ftdi://ftdi:4232h/1, TDI ADBUS1 as direction 0x02 and TDO bit 2")),
    # Each console's loop, then a tty at the same pads instead of the loop, each direction on its own,
    # then the loop again with the UART mux on its other routes, the near end
    # then a tty on this machine: the SoC-side bridge U73's channels C and D, the third and fourth
    # ttyUSB the J71 cable makes, carry UART0 and UART1; headers J77 and J78 take a 3.3 V USB serial
    # cable, its TX to pin 1, RX to pin 2, GND to pin 4. Each is given with --far-tty route/console=DEV.
    # Last, the two consoles connected to each other.
    UartLoop("Host", HOST_PADS, 115200, rails=HOLD3),
    UartFar("Host", f"a 1.8 V tty at the Host console's pads: its TX to {HOST_PADS[0]}, its RX to {HOST_PADS[1]}, "
            "ground to ground, a J-Link's VCOM with VTref on U89 pin 1 (DVDD_1V8), or a 1.8 V serial cable",
            115200, rails=HOLD3),
    UartPath("Host", "UART", "USB", "the J71 cable: its fourth tty is U73 channel D, the Host console", HOST_PADS, 115200,
             rails=HOLD3),
    UartPath("Host", "UART", "Header", "a 3.3 V USB serial cable on J78: TX to pin 1, RX to pin 2, GND to pin 4",
             HOST_PADS, 115200, rails=HOLD3),
    UartLoop("RCPU", RCPU_PADS, 9600, rails=HOLD3),
    UartFar("RCPU", f"a 1.8 V tty at the RCPU console's pads: its TX to {RCPU_PADS[0]}, its RX to {RCPU_PADS[1]}, "
            "ground to ground, a J-Link's VCOM with VTref on U89 pin 1 (DVDD_1V8), or a 1.8 V serial cable",
            9600, rails=HOLD3),
    UartPath("RCPU", "UART", "USB", "the J71 cable: its third tty is U73 channel C, the RCPU console", RCPU_PADS, 9600,
             rails=HOLD3),
    UartPath("RCPU", "UART", "Header", "a 3.3 V USB serial cable on J77: TX to pin 1, RX to pin 2, GND to pin 4",
             RCPU_PADS, 9600, rails=HOLD3),
    UartCross("Host", "RCPU", (("U89 pin 5 (UART1_TXD_1V8)", "U89 pin 6 (UART0_RXD_1V8)"),
                               ("U89 pin 4 (UART0_TXD_1V8)", "U89 pin 7 (UART1_RXD_1V8)")), 115200,
              rails=HOLD3),
    # The sequence of boards/atlantis_slt_mcu.overlay, its steps named by the enables' labels; PG_PH2
    # is not used by the sequencer and TJ_MAX reads the shifter's pull-up with no SoC
    Power("host rails", Pin("PG5", "SYS_RSTN_3V3"),
          goods=[Pin("PG6", "PWR_GOOD_5V"), Pin("PC7", "PG_PH1"), Pin("PF10", "MPM54304_GPIO"), Pin("PG7", "PWR_GOOD_LPDDR5"),
                 Pin("PA10", "PWR_GOOD_0V9")],
          outs=[Pin("PG1", "PWR1_GD_3V3"), Pin("PG2", "PWR2_GD_3V3"), Pin("PF2", "OTP_PWRRDY_3V3")],
          steps=["POWER_5V_EN", "VCORE_0V8_EN", "MPM54304_EN", "DDR_VDD_EN", "DDR_VDD2L_EN", "DDR_VDDQ_EN", "PCIE_VP_EN",
                 "PCIE_VPH_EN", "PWR1_GD_3V3", "PWR2_GD_3V3", "OTP_PWRRDY_3V3"],
          fault=Pin("PG0", "TJ_MAX_3V3"), also=[Pin("PC6", "PG_PH2")],
          # TJ_MAX_1V8 has no pad off the socket but its shifter's pin
          trip="U61 pin 7 (TJ_MAX_1V8)",
          pmic=Pmic("i2c4", "J67 and J68 are jumpered 1-2, the MCU on the PMIC bus", [
              ("MPM54304", 0x68, "12", mpm54304_status, True),
              ("TPS628681", 0x49, "05", tps62868_status, False),
              ("TPS628682", 0x41, "05", tps62868_status, False),
              ("TPS546E25 U22", 0x0d, "78", tps546_status, False),
              ("TPS546E25 U2", 0x1d, "78", tps546_secondary, False)],
              # The readings. The TPS546E25s measure: input (LINEAR11, 31.25 mV), output (ULINEAR16 at
              # VOUT_MODE's -9), the current through their own low-side FET (LINEAR11; with no SoC the
              # load is the caps') and their controller die (LINEAR11, 0.25 C); READ_IOUT, READ_VIN and
              # READ_TEMPERATURE_1 are per phase, so U2 is read at its own address for its own. VOUT_COMMAND
              # is the target from U22's VSEL strap, 7.32K for 0.8 V. The TPS62868s measure nothing; their
              # VOUT registers are the targets, VID low through the VSET resistor picking register 1, the
              # start-up voltage from 56.2K (0.80 V, 0x49) and 86.6K (2 x 0.90 V, 0x41), Table 8-1
              telemetry=[
                  Gauge("VCORE U22 input", 0x0d, "88", 2, linear11, "V", (11.4, 12.6), (11.4, 12.6)),
                  Gauge("VCORE U22 target", 0x0d, "21", 2, tps546_vout, "V", (0.76, 0.84), (0.76, 0.84)),
                  Gauge("VCORE U22 output", 0x0d, "8b", 2, tps546_vout, "V", (0.76, 0.84), (0, 0.1),
                        soft={"off": "the output, with no load, can take a while to fall"}),
                  Gauge("VCORE U22 current", 0x0d, "8c", 2, linear11, "A"),
                  Gauge("VCORE U22 die", 0x0d, "8d", 2, linear11, "C", (0, 85), (0, 85)),
                  Gauge("VCORE U2 input", 0x1d, "88", 2, linear11, "V", (11.4, 12.6), (11.4, 12.6)),
                  Gauge("VCORE U2 output", 0x1d, "8b", 2, tps546_vout, "V"),
                  Gauge("VCORE U2 current", 0x1d, "8c", 2, linear11, "A"),
                  Gauge("VCORE U2 die", 0x1d, "8d", 2, linear11, "C", (0, 85), (0, 85)),
                  Gauge("PCIE_0V8 U51 VOUT register 1", 0x49, "01", 1, tps62868_vout(1), "V", (0.795, 0.805),
                        stages=("on",), soft={"on": "the datasheet does not say register 1 reads back the start-up voltage"}),
                  Gauge("PCIE_0V8 U51 VOUT register 2", 0x49, "02", 1, tps62868_vout(1), "V", stages=("on",)),
                  Gauge("PCIE_1V8 U52 VOUT register 1", 0x41, "01", 1, tps62868_vout(2), "V", (1.79, 1.81),
                        stages=("on",), soft={"on": "the datasheet does not say register 1 reads back the start-up voltage"}),
                  Gauge("PCIE_1V8 U52 VOUT register 2", 0x41, "02", 1, tps62868_vout(2), "V", stages=("on",)),
              ]),
          # The handshakes the MCU drives, at the ground legs of their dividers: the links into the shifters
          # are unfitted (R868, R869, R872 NONE), so PWR1_GD and PWR2_GD go through R864/R866 and R865/R867,
          # 200 R a leg, and OTP_PWRRDY through R870/R871, 470 R (sheets 46, 47), the MCU's 3.3 V halved;
          # what the SoC's own pull-up makes of that is not drawn.
          # PG_PH1 is clamped by LED DS2 to about 2 V, which must still read high to the MCU
          measure=[("PWR1_GD at the SoC", "across R866 (PWR1_GD_1V8 to ground)", "about 1.65 V, not 3.3 V"),
                   ("PWR2_GD at the SoC", "across R867 (PWR2_GD_1V8 to ground)", "about 1.65 V, not 3.3 V"),
                   ("OTP_PWRRDY at the SoC", "across R871 (OTP_PWRRDY to ground)", "about 1.65 V, not 3.3 V"),
                   ("PG_PH1", "PC7 (PG_PH1, clamped by DS2)", "at least 2.3 V, the MCU's input high level")]),
    # The rails themselves, on a scope, where the regulators' outputs can be reached: the inductor's
    # output side, or the MPM54304's VOUT pins (power.md of the schematic notes, sheets 41 to 45).
    # Nominals are the dividers' (DVDD_3V3 is set to 3.32 V, DDR_VDD2L to 0.898 V); P5V, the first
    # up and the last down, is the reference on channel 1
    Scope("host rails", [("P5V", 5.0, "L54's output side (sheet 45)"),
                         ("VCORE_0V8", 0.8, "L17's output side (sheet 41)"),
                         ("DVDD_1V8", 1.8, "U53 pin 15 (VOUT1, sheet 43)"),
                         ("DVDD_3V3", 3.32, "U53 pin 9 (VOUT2, sheet 43)"),
                         ("AVDD_1V8", 1.8, "U53 pin 32 (VOUT3, sheet 43)"),
                         ("AVDD_0V8", 0.8, "U53 pin 23 (VOUT4, sheet 43)"),
                         ("DDR_VDD1", 1.8, "L23's output side (sheet 44)"),
                         ("DDR_VDD2H", 1.05, "L24's output side (sheet 44)"),
                         ("DDR_VDD2L", 0.9, "U27's output (sheet 44)"),
                         ("DDR_VDDQ", 0.5, "U26's VDDQ output (sheet 44)"),
                         ("PCIE_0V8", 0.8, "L45's output side (sheet 42)"),
                         ("PCIE_1V8", 1.8, "L46's output side (sheet 42)")],
          fault=Pin("PG0", "TJ_MAX_3V3"), trip="U61 pin 7 (TJ_MAX_1V8)",
          order="P5V, VCORE_0V8, the MPM54304's four together, DDR_VDD1 then VDD2H, DDR_VDD2L, DDR_VDDQ, PCIE_0V8, PCIE_1V8"),
    # The card slot and the boot flash through the BMC's writers (docs/sd-slt.md, docs/nor-slt.md): jobs typed
    # in the shell, the test data made by the BMC itself with sd fill and nor fill. A job
    # takes the host power lockout itself, and the card writer brings the slot's three rails up for each job,
    # so nothing is held for these. Behind power: no check then powers the host on over a flash that these
    # leave blank; on a board whose SoC ran there, the flash is for a later run, its power cycled first
    CardProbe("S2"),
    CardDetect("S2"),
    CardWrite("S2"),
    FlashProbe("U19", "c2 20 18, 4096 sectors (16 MiB)"),  # the MX25L12833F, as nor probe names it
    FlashWrite("U19", "c2 20 18, 4096 sectors (16 MiB)"),
    Reset("B3", "the MCU reset button"),
]

# The Nucleo F767ZI: Arduino header pins that WallaBMC leaves alone. D7 and D8 are the Atlantis
# variant's UART mux, so they are left out of the loop.
NUCLEO = [
    # First, as on the SLT; HSE is the ST-LINK's 8 MHz, from its own crystal, on MCO
    Hse("of the ST-LINK (HSE, through its MCO)", 50),
    Lse("X2", 100),
    Read(Pin("PC13", "user button B1"), 0, "high while pressed, pull-down on the board", hold="B1", held=1,
         looks="the blue USER button"),
    Sensor("die temperature", "the STM32's own sensor", 0, 80),
    Drive(Pin("PB14", "LD3"), "the red LED", high="on", low="off", do="Watch the red LED"),
    Drive(Pin("PE11", "D5"), "CN10 D5"),
    Drive(Pin("PE9", "D6"), "CN10 D6"),
    Loop(Pin("PF15", "D2"), Pin("PF14", "D4"), ("CN10 D2", "CN10 D4")),
    I2cBus("i2c1", "Arduino D14 SDA, D15 SCL", {}),
    I2cFar("i2c1", "Arduino D14 SDA, D15 SCL", "i2c1_target", 0x50,
           "an I2C master at 3.3 V on the Arduino header: SCL to D15, SDA to D14, GND to GND, 4.7K pull-ups to 3.3 V "
           "unless the master has them, an FT232H with AD7 wired to SCL", speed=400000),
    UartLoop("Host", ("CN10 D1 (USART6 TX)", "CN10 D0 (USART6 RX)"), 115200),
    UartFar("Host", "a 3.3 V USB serial cable: its RX to CN10 D1 (USART6 TX), its TX to CN10 D0 (USART6 RX), GND to GND",
            115200),
    Reset("B2", "the black RESET button"),
]

# The Nucleo F767ZI as Atlantis: the Nucleo's checks with the variant's UART mux
NUCLEO_ATLANTIS = NUCLEO[:4] + [MuxLines("UART", [Pin("PF12", "D8"), Pin("PF13", "D7")], {"BMC": 0, "USB": 1, "Header": 2},
                                         at=("Arduino D8", "Arduino D7"))] + NUCLEO[4:-1] + [
    UartLoop("RCPU", ("CN9 PD5 (USART2 TX)", "CN9 PD6 (USART2 RX)"), 115200),
    UartCross("Host", "RCPU", (("CN10 D1 (USART6 TX)", "CN9 PD6 (USART2 RX)"),
                               ("CN9 PD5 (USART2 TX)", "CN10 D0 (USART6 RX)")), 115200),
    NUCLEO[-1],
]

BOARDS = {"atlantis_slt": ATLANTIS_SLT, "nucleo": NUCLEO, "nucleo_atlantis": NUCLEO_ATLANTIS}
# The board, from the start of what "vpd show" gives as the BMC board target (CONFIG_BOARD_TARGET);
# the first match wins, so the variant comes before the plain Nucleos
TARGETS = {"atlantis_slt_mcu": "atlantis_slt", "nucleo_f767zi/stm32f767xx/atlantis": "nucleo_atlantis", "nucleo_f7": "nucleo"}


# ---------------------------------------------------------------------------


# What a check group's result lines call the thing checked
NOUN = {"read": "input", "sensor": "sensor", "clock": "crystal", "mux": "mux", "switch": "switch", "drive": "GPIO", "loop": "GPIO", "external": "input",
        "i2c": "I2C bus", "eeprom": "EEPROM", "jtag": "JTAG chain", "uart": "console",
        "power": "host", "reset": "reset", "sd": "SD slot", "nor": "boot flash"}
# The power group's stages, as its lines say them
STAGE = {"idle": "before power on", "on": "with power on", "off": "after power off"}


def report_text(status, kind, what, detail):
    stop = "" if detail.endswith((".", "?")) else "."
    return f"{status}: {NOUN[kind]} {what}{' ' + detail if detail else ''}{stop}"


def report_line(status, kind, what, detail):
    print(report_text(status, kind, what, detail), flush=True)


class Campaign:
    """The results of a board's checks across runs, in a JSON file: the board, its BMC's UUID,
    and the runs, each with when, what it was asked to run, a note, and under each check's title
    the result it got and its lines. A check stands as never run, passed, in any run, or never
    passed, with its last result a fail or a skip; the menu at the start of a run chooses by
    that. The run's results are kept in memory and written at its end, or at the Ctrl-C that stops
    it, when asked to keep them; nothing else writes the file. One file is one board's, and one
    BMC's where the build has a UUID."""

    DONE = ("PASS", "INFO")  # the results a check has passed with
    ORDER = ("FAIL", "SKIP", "PASS", "INFO")  # a check's result is the first of these among its lines
    FALLBACK_UUID = "58893887-8974-2487-2389-389233423423"  # vpd.c's, on a build without HWINFO

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.data = json.load(f)
        except FileNotFoundError:
            self.data = {"board": None, "target": None, "uuid": None, "updated": None, "runs": []}
        except ValueError as e:
            raise CheckError(f"{path}: not a status file: {e}") from None
        if not isinstance(self.data, dict) or not isinstance(self.data.get("runs"), list):
            raise CheckError(f"{path}: not a status file")
        self.exists = self.data["runs"] != [] or self.board is not None
        self.run = None  # the run in progress, the last of the runs

    @property
    def board(self):
        return self.data.get("board")

    @property
    def runs(self):
        return self.data["runs"]

    def start(self, board, target, uuid):
        """Take the file for this board's campaign; another board's, or another BMC's, is refused."""
        if self.board and self.board != board:
            raise CheckError(f"{self.path} is {self.board}'s campaign, not {board}'s")
        if uuid and self.data.get("uuid") and uuid != self.data["uuid"]:
            raise CheckError(f"{self.path} is the campaign of the BMC with UUID {self.data['uuid']}, not {uuid}")
        self.data["board"] = board
        self.data["target"] = target or self.data.get("target")
        self.data["uuid"] = uuid or self.data.get("uuid")

    def results(self, check):
        """The check's results across the runs, oldest first, (status, when) each."""
        t = title(check)
        return [(run["results"][t]["status"], run["results"][t]["when"])
                for run in self.runs if t in run.get("results", {})]

    def last(self, check):
        """The check's last result and when, (None, None) when it has not run."""
        results = self.results(check)
        return results[-1] if results else (None, None)

    def passed(self, check):
        return any(status in self.DONE for status, _ in self.results(check))

    def standing(self, check):
        """How the check stands: passed, in any run; else never run, or by its last result
        skipped or failed."""
        if self.passed(check):
            return "passed"
        status, _ = self.last(check)
        if status is None:
            return "never run"
        return "skipped" if status == "SKIP" else "failed"

    def begin(self, mode, picked=None):
        """Open a run, in memory until finish() keeps it; picked is the titles chosen by number or
        by --test, for the next run to do again."""
        self.run = {"when": self.now(), "mode": mode, "results": {}}
        if picked:
            self.run["picked"] = picked
        self.runs.append(self.run)

    def record(self, check, lines):
        statuses = [line.partition(":")[0] for line in lines]
        status = next((s for s in self.ORDER if s in statuses), "INFO")
        self.run["results"][title(check)] = {"status": status, "when": self.now(), "lines": lines}

    def finish(self, keep, note="", stopped=False):
        """Close the run: written to the file with its end, the note and whether it was stopped
        short, or forgotten, the file untouched."""
        if keep:
            self.run["ended"] = self.now()
            if note:
                self.run["note"] = note
            if stopped:
                self.run["stopped"] = True
            self.save()
        else:
            self.runs.remove(self.run)
        self.run = None

    def save(self):
        self.data["updated"] = self.now()
        tmp = f"{self.path}.tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=1)
            f.write("\n")
        os.replace(tmp, self.path)

    def describe(self):
        """The file and its runs so far, in a line."""
        if not self.runs:
            return f"{self.path}, no run yet"
        last = self.runs[-1]
        stopped = sum(1 for run in self.runs if run.get("stopped"))
        return (f"{self.path}, {len(self.runs)} run{'s' if len(self.runs) != 1 else ''} before, the last "
                f"{when_text(last['when'])} ({mode_text(last)})" + (f", {stopped} stopped short" if stopped else ""))

    def summary(self, checks):
        """How the checks stand: how many never run, never passed, failed or skipped last, and passed."""
        counts = {"never run": 0, "failed": 0, "skipped": 0, "passed": 0}
        for check in checks:
            counts[self.standing(check)] += 1
        return (f"{counts['never run']} never run, {counts['failed']} failed and never passed, "
                f"{counts['skipped']} skipped and never passed, {counts['passed']} passed")

    @staticmethod
    def now():
        return time.strftime("%Y-%m-%dT%H:%M:%S")


def when_text(when):
    """A file's timestamp to the minute, for a line."""
    return (when or "").replace("T", " ")[:16]


def mode_text(run):
    """What a run was asked to do, as the file has it."""
    picked = run.get("picked")
    return f"{len(picked)} picked" if picked else run["mode"]


# What a run can be asked to do, by the key pressed at the menu: the word the file keeps, what the
# menu says, and whether a check is in by its standing; 4 picks by name instead
MODES = {
    "1": ("all", "run every check again", lambda standing: True),
    "2": ("never passed", "run the checks that have never passed", lambda standing: standing != "passed"),
    "3": ("never passed, not skipped", "run the checks that have never passed and were not skipped last time",
          lambda standing: standing in ("never run", "failed")),
    "4": ("picked", "pick checks from a list", None),
}


def standing_lines(campaign, checks):
    """Where each check stands, a line each: its standing, its last result and when, its title;
    and before them the runs, when, what they ran, their note, and whether stopped short."""
    lines = ["Runs:"] if campaign.runs else ["Runs: none yet"]
    for run in campaign.runs:
        n = len(run.get("results", {}))
        lines.append(f"  {when_text(run['when'])}  {n:3} check{'s' if n != 1 else ''}, {mode_text(run)}"
                     + (f": {run['note']}" if run.get("note") else "") + ("  (stopped short)" if run.get("stopped") else ""))
    lines.append("Checks:")
    for check in checks:
        status, when = campaign.last(check)
        lines.append(f"  {campaign.standing(check):9} {status or '-':4} {when_text(when):16} {title(check)}")
    return lines




class Interrupts:
    """SIGINT, Ctrl-C anywhere but at a prompt, taken on the event loop for the run: each one
    cancels the main task, which the run loop catches the first time, to stop and offer the
    results so far, and lets through after that, to quit with the file untouched. Ctrl-C at a
    prompt is a KeyboardInterrupt from read_key or read_line, counted as it is pressed, and goes
    the same ways."""

    run = None  # the run's, in which a Ctrl-C at a prompt is counted

    def __init__(self, task):
        self.task = task
        self.count = 0
        Interrupts.run = self

    def __call__(self):
        self.count += 1
        self.task.cancel()


def prompt_ctrl_c():
    """A Ctrl-C at a prompt, to raise: counted now, not where it is caught, as a second Ctrl-C at a
    cleanup's prompt is raised in place of the first, which then never reaches the run loop."""
    if Interrupts.run is not None:
        Interrupts.run.count += 1
    return KeyboardInterrupt()


async def read_key(prompt):
    """A key pressed at the prompt, echoed: "" for Enter, "\x1b" for Esc, else the character, or
    the whole sequence that a key such as an arrow sends, which starts with Esc too. A line, as
    input() gives it, when stdin is not a terminal. Ctrl-C and Ctrl-D raise as input() would.
    The key is read on the event loop, not a thread, so nothing is left to wait for at exit."""
    if not sys.stdin.isatty():
        return await asyncio.to_thread(input, prompt)
    # A key typed before the prompt is up is not its answer. Dropped before the prompt is printed:
    # after it, the answer itself may be waiting
    termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    print(prompt, end="", flush=True)
    fd = sys.stdin.fileno()
    attrs = termios.tcgetattr(fd)
    raw = termios.tcgetattr(fd)
    raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSADRAIN, raw)
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    loop.add_reader(fd, lambda: ready.done() or ready.set_result(None))
    try:
        await ready
        key = os.read(fd, 1).decode(errors="replace")
        # The rest of an arrow's or other key's sequence follows at once; Esc alone has none
        while key.startswith("\x1b") and select.select([fd], [], [], 0.05)[0]:
            key += os.read(fd, 16).decode(errors="replace")
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
    if key == "\x03":
        raise prompt_ctrl_c()
    if key == "\x04":
        raise EOFError
    if key in ("\r", "\n"):
        key = ""
    print(key if key.isprintable() else "", flush=True)
    return key


async def read_line(prompt):
    """A line typed at the prompt, without its end; input() when stdin is not a terminal. Read a
    key at a time as read_key does, with Backspace, so that Ctrl-C and Ctrl-D act at once, as
    they do at input(), and not at the Enter after them."""
    if not sys.stdin.isatty():
        return await asyncio.to_thread(input, prompt)
    termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)  # nothing typed ahead, as in read_key
    print(prompt, end="", flush=True)
    fd = sys.stdin.fileno()
    attrs = termios.tcgetattr(fd)
    raw = termios.tcgetattr(fd)
    raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSADRAIN, raw)
    loop = asyncio.get_running_loop()
    text = ""
    try:
        while True:
            ready = loop.create_future()
            loop.add_reader(fd, lambda: ready.done() or ready.set_result(None))
            try:
                await ready
                keys = os.read(fd, 64).decode(errors="replace")
            finally:
                loop.remove_reader(fd)
            # A read can bring several keys, as a pasted word and its Enter. One with an Escape in it
            # is an arrow or a function key, no key here, and is left out whole
            if "\x1b" in keys:
                continue
            for key in keys:
                if key == "\x03":
                    raise prompt_ctrl_c()
                if key == "\x04":
                    raise EOFError
                if key in ("\r", "\n"):
                    return text
                if key in ("\x7f", "\b"):
                    if text:
                        text = text[:-1]
                        print("\b \b", end="", flush=True)
                elif key.isprintable():
                    text += key
                    print(key, end="", flush=True)
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, attrs)  # what a paste holds behind its line is not for the operator's shell
        print(flush=True)


async def ask_operator(text, question=False, word=""):
    """Say what to do and wait for Enter, or ask what is seen and wait for y or n; s skips either,
    and a key acts as pressed. Returns "y", "n" or "s". With word, leave that a key pressed by habit
    must not give: "y" for the word typed out at a terminal, "s" for anything else, "n" with no
    terminal to type it at."""
    if word:
        if not sys.stdin.isatty():
            return "n"
        answer = await read_line(f"  >> {text} [type {word}, or Enter to skip] ")
        return "y" if answer.strip().lower() == word else "s"
    if question:
        hint = "y/n, or s to skip"
        answers = {"y": "y", "yes": "y", "n": "n", "no": "n", "s": "s", "skip": "s"}
    else:
        hint = "Enter, or s to skip"
        answers = {"": "y", "y": "y", "yes": "y", "s": "s", "skip": "s", "n": "s", "no": "s"}
    while True:
        answer = await read_key(f"  >> {text} [{hint}] ")
        answer = answer.strip().lower()
        if answer in answers:
            return answers[answer]


async def main():
    parser = argparse.ArgumentParser(description="Validate a board's MCU pins and buses through the BMC shell",
                                     epilog=f"check groups: {', '.join(KINDS)}")
    parser.add_argument("bmc", nargs="?", metavar="BMC",
                        help="BMC address: https, or http when only port 80 answers, which needs --insecure; or give its "
                        "console with --tty instead")
    parser.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                        help="BMC admin password over the network (default $WALLABMC_PASSWORD, else prompted for)")
    parser.add_argument("-k", "--insecure", action="store_true",
                        help="reach the BMC insecurely: over http, the password in the clear, or over https without "
                        "verifying its certificate; not with --tty")
    parser.add_argument("--tty", metavar="DEV",
                        help="the BMC's serial console, /dev/ttyUSB2: the shell is driven there, with no network")
    parser.add_argument("--baud", type=int, default=115200, help="the console tty's rate (default 115200)")
    parser.add_argument("--far-tty", metavar="ROUTE/CONSOLE=DEV", action="append", default=[],
                        help="a tty on this machine at the far end of a console's mux route, for the uart group: "
                        "USB/Host=/dev/ttyUSB7 is the USB bridge's channel for the Host console, Header/RCPU=/dev/ttyUSB8 "
                        "a serial cable on the RCPU console's header, each looped through; without it the operator "
                        "answers for a terminal on the tty; BMC/Host=/dev/ttyACM0 a tty at the console's own far end, "
                        "its pads, which the BMC sends to and receives from")
    parser.add_argument("--ftdi", metavar="NAME=URL", action="append", default=[],
                        help="a USB bridge channel on this machine, as the tables name it, U73A, U73B or U42A on the SLT, "
                        "and its pyftdi URL, ftdi://ftdi:4232h:SERIAL/1 for channel A of the FT4232H with that serial "
                        "number, /2 for B: the script drives its lines itself, in bitbang mode, where the prompts would "
                        "ask for a one-liner, and reads TDO there for the jtag group")
    parser.add_argument("--far-i2c", metavar="BUS=URL", action="append", default=[],
                        help="an I2C master on this machine at the far end of a bus the BMC can answer on, the SoC link: "
                        "i2c1=ftdi://ftdi:232h/1, an FTDI in pyftdi's I2C mode, AD0 SCL, AD1 and AD2 SDA, AD7 to SCL for "
                        "clock stretching, at the bus's level, 1.8 V on the SLT; the script makes the BMC a target and "
                        "writes and reads it from there")
    parser.add_argument("--scope-channels", type=int, default=SCOPE_CHANNELS, metavar="N",
                        help=f"the oscilloscope's channels, for the power group's rails check: the reference rail and N-1 "
                        f"others a pass (default {SCOPE_CHANNELS})")
    parser.add_argument("--hse-minutes", type=int, metavar="MINUTES",
                        help="measure HSE in the clock group for this long, in place of about five minutes, where the "
                        "MCU's timing is in doubt: 100 give about 1 ppm for each 6 ms of the uptime read's round trip")
    parser.add_argument("--board", choices=sorted(BOARDS), help="the board, when the BMC's board target does not say")
    parser.add_argument("--only", metavar="GROUPS", help="run these check groups alone, comma separated")
    parser.add_argument("--skip", metavar="GROUPS", help="leave these check groups out, comma separated")
    parser.add_argument("--test", metavar="PATTERN", action="append", default=[],
                        help="run the checks whose titles contain PATTERN alone, case ignored, whatever their "
                        "standing in --status FILE; repeatable")
    parser.add_argument("--status", metavar="FILE", default="status.json",
                        help="keep the results across runs in FILE, one board's (default status.json): the run "
                        "starts with where the campaign stands and a menu of what to run")
    parser.add_argument("--all", action="store_true", help="run every check again, asking no menu")
    parser.add_argument("--batch", action="store_true", help="no operator: skip the checks that need hands")
    parser.add_argument("--overwrite", metavar="GROUPS",
                        help="sd, nor or both, comma separated: the card in the slot, or the whole boot flash, may be "
                        "OVERWRITTEN by that group's checks, and the board is ready for its jobs: nothing is asked "
                        "before them")
    parser.add_argument("--list", action="store_true",
                        help="list the checks and exit: where each stands in the status file, or their headings "
                        "when there is no file yet")
    args = parser.parse_args()

    def groups(arg):
        kinds = set(filter(None, (arg or "").split(",")))
        if kinds - set(KINDS):
            parser.error(f"no such check group: {', '.join(sorted(kinds - set(KINDS)))}")
        return kinds

    only, skip, overwrite = groups(args.only), groups(args.skip), groups(args.overwrite)
    if overwrite - {"sd", "nor"}:
        parser.error(f"--overwrite takes sd and nor, not {', '.join(sorted(overwrite - {'sd', 'nor'}))}")
    far_ttys = {}
    for arg in args.far_tty:
        key, _, dev = arg.partition("=")
        if not dev or key.count("/") != 1:
            parser.error(f"--far-tty takes route/console=DEV, not {arg!r}")
        far_ttys[key] = dev
    ftdis = {}
    for arg in args.ftdi:
        name, _, url = arg.partition("=")
        if not name or not url.startswith("ftdi://"):
            parser.error(f"--ftdi takes NAME=ftdi://..., not {arg!r}")
        ftdis[name] = url
    far_i2c = {}
    for arg in args.far_i2c:
        bus, _, url = arg.partition("=")
        if not bus or not url.startswith("ftdi://"):
            parser.error(f"--far-i2c takes BUS=ftdi://..., not {arg!r}")
        far_i2c[bus] = url
    if args.scope_channels < 2:
        parser.error("--scope-channels takes 2 or more")
    if args.hse_minutes is not None and args.hse_minutes < 1:
        parser.error("--hse-minutes takes 1 or more")
    tests = [t.lower() for t in args.test]
    selected = lambda check: ((not only or KIND_OF[type(check)] in only) and KIND_OF[type(check)] not in skip
                              and (not tests or any(t in title(check).lower() for t in tests)))
    try:
        campaign = Campaign(args.status)
    except CheckError as e:
        parser.error(str(e))

    if args.list:
        board = args.board or campaign.board
        if not board:
            parser.error(f"--list needs --board, {campaign.path} not naming the board")
        if campaign.board and board != campaign.board:
            parser.error(f"{campaign.path} is {campaign.board}'s campaign, not {board}'s")
        checks = list(filter(selected, BOARDS[board]))
        if campaign.exists:
            print("\n".join(standing_lines(campaign, checks)))
            print(f"{len(checks)} checks: {campaign.summary(checks)}")
        else:
            for check in checks:
                print("\n".join(heading(check)))
        return 0
    if not args.tty and not args.bmc:
        parser.error("the BMC's address, or its console with --tty, is needed")
    if args.tty and args.bmc:
        parser.error("the BMC's address or its console with --tty, not both: every group runs on the console")
    if args.bmc:
        try:
            url = one_address(bmc_url(args.bmc, args.insecure))
        except ValueError as e:
            parser.error(str(e))
        except OSError as e:
            parser.error(f"{args.bmc}: {os_error_text(e)}")
        if args.password is None:
            try:
                args.password = getpass.getpass("BMC password: ")
            except EOFError:  # no terminal to ask at
                parser.error("no password: give -p or $WALLABMC_PASSWORD")
    link = TtyLink(args.tty, args.baud) if args.tty else WsLink(url, args.password, args.insecure)

    counts = {}

    def report(status, kind, what, detail):
        counts[status] = counts.get(status, 0) + 1
        report_line(status, kind, what, detail)

    loop = asyncio.get_running_loop()
    interrupts = Interrupts(asyncio.current_task())
    loop.add_signal_handler(signal.SIGINT, interrupts)
    try:
        rc = await run_checks(link, args, selected, report, counts, far_ttys, ftdis, far_i2c, campaign, interrupts,
                              overwrite)
    except CheckError as e:
        print(f"{link.name}: {e}", file=sys.stderr)
        if isinstance(e, LinkLost):
            print(f"{link.name}: the rails may be held and the host on: type `power release` and "
                  "`power off` in the shell of the BMC under test, and of no other", file=sys.stderr)
        rc = 2
    except EOFError:
        print("stdin closed at a prompt: --batch runs with nobody at the bench", file=sys.stderr)
        rc = 2
    finally:
        loop.remove_signal_handler(signal.SIGINT)
    return rc if rc else 1 if counts.get("FAIL") else 0


async def choose(campaign, checks, args):
    """What this run does: the menu's answer, or the command line's with --all or --test, or the
    never-passed checks with --batch or no terminal. Returns the mode's word, the titles when
    picked, and the checks chosen, none when nothing stands to run or the menu was quit."""
    last = campaign.runs[-1] if campaign.runs else None
    default = next((k for k, (word, _, _) in MODES.items() if last and word == last["mode"]), "2")
    again = [check for check in checks if title(check) in (last or {}).get("picked", [])]  # last time's picks
    interactive = not (args.all or args.test or args.batch) and sys.stdin.isatty()
    while True:
        picked = None
        if args.all:
            key = "1"
        elif args.test:
            key = "4"
        elif not interactive:
            key = "2"
        else:
            print("What do you want to do?")
            print("  0  show where each check stands")
            for k, (_, what, _) in MODES.items():
                print(f"  {k}  {what}")
            print("  q  quit, running nothing (or Esc)")
            if again:
                print(f"  Enter [run the same {len(again)} check{'s' if len(again) != 1 else ''} as last time]")
            else:
                print(f"  Enter [{MODES[default][1]}{', as last time' if last else ''}]")
            key = await read_key("> ")
            if key == "0":
                print("\n".join(standing_lines(campaign, checks)))
                continue
            if key.strip().lower() in ("q", "\x1b"):
                return None, None, []
            if key == "" and again:
                return "picked", [title(check) for check in again], again
            key = key or default
            if key not in MODES:
                continue
        word, what, fits = MODES[key]
        if key == "4":
            chosen = await pick(checks) if interactive else checks  # --test is in the selection already
            picked = [title(check) for check in chosen]
        else:
            chosen = [check for check in checks if fits(campaign.standing(check))]
        if chosen:
            return word, picked, chosen
        print(f"Nothing to run: no check stands as {word}" if key != "4" else "Nothing to run: none picked")
        if not interactive:
            return word, picked, []


async def pick(checks):
    """Checks picked from the list of them all, numbered: numbers and ranges typed, as 3 5 8-10,
    with spaces or commas between. Returns the checks picked, in the list's order; none when the
    line was empty."""
    for i, check in enumerate(checks, 1):
        print(f"  {i:3}  {title(check)}")
    while True:
        line = (await read_line("Which, by number, as 3 5 8-10: ")).strip()
        if not line:
            return []
        numbers = set()
        for item in line.replace(",", " ").split():
            a, _, b = item.partition("-")
            if not (a.isdigit() and (b.isdigit() or not b)):
                numbers = None
                break
            numbers.update(range(int(a), int(b or a) + 1))
        if numbers is None or not numbers or min(numbers) < 1 or max(numbers) > len(checks):
            print(f"Numbers from 1 to {len(checks)}, and ranges, with spaces or commas between")
            continue
        return [checks[n - 1] for n in sorted(numbers)]


async def campaign_end(campaign, args, checks, stopped=False):
    """Close the run: at a terminal, whether to keep its results, those so far when stopped, and a
    note on it; else kept as it is. Nothing is kept of a run with no result yet."""
    ran = len(campaign.run["results"])
    keep, note = bool(ran), ""
    if ran and not args.batch and sys.stdin.isatty():
        what = f"the {ran} result{'s' if ran != 1 else ''} so far" if stopped else "this run"
        hint = "Enter, or n to drop them, Ctrl-C too" if stopped else "Enter, or n to drop it"
        while True:
            key = (await read_key(f"Keep {what} in {campaign.path}? [{hint}] ")).strip().lower()
            if key in ("", "y"):
                break
            if key == "n":
                keep = False
                break
        if keep:
            note = (await read_line("A note on this run, or Enter for none: ")).strip()
    campaign.finish(keep, note, stopped)
    print(f"{campaign.path}: {'run kept' if keep else 'run dropped' if ran else 'nothing to keep'}; "
          f"{campaign.summary(checks)}")


async def booted(sh, cmd, timeout=CMD_TIMEOUT):
    """A command the shell refuses until the BMC's boot is over, typed again until it takes it, for
    up to 30 s: its output."""
    loop = asyncio.get_running_loop()
    end = loop.time() + 30
    while True:
        out = await sh.run(cmd, timeout=timeout)
        if not any("must wait for boot to finish" in line for line in out) or loop.time() >= end:
            return out
        await asyncio.sleep(1)


def saved_on(lines):
    """Whether config show -f says that the BMC powers the host on when it boots: False when its
    flash holds 0, or nothing, from which the boot takes 0; True when it holds another number; None
    when it says neither, as when the item could not be read, or there is no persistent storage,
    which is also what a storage that failed to mount says: a later boot may find a setting there."""
    m = next((m for m in map(SAVED_POWERON.match, map(str.strip, lines)) if m), None)
    if m is None or m.group(1).startswith("(could not read"):
        return None
    return m.group(1) not in ("0", "(not stored)")


async def host_off(sh, name, nucleo):
    """The bench made the run's: auto power-on disabled, saved in the BMC's config, so that the resets
    of the BMC that the checks and their troubleshooting take do not power the host on; then the host
    powered off, as the checks drive pins, muxes and rails it uses. Each said when it was needed.
    False, said, when either cannot be done."""
    # power state first: the shell refuses it until the boot is over, and the config is loaded by
    # then; config show is not refused, and before that it shows the defaults, not what is saved
    try:
        out = await booted(sh, "power state")
    except CheckError as e:
        out = [f"no answer ({e})"]
    if any("must wait for boot to finish" in line for line in out):
        print(f"{name}: the BMC's boot did not finish within 30 s: power state still says "
              f"{' / '.join(out)}", file=sys.stderr)
        return False
    state = out[-1] if out and out[-1].startswith("Host power state: ") else f"no answer ({' / '.join(out)})"
    out = await sh.run("config show")
    auto = next((m for m in map(AUTO_POWERON.match, out) if m), None)
    on = auto is not None and auto.group(1) != "0"
    # The flash as well as what the BMC runs with: a disable whose save failed leaves 0 here and the
    # old setting there, which the next boot takes
    stored = saved_on(await sh.run("config show -f"))
    if on or stored is not False:
        said = await sh.run("config host auto_poweron disable")
        # The shell says disabled even when the save failed: the flash says whether it took
        saved = await sh.run("config show -f") if any("Host auto poweron disabled" in line for line in said) else []
        if saved_on(saved) is not False:
            print(f"{name}: auto power-on {'is enabled' if on or stored else 'may be saved as enabled'}, and could "
                  f"not be disabled for good: config host auto_poweron "
                  f"disable says {' / '.join(said) or 'nothing'}"
                  + (f", and config show -f says {' / '.join(line for line in saved if 'auto' in line or 'storage' in line) or 'nothing of it'}"
                     if saved else ""), file=sys.stderr)
            return False
        was = ("enabled" if on else "saved as enabled in the BMC's flash" if stored
               else "not shown as saved off by config show -f")
        print(f"{name}: auto power-on was {was}: disabled now, and saved, so that a reset of the BMC does not "
              "power the host on")
    if nucleo and state.startswith("no answer"):  # a Nucleo has no host power
        return True
    if state.endswith(": off"):
        return True
    if state.startswith("no answer"):  # a BMC that does not answer is not one to drive pins on
        print(f"{name}: power state: {state}", file=sys.stderr)
        return False
    said = await booted(sh, "power off", timeout=POWER_TIMEOUT)
    now = await sh.value("power state")
    if said or not now.endswith(": off"):
        print(f"{name}: the host is not off, power state said {state!r}, and power off "
              f"{'says ' + ' / '.join(said) if said else 'did not change it'}: {now!r}", file=sys.stderr)
        return False
    print(f"{name}: the host was on, power state said {state!r}: powered off for the checks")
    return True


async def run_checks(link, args, selected, report, counts, far_ttys, ftdis, far_i2c, campaign, interrupts,
                     overwrite=()):
    """Open the shell, name the board, run what the menu chooses, keeping each check's result as it
    ends; 0, 130 when stopped by Ctrl-C, or 2 when the board or the build is not one to test."""
    async with Shell(link) as sh:
        vpd = await sh.run("vpd show")
        target = next((line.partition(": ")[2] for line in vpd if line.startswith("BMC board target: ")), "")
        uuid = next((line.partition(": ")[2] for line in vpd if line.startswith("BMC UUID: ")), "")
        if uuid == Campaign.FALLBACK_UUID:  # a build without HWINFO: not this board's
            uuid = ""
        sh.uuid = uuid
        known = next((b for t, b in TARGETS.items() if target.startswith(t)), None)
        if target.startswith("atlantis_evb") or known == "nucleo":
            print(f"{link.name}: {target!r} has no board-test checks: use the Atlantis SLT's, or the Nucleo's "
                  f"Atlantis variant, test build (docs/board-test.md)", file=sys.stderr)
            return 2
        board = args.board or known
        if args.board and known and args.board != known:
            print(f"{link.name}: its BMC board target is {target!r}, {known}, not {args.board}: --board is "
                  "for a target the script does not know", file=sys.stderr)
            return 2
        if board is None:
            print(f"{link.name}: {'its BMC board target is ' + repr(target) if target else 'no board target from vpd show'}:"
                  f" say which board it is with --board ({', '.join(sorted(BOARDS))})", file=sys.stderr)
            return 2
        checks = list(filter(selected, BOARDS[board]))
        campaign.start(board, target, uuid)
        print(f"SUT: {board} ({target or 'unknown target'}) at {link.name}, "
              + (f"BMC UUID {uuid}" if uuid else "no BMC UUID, the build has the fallback"))
        print(f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"Status: {campaign.describe()}")
        print(f"  {len(checks)} checks: {campaign.summary(checks)}", flush=True)
        out = await sh.run("gpio devices")
        if not any(line.startswith("Device") for line in out):
            print(f"{link.name}: its shell has no gpio command: build the BMC as its test board variant"
                  f" (docs/board-test.md)", file=sys.stderr)
            return 2
        if not await host_off(sh, link.name, board.startswith("nucleo")):
            return 2
        mode, picked, chosen = await choose(campaign, checks, args)
        if not chosen:
            return 0
        campaign.begin(mode, picked)
        print(f"{len(chosen)} checks", flush=True)
        lines = []  # the result lines of the check running, for the campaign

        def collect(status, kind, what, detail):
            lines.append(report_text(status, kind, what, detail))
            report(status, kind, what, detail)

        tester = Tester(sh, collect, None if args.batch else ask_operator, far_ttys, ftdis, far_i2c,
                        None if args.batch else read_line, args.scope_channels, overwrite,
                        args.hse_minutes * 60 if args.hse_minutes else None)
        stopped = None  # what stopped the run short: a Ctrl-C, or the link lost
        try:
            await tester.start()
            for check in chosen:
                print(RULE + "\n" + "\n".join(heading(check)), flush=True)
                lines.clear()
                cut = True  # a check ended by Ctrl-C or a closed stdin has no result, whatever it said so far
                try:
                    await tester.run(check)
                    cut = False
                except LinkLost:  # reported as a FAIL of this check, which counts
                    cut = False
                    raise
                finally:
                    if lines and not cut:
                        campaign.record(check, list(lines))
            print(RULE, flush=True)
        except LinkLost as e:
            stopped = e
        except (KeyboardInterrupt, asyncio.CancelledError):
            # The first Ctrl-C, at a prompt or not, each counted as it came; a cancel from anywhere
            # else is not one
            if interrupts.count != 1:
                raise
            asyncio.current_task().uncancel()
            stopped = "Ctrl-C"
            print(f"\n{RULE}\nStopped by Ctrl-C", flush=True)
        finally:
            if not isinstance(stopped, LinkLost):
                await tester.release()  # the rails, if a check had them held
    summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
    ran = len(campaign.run["results"])
    print(f"{ran} of {len(chosen)} checks ran: {summary or 'no result'}" if stopped else
          f"{len(chosen)} checks: {summary or 'none run'}")
    await campaign_end(campaign, args, checks, bool(stopped))
    if isinstance(stopped, LinkLost):
        raise stopped
    return 130 if stopped else 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except (KeyboardInterrupt, asyncio.CancelledError):
        sys.exit(130)
