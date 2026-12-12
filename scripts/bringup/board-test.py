#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Validate a board's MCU pins and buses through the BMC shell.

Runs against a WallaBMC built with the board-test snippet, which adds the
Zephyr gpio, i2c, spi and flash shells (see docs/board-test.md), over the
network or over the BMC's console UART:

    scripts/bringup/board-test.py -k 192.168.1.5
    scripts/bringup/board-test.py -k --only i2c,mux 192.168.1.5
    scripts/bringup/board-test.py --tty /dev/ttyUSB2
    scripts/bringup/board-test.py --list --board atlantis_slt

The checks are in groups. Those the MCU can do by itself run unattended:
the levels of its inputs, the select lines of each mux read back on every
route, a scan of each I2C bus and a read of the devices on it, a read of
the boot flash, the Nucleo variant's NOR at rising SPI clocks. The rest
need hands: a DIP switch section to flip while the MCU reads its line, a
pin the MCU drives while a meter is on its test point, a jumper between
two pins, a line driven from the USB bridge. Each of those says what to do
and waits for Enter, or asks what is seen and takes y or n, as pressed;
s skips one, and --batch skips them all.

Every check starts with a line saying what it tests, and each of its steps
ends with a PASS, FAIL, SKIP or INFO line; the exit status is 1 when any
failed.
Over the network the password is -p, $WALLABMC_PASSWORD or prompted for,
and the websockets package is needed; over the console UART neither is.
"""

import argparse
import asyncio
import binascii
import getpass
import os
import re
import ssl
import sys
import termios
import tty
from dataclasses import dataclass, field
from urllib.parse import urlsplit

# The shell's prompt, bmc:~$ on the websocket (CONFIG_SHELL_WEBSOCKET_PROMPT) and uart:~$ on the
# console UART, at the end of what has arrived; and at the start of a line the shell reprinted
PROMPT = re.compile(r"\w+:~\$ $")
PROMPT_LINE = re.compile(r"^\w+:~\$ ")
CMD_TIMEOUT = 10  # seconds for the prompt to come back after a command
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[0-9@-Z\\-_])")  # VT100 sequences the shell writes
# A log line, which shares the shell's channel: on the console UART with its level and a line end,
# on the websocket as a frame of its own with neither
LOGLINE = re.compile(r"^\[\d\d:\d\d:\d\d\.\d{3},\d{3}\] ")
# A log line's parts: the console's carry the level, the websocket's do not
LOGSTAMP = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\.(\d{3}),(\d{3})\] (?:<\w+> )?(?P<module>\S+): (?P<msg>.*)$")
POWER_TIMEOUT = 30  # eleven steps of up to a second each, and their settling
# What "jtag loop" and "console loop" print
JTAG_LOOP = re.compile(r"^\S+ \S+: (\d+) bits, (\d+) wrong(?:, first at bit (\d+))?, (\d+) us$")
UART_LOOP = re.compile(r"^\S+ (?:to \S+ )?at (\d+) baud: (\d+) sent, (\d+) back, (\d+) wrong(, errors:.*)?$")
HEXDUMP = re.compile(r"^[0-9A-Fa-f]{8}: ((?:[0-9a-f]{2}\s+)+)\|")  # shell_hexdump_line
# A row of "flash_map list": id, device address, device name, label, offset, size
FLASH_MAP_ROW = re.compile(r"^\s*\d+\s+0x[0-9a-fA-F]+\s+(?P<dev>\S+)\s+(?P<label>\S+)\s+0x(?P<off>[0-9a-fA-F]+)\s+0x(?P<size>[0-9a-fA-F]+)\s*$")
FLASH_TEST_CHUNK = 0x1000  # CONFIG_FLASH_SHELL_BUFFER_SIZE, the most one "flash test" takes
NOR_READ = re.compile(r"^\S+: (\d+) bytes at 0x([0-9a-f]+) at (\d+) Hz, (\d+) passes: crc32 ([0-9a-f]{8})$")  # "nor read"
# "nor id", "nor fill" and "nor verify"
NOR_ID = re.compile(r"^\S+: JEDEC ID (?P<id>[0-9a-f]{2} [0-9a-f]{2} [0-9a-f]{2}|not read in this build), (?P<size>\d+) bytes "
                    r"in sectors of (?P<sector>\d+)$")
NOR_FILL = re.compile(r"^\S+: (\d+) bytes at 0x[0-9a-f]+ erased and written with seed 0x[0-9a-f]+ in (\d+) ms: "
                      r"(\d+) sectors failed to erase, (\d+) to write$")
NOR_VERIFY = re.compile(r"^\S+: (\d+) bytes at 0x[0-9a-f]+ read back against seed 0x[0-9a-f]+ in (\d+) ms: (\d+) sectors wrong$")
NOR_SECTORS = re.compile(r"^\S+: (erase failed in|write failed in|wrong) sectors (.*)$")
NOR_FIRST = re.compile(r"^\S+: first wrong byte at .*$")
SPI_READ_BYTES = 4096  # what the SPI check reads at each rate: the flash check's 4 KiB
SPI_READ_PASSES = 16  # and how many times over
UART_LOOP_BYTES = 256  # what a console loop sends at each rate, console loop's most
UART_LOOP_PASSES = 16  # and how many times over
SENSOR = re.compile(r"^Sensor (\S+): (-?\d+\.\d+) °C$")  # what "sensors show" prints
UPTIME = re.compile(r"^Uptime: (\d+) ms$")  # what "kernel uptime" prints
RESET_WAIT = 15  # seconds for the operator to press the reset button once asked


def log_entry(line):
    """A log line as (seconds into the day, module, message), or None for anything else."""
    m = LOGSTAMP.match(line)
    if not m:
        return None
    h, mi, s, ms, us = (int(x) for x in m.groups()[:5])
    return h * 3600 + mi * 60 + s + ms / 1000 + us / 1e6, m.group("module"), m.group("msg")
KINDS = ("read", "sensor", "mux", "switch", "drive", "loop", "external", "i2c", "flash", "spi", "jtag", "uart", "power",
         "reset")


class CheckError(Exception):
    """A check that cannot be made: the shell command is missing, the BMC did not answer."""


class LinkLost(CheckError):
    """The shell did not come back after the BMC was reset or unpowered: the run cannot go on."""


# ---------------------------------------------------------------------------
# What a board has: the tables at the end of this file are made of these


@dataclass(frozen=True)
class Pin:
    """An MCU pin by its STM32 name, PD10, and the signal on it."""

    name: str
    signal: str = ""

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


@dataclass
class Sensor:
    """A reading of the firmware's own, from "sensors show", judged against a range: the MCU's die
    temperature, which on a bench is the room's plus its own few degrees."""

    name: str
    what: str
    low: float
    high: float


@dataclass
class MuxLines:
    """A mux's select lines read back on each route. The firmware drives them, and they are read
    as it sees them, so each must read the bit of the route's state."""

    mux: str
    lines: list  # Pins in bit order, as the gpio-mux controller's mux-gpios
    states: dict  # route -> controller state, as the wallabmc,mux node's mux-states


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


@dataclass
class Watch:
    """An output the firmware drives by itself, which the operator watches: a status LED."""

    pin: Pin
    what: str  # what the firmware does with it, as a bare verb: "blink twice a second"
    where: str  # what to watch


@dataclass
class Loop:
    """Two pins the operator jumpers together: one drives, the other reads, then the other way."""

    a: Pin
    b: Pin
    how: str


@dataclass
class External:
    """An input something off the MCU drives: the operator does so and the MCU sees it change."""

    pin: Pin
    how: str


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
class Flash:
    """A flash device to identify, routing its mux to the MCU first: its JEDEC ID read with "nor
    id" and judged against jedec, the bytes the chip must give, or reported. Then, if the operator
    says so, erased, written and read back over its test partition, the one labelled test in the
    build's flash map ("" for none)."""

    dev: str
    name: str
    mux: str = ""
    route: str = ""
    test: str = "board-test"
    jedec: str = ""  # the JEDEC ID as "nor id" prints it, "c2 20 18", or "" to report what it is


@dataclass
class Fill:
    """The whole of a flash device erased, written with a pattern and read back, with "nor fill"
    and "nor verify", once the operator says so, everything on it being lost: the sectors that
    fail to erase or write, and those that read back wrong, are listed. Its mux is routed to the
    MCU first."""

    dev: str
    name: str
    mux: str = ""
    route: str = ""


@dataclass
class Spi:
    """A SPI NOR read at rising clock rates: the first 4 KiB of its test partition, by the
    board-test build's "nor read", 16 times at each, must come back the same throughout. The STM32 takes the largest
    power-of-two division of its 108 MHz APB2 clock that is not above the rate asked for, and
    54 MHz, half of it, is as fast as its SPI goes."""

    dev: str  # the chip's node label, as nor read takes it
    name: str
    rates: tuple = (843_750, 1_687_500, 3_375_000, 6_750_000, 13_500_000, 27_000_000, 54_000_000)
    test: str = "board-test"  # the partition read, the one the flash check writes


@dataclass
class JtagLoop:
    """A JTAG chain looped at its far end: each output jumpered to TDO in turn, and a pattern the
    bit-bang drives read back through "jtag loop", as fast as the GPIOs go."""

    chain: str  # the node's label, as jtag loop takes it
    lines: list  # (the line as jtag loop takes it, its Pin, its far end)
    tdo: str  # the far end of TDO
    bits: int = 1000


@dataclass
class JtagPath:
    """A JTAG chain's usb route: the mux on usb and the chain's TDI jumpered to TDO at the far end,
    so that the USB bridge sees its own bit back, driven from this PC with pyftdi in bitbang mode
    as the external checks are, the operator saying whether TDO followed. The bridge's half of the
    mux, which a loop through the BMC never crosses."""

    chain: str
    mux: str
    where: str  # the jumper
    how: str  # the bridge's channel and bits, for the pyftdi one-liner in the table's comment
    route: str = "usb"


@dataclass
class UartLoop:
    """A host console's UART looped at its far end, TX to RX, and a pattern sent and read back by
    "console loop" at each baud rate: the devicetree's must work, the rest are reported."""

    console: str  # the node's label, as console loop takes it
    where: str  # the jumper
    baud: int  # the devicetree's rate
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000, 6000000)


@dataclass
class UartCross:
    """Two host consoles wired to each other at the far end, each TX to the other's RX, and a
    pattern sent from each and read back on the other by "console loop" at each baud rate: a
    receiver against the other transmitter's clock, which a loopback never is, so a baud rate
    off on one UART shows. Run after the loopbacks, and skipped when either failed, so that a
    failure here is read against single paths known to be good."""

    a: str  # the consoles' node labels
    b: str
    where: str  # the two wires
    baud: int  # the rate both must hold, the higher of their devicetree rates
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000, 6000000)


@dataclass
class Reset:
    """The MCU's reset button: pressed once the check is watching, the shell must go away and come
    back with an uptime shorter than the wait, over the console or the network alike."""

    button: str
    signal: str = "NRST"
    boot: float = 90  # seconds for the shell to be back, the network's DHCP included


@dataclass
@dataclass
class UartPath:
    """A host console's UART looped at its far end as UartLoop has it, but with its mux on another
    route, usb or header, so that the near end is a tty on this PC: the USB bridge's channel, or a
    USB serial cable on the header. A pattern goes out of that tty and must come back to it at each
    baud rate, the BMC's UART out of the path: the halves of the mux a loopback through the BMC
    never crosses. The tty is given with --far-tty route/console=DEV."""

    console: str
    mux: str
    route: str
    port: str  # what the tty is: the bridge's channel, or the cable and where it goes
    where: str  # the jumper at the far end
    baud: int  # the devicetree's rate, which must work
    bauds: tuple = (115200, 460800, 921600, 1500000, 3000000)  # the rates termios names, to 3 Mbaud


@dataclass
class Pmic:
    """The PMICs to read at each stage of the power sequence: (what, address, register, judge,
    required), the judge taking the register byte and whether the host is on. One that does not
    answer fails the stage when required, and is reported otherwise."""

    bus: str
    need: str  # what must be so for the MCU to reach them
    reads: list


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


def mhz(rate):
    return f"{rate / 1e6:.3g}"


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


# ---------------------------------------------------------------------------
# The BMC shell, over its websocket or over the console UART


def bmc_url(arg):
    """The BMC argument split into its parts, or a ValueError saying what is wrong with it."""
    try:
        u = urlsplit(arg if "://" in arg else f"https://{arg}")
        if u.scheme not in ("http", "https") or not u.hostname or u.port == 0:
            raise ValueError
    except ValueError:
        raise ValueError(f"bad BMC {arg!r}, want address, https://address or http://address; a console is --tty") from None
    if u.path.strip("/") or u.query or u.fragment:
        raise ValueError(f"{arg!r}: the BMC takes no path")
    return u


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
        self.ws = await websockets.connect(self.url, ssl=self.ssl, ping_interval=None, close_timeout=2)
        await self.ws.send(f"Auth:admin_{self.password}")  # the prompt follows, or a close for a wrong password

    async def send(self, text):
        await self.ws.send(text)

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
        self.queue = asyncio.Queue()
        self.logs = []

    async def open(self):
        speed = getattr(termios, f"B{self.baud}", None)
        if speed is None:
            raise CheckError(f"{self.baud} baud is not a rate the tty takes")
        self.queue = asyncio.Queue()  # nothing left over from a tty that went away
        try:
            self.fd = os.open(self.dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            tty.setraw(self.fd)
            attrs = termios.tcgetattr(self.fd)
            attrs[2] = (attrs[2] & ~termios.CRTSCTS) | termios.CLOCAL | termios.CREAD
            attrs[4] = attrs[5] = speed
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
        except OSError as e:
            raise CheckError(e.strerror) from None
        asyncio.get_running_loop().add_reader(self.fd, self._readable)
        await self.send("\x03")  # Ctrl-C: the shell drops whatever was half typed on the console

    def _readable(self):
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return
        except OSError as e:
            data = e
        self.queue.put_nowait(data if data else OSError("the tty closed"))

    async def send(self, text):
        data = text.encode()
        while data:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                await asyncio.sleep(0.01)

    async def recv(self, timeout):
        data = await asyncio.wait_for(self.queue.get(), timeout)
        if isinstance(data, Exception):
            raise CheckError(str(data))
        return data.decode(errors="replace")

    async def close(self):
        if self.fd is not None:
            asyncio.get_running_loop().remove_reader(self.fd)
            os.close(self.fd)
            self.fd = None


class Shell:
    """The BMC shell on a link: run() sends a line and returns what it printed."""

    def __init__(self, link):
        self.link = link

    async def __aenter__(self):
        await self.open()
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
        says what the last try said."""
        try:
            await self.link.close()
        except Exception:
            pass
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                await self.open()
                return
            except Exception as e:  # the link's own errors as much as a CheckError
                last = e
                try:
                    await self.link.close()
                except Exception:
                    pass
            if loop.time() >= deadline:
                raise LinkLost(f"no shell back within {timeout:g} s: {last}")
            await asyncio.sleep(1)

    async def run(self, cmd, timeout=CMD_TIMEOUT):
        """Send cmd and return its output lines: without the echo, the prompt, the log lines that
        share the channel, and the escape sequences. None sends nothing and waits for a prompt."""
        if cmd is not None:
            await self.link.send(cmd + "\n")
        text = ""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                text += await self.link.recv(deadline - loop.time())
            except asyncio.TimeoutError:
                tail = ANSI.sub("", text)[-120:]
                raise CheckError(f"{cmd!r}: no prompt back within {timeout} s: {tail!r}") from None
            clean = ANSI.sub("", text).replace("\x07", "")
            m = PROMPT.search(clean)
            if m:
                break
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

    async def drain(self, quiet=0.3):
        """Let what is still arriving go by, until the link has been quiet for a while."""
        while True:
            try:
                await self.link.recv(quiet)
            except asyncio.TimeoutError:
                return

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
        m = re.match(rf"{re.escape(name)}\s+(\S+)\s+of (.*?)(?:, on (\S+) for (.*))?$", line)
        if not m:
            if line.startswith("No mux ") or "command not found" in line:
                return None
            raise CheckError(f"mux {name}: {line}")
        return m.group(1), m.group(4)

    async def route(self, name, route):
        line = await self.value(f"mux {name} {route}")
        if line != f"{name}: {route}":
            raise CheckError(f"mux {name} {route}: {line}")


async def tty_loopback(dev, baud, pattern):
    """Send pattern out of a tty on this PC, raw at baud, and read back what comes while it goes:
    (bytes back, bytes wrong), the wrong ones counted against the pattern, and any beyond it. A
    CheckError for a tty that cannot be opened, or a rate termios does not name."""
    speed = getattr(termios, f"B{baud}", None)
    if speed is None:
        raise CheckError(f"{baud} baud is not a rate the tty takes")
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        raise CheckError(f"{dev}: {e.strerror}") from None
    loop = asyncio.get_running_loop()
    got = bytearray()

    def readable():
        try:
            got.extend(os.read(fd, 4096))
        except OSError:  # nothing yet, or the tty gone: the count says
            pass
    try:
        tty.setraw(fd)
        attrs = termios.tcgetattr(fd)
        attrs[2] = (attrs[2] & ~termios.CRTSCTS) | termios.CLOCAL | termios.CREAD
        attrs[4] = attrs[5] = speed
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        loop.add_reader(fd, readable)
        deadline = loop.time() + 2 + 4 * len(pattern) * 10 / baud  # the wire time, four times over
        data = pattern
        while data and loop.time() < deadline:
            try:
                data = data[os.write(fd, data):]
            except BlockingIOError:
                await asyncio.sleep(0.01)
        while len(got) < len(pattern) and loop.time() < deadline:
            await asyncio.sleep(0.05)
    except OSError as e:
        raise CheckError(f"{dev}: {e.strerror}") from None
    finally:
        loop.remove_reader(fd)
        os.close(fd)
    wrong = sum(a != b for a, b in zip(got, pattern)) + max(0, len(got) - len(pattern))
    return len(got), wrong


# ---------------------------------------------------------------------------
# The checks


class Tester:
    def __init__(self, shell, report, ask, far_ttys=None):
        self.sh = shell
        self.report = report
        self.ask = ask  # async (text, question) -> "y", "n" or "s" to skip; None when running --batch
        self.far_ttys = far_ttys or {}  # "route/console" -> the tty on this PC at that route's far end
        self.uart_failed = set()  # the consoles whose loopback failed at their own rate

    async def hands(self, kind, what, text):
        """Ask the operator to do something; a SKIP result when they, or --batch, decline."""
        if self.ask is None or await self.ask(text) != "y":
            self.report("SKIP", kind, what, "needs hands")
            return False
        return True

    async def seen(self, kind, what, question):
        """Ask the operator whether something is so: True or False, or None with a SKIP result when
        they, or --batch, decline."""
        answer = "s" if self.ask is None else await self.ask(question, question=True)
        if answer == "s":
            self.report("SKIP", kind, what, "needs hands")
            return None
        return answer == "y"

    async def read(self, c):
        await self.sh.conf(c.pin, "i" + c.flags)
        if c.hold and self.ask is not None:
            if not await self.hands("read", c.pin.name, f"Do not press {c.hold} while you press Enter"):
                return
        await self.read_level(c, c.expect, f" while {c.hold} is released" if c.hold else "")
        if c.hold:
            if not await self.hands("read", f"{c.pin.name} with {c.hold} held", f"Hold {c.hold} while you press Enter"):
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

    async def mux_lines(self, c):
        """Route the mux everywhere it goes and read its select lines back."""
        found = await self.sh.mux(c.mux)
        if found is None:
            self.report("SKIP", "mux", c.mux, "is not on this build")
            return
        chosen, holder = found
        if holder:
            self.report("SKIP", "mux", c.mux, f"is held by {holder}")
            return
        lines = " ".join(p.name for p in c.lines)
        try:
            for route, state in c.states.items():
                await self.sh.route(c.mux, route)
                got = "".join([str(await self.sh.get(pin)) for pin in c.lines])
                want = "".join(str((state >> bit) & 1) for bit in range(len(c.lines)))
                if got == want:
                    self.report("PASS", "mux", c.mux, f"on {route}, {lines} read {got}")
                else:
                    self.report("FAIL", "mux", c.mux, f"on {route}, {lines} read {got}, expected {want}")
        finally:
            await self.sh.route(c.mux, chosen)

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
        if not await self.hands("switch", what, f"{c.name} sections {', '.join(str(n) for n, _, _ in c.sections)}"
                                f" will be read from the MCU: {c.mux} is left to the switch until this is done"):
            return
        for _, pin, _ in c.sections:
            await self.sh.conf(pin, "i")  # no pull: the board's pull-ups and the switch decide the level
        lines = " ".join(p.name for _, p, _ in c.sections)
        try:
            n = len(c.sections)
            for pattern in sorted({(1,) * n, (0,) * n} | {tuple(int(i == j) for j in range(n)) for i in range(n)}):
                setting = ", ".join(f"{sec} {'ON' if on else 'OFF'}" for (sec, _, _), on in zip(c.sections, pattern))
                if not await self.hands("switch", what, f"Set {c.name} to {setting} while you press Enter"):
                    return
                got = "".join([str(await self.sh.get(pin)) for _, pin, _ in c.sections])
                want = "".join("0" if on else "1" for on in pattern)  # ON grounds the line
                if got == want:
                    self.report("PASS", "switch", what, f"at {setting}, {lines} read {got}")
                else:
                    self.report("FAIL", "switch", what, f"at {setting}, {lines} read {got}, expected {want}")
        finally:
            # Outputs again, with the polarity the mux driver configured, then the route drives them
            for _, pin, low in c.sections:
                await self.sh.conf(pin, "ol" if low else "o")
            await self.sh.route(c.mux, chosen)
            if self.ask is not None:
                await self.ask(f"Leave {c.name} at {c.restore}; {c.mux} is driven by the MCU again, on {chosen}")

    async def drive(self, c):
        """Both levels in turn, each reported on its own: one wrong says the polarity, both say
        the pin."""
        if self.ask is None:
            # Not driven at all with nobody to look: SYS_RSTN is one of these
            self.report("SKIP", "drive", c.pin.name, "needs hands")
            return
        if not c.owned:
            await self.sh.conf(c.pin, "o")
        was = await self.sh.get(c.pin)
        try:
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
            await self.sh.set(c.pin, was)

    async def watch(self, c):
        seen = await self.seen("drive", c.pin.name, f"Watch {c.where}: does it {c.what}?")
        if seen is None:
            return
        if seen:
            self.report("PASS", "drive", c.pin.name, f"{c.where} is seen to {c.what}, as the firmware drives it")
        else:
            self.report("FAIL", "drive", c.pin.name, f"{c.where} does not {c.what}")

    async def loop(self, c):
        """Without the jumper neither pin moves the other, against its pull; with it, each follows
        the other, high and low, each direction reported on its own."""
        what = f"{c.a.name} and {c.b.name}"
        if not await self.hands("loop", what, f"No jumper on {c.how} while you press Enter"):
            return
        for src, dst in ((c.a, c.b), (c.b, c.a)):
            await self.sh.conf(src, "o")
            got = []
            for level, pull in ((1, "d"), (0, "u")):
                await self.sh.conf(dst, "i" + pull)  # the pull the other way: a short shows
                await self.sh.set(src, level)
                got.append(await self.sh.get(dst))
            await self.sh.conf(src, "i")
            if got == [0, 1]:
                self.report("PASS", "loop", dst.name, f"does not follow {src.name} without the jumper")
            else:
                self.report("FAIL", "loop", dst.name, f"reads {got[0]} with {src.name} high and {got[1]} with it "
                            "low, without the jumper: shorted?")
        if not await self.hands("loop", what, f"Jumper {c.how} while you press Enter"):
            return
        for src, dst in ((c.a, c.b), (c.b, c.a)):
            await self.sh.conf(dst, "i")
            await self.sh.conf(src, "o")
            got = []
            for level in (1, 0):
                await self.sh.set(src, level)
                got.append(await self.sh.get(dst))
            await self.sh.conf(src, "i")
            if got == [1, 0]:
                self.report("PASS", "loop", dst.name, f"follows {src.name} high and low")
            else:
                self.report("FAIL", "loop", dst.name, f"reads {got[0]} with {src.name} high and {got[1]} with it low")

    async def external(self, c):
        await self.sh.conf(c.pin, "i")
        if not await self.hands("external", c.pin.name, f"Leave {c.how} undriven while you press Enter"):
            return
        before = await self.sh.get(c.pin)
        self.report("INFO", "external", c.pin.name, f"reads {before} undriven")
        drive = "low" if before else "high"
        if not await self.hands("external", c.pin.name, f"Drive {c.pin.name} {drive} from {c.how} while you press Enter"):
            return
        after = await self.sh.get(c.pin)
        if after != before:
            self.report("PASS", "external", c.pin.name, f"reads {after} driven {drive} from {c.how}")
        else:
            self.report("FAIL", "external", c.pin.name, f"still reads {before} driven {drive} from {c.how}")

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
                self.report("SKIP", "i2c", c.bus, "needs hands")
                return
            if answer != "y":
                expect = {}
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
                await self.sh.ok(f"i2c speed {c.bus} {c.speed}")

    async def i2c_alert(self, c):
        """The alert armed, seen, disarmed and cleared, each end reported on its own."""
        what = f"{c.name} alert"
        await self.sh.conf(c.pin, "i" + c.flags)
        if await self.sh.get(c.pin):
            self.report("FAIL", "i2c", c.bus, f"{what} is asserted before it is armed: {c.pin.name} reads 1")
            return
        try:
            await self.sh.ok(f"i2c write {c.bus} {c.addr:02x} {c.arm}")
        except CheckError as e:
            self.report("FAIL", "i2c", c.bus, f"{what}: {e}")
            return
        try:
            took = await self.pin_becomes(c.pin, 1, c.within)
            if took is None:
                self.report("FAIL", "i2c", c.bus, f"{what} does not assert within {c.within:g} s of its limit "
                            f"lowered: {c.pin.name} still reads 0")
            else:
                self.report("PASS", "i2c", c.bus, f"{what} asserts {took:.1f} s after its limit is lowered: "
                            f"{c.pin.name} reads 1")
        finally:
            await self.sh.ok(f"i2c write {c.bus} {c.addr:02x} {c.disarm}")
            if c.clear:
                await self.sh.hexdump(f"i2c read {c.bus} {c.addr:02x} {c.clear}")
        took = await self.pin_becomes(c.pin, 0, c.within)
        if took is None:
            self.report("FAIL", "i2c", c.bus, f"{what} stays asserted {c.within:g} s after its limit is put back: "
                        f"{c.pin.name} still reads 1")
        else:
            self.report("PASS", "i2c", c.bus, f"{what} clears with its limit put back: {c.pin.name} reads 0")

    async def pin_becomes(self, pin, level, within):
        """Read the pin until it reads level: the seconds that took, or None once within have passed."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            if await self.sh.get(pin) == level:
                return loop.time() - start
            if loop.time() - start >= within:
                return None
            await asyncio.sleep(0.2)

    async def i2c_scan(self, bus):
        """The addresses that answer a scan of the bus, or None with a FAIL line when there is no
        scan to read."""
        out = await self.sh.run(f"i2c scan {bus}", timeout=30)
        found = set()
        for line in out:
            m = re.match(r"^([0-9a-f]0): (.*)$", line)
            if m:
                found |= {int(t, 16) for t in m.group(2).split() if t != "--"}
        if not any(line.endswith(f"devices found on {bus}") for line in out):
            self.report("FAIL", "i2c", bus, f"scan: {' / '.join(out) if out else 'no answer'}")
            return None
        return found

    async def i2c_speeds(self, c, expect, found):
        """Scan and probe the bus again at each speed: the devices that answered must still, and
        their reads still make sense. A shortfall at or below the devicetree's speed fails."""
        for code, name in c.speeds:
            out = await self.sh.run(f"i2c speed {c.bus} {code}")
            if out:
                self.report("INFO", "i2c", c.bus, f"at {name}: {' / '.join(out)}")
                continue
            now = await self.i2c_scan(c.bus)
            if now is None:
                continue
            short = [f"0x{a:02x} {expect[a]}" for a in sorted(expect.keys() - now)]
            for pname, addr, reg, count, check in c.probes:
                if addr not in now or addr not in found:
                    continue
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
                            f"{sum(a in now for _, a, *_ in c.probes)} reads are good")
            else:
                self.report("FAIL" if code <= c.speed else "INFO", "i2c", c.bus, f"at {name}, missing or wrong: " + ", ".join(short))

    async def behind_mux(self, kind, c):
        """Route the check's mux to its route, if it has one: the route to put back afterwards, or
        None with a SKIP result when the mux is not there or is held."""
        if not c.mux:
            return ""
        found = await self.sh.mux(c.mux)
        if found is None:
            self.report("SKIP", kind, c.dev, f"has no {c.mux} mux on this build")
            return None
        chosen, holder = found
        if holder:
            self.report("SKIP", kind, c.dev, f"is behind {c.mux}, held by {holder}")
            return None
        await self.sh.route(c.mux, c.route)
        return chosen

    async def flash(self, c):
        chosen = await self.behind_mux("flash", c)
        if chosen is None:
            return
        try:
            try:
                ident = await self.nor_id(c.dev)
            except CheckError as e:
                self.report("FAIL", "flash", c.dev, str(e))
                return
            jedec, size, sector = ident
            said = f"JEDEC ID {jedec}, {size // 1024 // 1024} MiB in {sector // 1024} KiB sectors"
            if jedec == "not read in this build":
                self.report("INFO", "flash", c.dev, f"has {size // 1024 // 1024} MiB in {sector // 1024} KiB sectors; "
                            "its JEDEC ID is not read in this build")
            elif not c.jedec:
                self.report("INFO", "flash", c.dev, f"has {said}")
            elif jedec == c.jedec:
                self.report("PASS", "flash", c.dev, f"has {said}")
            else:
                self.report("FAIL", "flash", c.dev, f"has {said}, expected JEDEC ID {c.jedec}")
            if not c.test:
                return
            if not await self.hands("flash", c.dev, f"Erase and rewrite {FLASH_TEST_CHUNK // 1024} KiB of its {c.test} "
                                    "partition while you press Enter: what is there is lost"):
                return
            try:
                done = await self.flash_test(c)
            except CheckError as e:
                self.report("FAIL", "flash", c.dev, str(e))
            else:
                self.report("PASS", "flash", c.dev, done)
        finally:
            if chosen:
                await self.sh.route(c.mux, chosen)

    async def nor_id(self, dev):
        """The chip's JEDEC ID as "nor id" prints it, its size and its sector, in bytes."""
        line = await self.sh.value(f"nor id {dev}")
        m = NOR_ID.match(line)
        if m is None:
            raise CheckError(f"nor id: {line}")
        return m.group("id"), int(m.group("size")), int(m.group("sector"))

    async def fill(self, c):
        chosen = await self.behind_mux("spi", c)
        if chosen is None:
            return
        try:
            try:
                _, size, sector = await self.nor_id(c.dev)
            except CheckError as e:
                self.report("FAIL", "spi", c.dev, str(e))
                return
            if not await self.hands("spi", c.dev, f"Erase the whole {size // 1024 // 1024} MiB of {c.name}, write a "
                                    "pattern and read it back, while you press Enter: everything on it is lost"):
                return
            seed = os.urandom(4).hex()
            out = await self.sh.run(f"nor fill {c.dev} 0 {size} 0x{seed}", timeout=120 + size // 8192)
            m = next((m for m in map(NOR_FILL.match, out) if m), None)
            if m is None:
                self.report("FAIL", "spi", c.dev, f"fill: {' / '.join(line for line in out if ' of ' not in line) or 'no answer'}")
                return
            bad = {m.group(1): m.group(2) for m in map(NOR_SECTORS.match, out) if m}
            ms, erase_bad, write_bad = (int(x) for x in m.groups()[1:])
            if erase_bad or write_bad:
                self.report("FAIL", "spi", c.dev, f"erased and written in {ms / 1000:.0f} s, {erase_bad} of "
                            f"{size // sector} sectors failed to erase, {write_bad} to write"
                            + "".join(f"; {what} sectors {which}" for what, which in bad.items()))
            else:
                self.report("PASS", "spi", c.dev, f"all {size // sector} sectors of {sector // 1024} KiB erased and "
                            f"written in {ms / 1000:.0f} s")
            out = await self.sh.run(f"nor verify {c.dev} 0 {size} 0x{seed}", timeout=60 + size // 65536)
            m = next((m for m in map(NOR_VERIFY.match, out) if m), None)
            if m is None:
                self.report("FAIL", "spi", c.dev, f"verify: {' / '.join(line for line in out if ' of ' not in line) or 'no answer'}")
                return
            ms, wrong = int(m.group(2)), int(m.group(3))
            if wrong:
                which = next((m.group(2) for m in map(NOR_SECTORS.match, out) if m), "")
                first = next((line.partition(": ")[2] for line in out if NOR_FIRST.match(line)), "")
                self.report("FAIL", "spi", c.dev, f"read back in {ms / 1000:.0f} s, {wrong} of {size // sector} sectors "
                            f"wrong: {which}; {first}")
            else:
                self.report("PASS", "spi", c.dev, f"all {size // sector} sectors read back right in {ms / 1000:.0f} s")
        finally:
            if chosen:
                await self.sh.route(c.mux, chosen)

    async def partition(self, label):
        """The offset and size of the partition with the label, from the flash map."""
        rows = [FLASH_MAP_ROW.match(line) for line in await self.sh.run("flash_map list")]
        area = next((m for m in rows if m and m.group("label") == label), None)
        if area is None:
            raise CheckError(f"no {label} partition in flash_map list: not the board-test build?")
        return int(area.group("off"), 16), int(area.group("size"), 16)

    async def flash_test(self, c):
        """Erase, write and read back the first shell buffer's worth of the test partition, with
        the flash shell's own test. Returns what was done; a CheckError says what failed."""
        start, size = await self.partition(c.test)
        n = min(FLASH_TEST_CHUNK, size)
        out = await self.sh.run(f"flash test {c.dev} {start:x} {n:x} 1")
        if "Erase-Write-Verify test done." not in out:
            said = " / ".join(line for line in out if not line.endswith("OK."))
            raise CheckError(f"flash test at 0x{start:x}: {said or 'nothing'}")
        return f"{n // 1024} KiB at 0x{start:x} erased, written and read back"

    async def spi(self, c):
        """The test partition's first 4 KiB read 16 times at each rate, with "nor read", and
        its CRC-32 against the slowest rate's, which the bus holds: the rate it changes at is the
        one the bus does not. All ones or all zeros at the slowest rate is a chip erased, or not
        answering, and no sweep: the flash write or the NOR fill puts data there. At a faster rate,
        with data read below it, it is a chip not answering."""
        start, size = await self.partition(c.test)
        n = min(SPI_READ_BYTES, size)
        if not await self.hands("spi", c.dev, f"Read {n // 1024} KiB at 0x{start:x} {SPI_READ_PASSES} times at each of "
                                f"{len(c.rates)} clock rates while you press Enter"):
            return
        blank = {binascii.crc32(bytes([fill]) * n): f"all {fill:02x}" for fill in (0xff, 0x00)}
        first = None
        held = []
        for rate in c.rates:
            out = await self.sh.run(f"nor read {c.dev} {rate} 0x{start:x} {n} {SPI_READ_PASSES}", timeout=30)
            m = NOR_READ.match(out[-1]) if out else None
            ok = False
            if not m or int(m.group(1)) != n:
                self.report("FAIL", "spi", c.dev, f"at {mhz(rate)} MHz: {' / '.join(out) if out else 'no answer'}")
            else:
                crc = int(m.group(5), 16)
                if first is None and crc in blank:
                    self.report("INFO", "spi", c.dev, f"at {mhz(rate)} MHz reads {blank[crc]}: erased, or nothing "
                                "answers; the flash write or the NOR fill first puts data there to sweep")
                    return
                if crc in blank:
                    self.report("FAIL", "spi", c.dev, f"at {mhz(rate)} MHz reads {blank[crc]}: nothing answers")
                elif first is None:
                    first = crc
                    ok = True
                    self.report("PASS", "spi", c.dev, f"at {mhz(rate)} MHz reads {n // 1024} KiB at 0x{start:x} "
                                f"{SPI_READ_PASSES} times, CRC {crc:08x}")
                elif crc == first:
                    ok = True
                    self.report("PASS", "spi", c.dev, f"at {mhz(rate)} MHz reads the same {n // 1024} KiB {SPI_READ_PASSES} times")
                else:
                    self.report("FAIL", "spi", c.dev, f"at {mhz(rate)} MHz reads {n // 1024} KiB differently, CRC {crc:08x}")
            held.append((rate, ok))
        self.held("spi", c.dev, held, lambda r: f"{mhz(r)} MHz", "the fastest the STM32 drives")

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
        for line, pin, far in c.lines:
            what = f"{c.chain} {line}"
            if not await self.hands("jtag", what, f"Jumper {far} to {c.tdo} while you press Enter"):
                continue
            out = await self.sh.run(f"jtag loop {c.chain} {line} {c.bits}")
            m = next((m for m in map(JTAG_LOOP.match, out) if m), None)
            if m is None:
                self.report("FAIL", "jtag", c.chain, f"{line}: {' / '.join(out) if out else 'no answer'}")
                continue
            bits, wrong, first, us = (int(x) if x is not None else None for x in m.groups())
            rate = f" at {bits / us:.2g} Mbit/s" if us else ""
            if wrong:
                self.report("FAIL", "jtag", c.chain, f"{line}, {pin.name} to TDO: {wrong} of {bits} bits wrong, "
                            f"the first bit {first}{rate}")
            else:
                self.report("PASS", "jtag", c.chain, f"{line}, {pin.name} to TDO: {bits} bits back{rate}")

    async def jtag_path(self, c):
        what = f"{c.chain} by {c.route}"
        found = await self.sh.mux(c.mux)
        if found is None:
            self.report("SKIP", "jtag", what, f"has no {c.mux} mux on this build")
            return
        chosen, holder = found
        if holder:
            self.report("SKIP", "jtag", what, f"{c.mux} is held by {holder}")
            return
        if not await self.hands("jtag", what, f"Jumper {c.where} while you press Enter: {c.mux} goes to {c.route}"):
            return
        await self.sh.route(c.mux, c.route)
        try:
            seen = await self.seen("jtag", what, f"Drive TDI high, then low, from {c.how}: does TDO read 1, then 0?")
            if seen is None:
                return
            if seen:
                self.report("PASS", "jtag", what, f"TDO follows TDI driven from {c.how}")
            else:
                self.report("FAIL", "jtag", what, f"TDO does not follow TDI driven from {c.how}")
        finally:
            await self.sh.route(c.mux, chosen)

    async def uart(self, c):
        if not await self.hands("uart", c.console, f"Jumper {c.where} while you press Enter"):
            return
        held = []
        for baud in sorted({c.baud, *c.bauds}):
            ok = await self.uart_run(c.console, c.console, baud, "FAIL" if baud <= c.baud else "INFO")
            if not ok and baud <= c.baud:
                self.uart_failed.add(c.console)
            held.append((baud, ok))
        self.held("uart", c.console, held, lambda r: f"{r} baud", "the fastest tried")

    async def uart_cross(self, c):
        failed = [name for name in (c.a, c.b) if name in self.uart_failed]
        if failed:
            self.report("SKIP", "uart", f"{c.a} and {c.b}", f"not tried, the {' and '.join(failed)} loopback failed")
            return
        if not await self.hands("uart", f"{c.a} and {c.b}", f"Wire {c.where} while you press Enter"):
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
        if dev is None:
            self.report("SKIP", "uart", what, f"needs --far-tty {key}=DEV, {c.port}")
            return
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
        if not await self.hands("uart", what, f"Jumper {c.where}, with {dev} ({c.port}) free, while you press Enter"):
            return
        await self.sh.route(c.mux, c.route)
        try:
            held = []
            for baud in sorted({c.baud, *c.bauds}):
                held.append((baud, await self.tty_run(dev, baud, what, "FAIL" if baud <= c.baud else "INFO")))
            self.held("uart", what, held, lambda r: f"{r} baud", "the fastest tried")
        finally:
            await self.sh.route(c.mux, chosen)

    async def tty_run(self, dev, baud, what, status):
        """One loop through a tty on this PC at the rate, reported; status is what a loss is.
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

    async def uart_run(self, src, dst, baud, status):
        """One console loop at the rate, from src to dst, reported; status is what a loss is.
        Returns whether every byte came back."""
        what = src if src == dst else f"{src} to {dst}"
        wire = UART_LOOP_BYTES * UART_LOOP_PASSES * 10 / baud  # seconds on the wire, the ISR filling the FIFO
        out = await self.sh.run(f"console loop {src} {baud} {UART_LOOP_BYTES} {dst} {UART_LOOP_PASSES}",
                                timeout=CMD_TIMEOUT + 4 * wire)
        m = next((m for m in map(UART_LOOP.match, out) if m), None)
        if m is None or any("could not put" in line for line in out):
            self.report("FAIL" if m else status, "uart", what, f"at {baud} baud: {' / '.join(out) if out else 'no answer'}")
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
        state = await self.sh.value("power state")
        if not state.endswith(": off"):
            self.report("SKIP", "power", "power on", f"not tried: {state.lower()}; power the host off first")
            return
        await self.power_pins(c, "idle", reset=1, goods=0, outs=0)
        if not await self.hands("power", "power on", "Power the host rails: 12 V on, J17 at 2-5, and the socket "
                                "empty or the SoC meant to run"):
            return
        pmic = c.pmic is not None and await self.ask(f"{c.pmic.need}?", question=True) == "y"
        try:
            await self.power_stages(c, pmic)
        finally:
            # Never left on by a stage that failed
            state = await self.sh.value("power state")
            if not state.endswith(": off"):
                self.report("INFO", "power", "power off", f"after a failure: {state.lower()}, powering off")
                await self.sh.run("power off", timeout=POWER_TIMEOUT)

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
        off = await self.power_fault(c)
        if not off and await self.power_logs(c, "power off") is None:
            return
        await self.power_pins(c, "off", reset=1, goods=0, outs=0)
        if pmic:
            await self.power_pmic(c, "off", False)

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
            self.report("FAIL", "power", cmd, ": " + " / ".join(said) if said else f"did not log '{want}'")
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
        steps = [(t, m.group(1)) for t, msg in logs for m in [re.match(r"^(\S+) on$", msg)] if m]
        if not steps:
            self.report("INFO", "power", "power on", "logged no steps: the sequencer's debug log is off in this build")
            return
        names = [name for _, name in steps]
        if names != c.steps:
            self.report("FAIL", "power", "power on", f"logged the steps {', '.join(names)}; expected {', '.join(c.steps)}")
            return
        t0 = steps[0][0]
        gaps = ", ".join(f"{name} +{round((t - t0) * 1000)} ms" for t, name in steps)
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

    async def power_fault(self, c):
        """Trip the fault from its far side: grounded first, since with no SoC the shifter's
        pull-up holds it high and the sequencer acts on a rising edge alone, then driven high.
        Returns whether the host is off afterwards."""
        what = f"{c.fault.signal} trip"
        if not await self.hands("power", what, f"Ground {c.trip} while you press Enter: with no SoC the "
                                f"pull-up holds {c.fault.signal} high, and the trip is its rising edge"):
            return False
        level = await self.sh.get(c.fault)
        if level:
            self.report("FAIL", "power", what, f"{c.fault.signal} reads 1 with its far side grounded: the drive "
                        "does not reach it")
            return False
        self.report("PASS", "power", what, f"{c.fault.signal} reads 0 with its far side grounded")
        if not await self.hands("power", what, "Now drive it to 1.8 V: the rising edge must power the host off. "
                                "Press Enter once it is driven, and take it off afterwards"):
            return False
        return await self.power_trip(c)

    async def power_trip(self, c):
        """With the fault driven at its far side, see the host powered off. Returns whether the host
        is off afterwards."""
        await asyncio.sleep(1.5)  # the fault thread's power off, P5V's 100 ms, and the log's second
        state = await self.sh.value("power state")
        times = {msg: t for t, module, msg in filter(None, map(log_entry, self.sh.take_logs())) if module == c.module}
        trip = next((msg for msg in times if msg.endswith("asserted, powering off")), None)
        off = "System Power State changed to: OFF"
        if trip is None or off not in times or not state.endswith(": off"):
            self.report("FAIL", "power", f"{c.fault.signal} trip", f"{state.lower()}; logged: {' / '.join(times) or 'nothing'}")
            return state.endswith(": off")
        self.report("PASS", "power", f"{c.fault.signal} trip", f"{trip}, off {round((times[off] - times[trip]) * 1000)} ms later")
        return True

    # The MCU's reset: the shell gone and back

    async def reset(self, c):
        what = f"{c.button} ({c.signal})"
        before = await self.uptime()  # read before the prompt: the button may follow Enter at once
        if not await self.hands("reset", what, f"Press Enter, then press {c.button} within {RESET_WAIT} s: the shell "
                                "goes away and is waited for"):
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

    async def uptime(self):
        """The BMC's uptime in seconds, from the kernel shell."""
        line = await self.sh.value("kernel uptime")
        m = UPTIME.match(line)
        if m is None:
            raise CheckError(f"kernel uptime: {line}")
        return int(m.group(1)) / 1000

    async def run(self, check):
        kind = KIND_OF[type(check)]
        method = METHOD.get(type(check), kind)
        try:
            await getattr(self, method)(check)
        except LinkLost as e:  # nothing more can run
            self.report("FAIL", kind, describe(check), str(e))
            raise
        except CheckError as e:
            self.report("FAIL", kind, describe(check), str(e))
        except Exception as e:  # a fault in a check must not end the run: say so, and go on
            self.report("FAIL", kind, describe(check), f"{type(e).__name__}: {e}")


KIND_OF = {Read: "read", Sensor: "sensor", MuxLines: "mux", Switch: "switch", Drive: "drive", Watch: "drive", Loop: "loop", External: "external",
           I2cBus: "i2c", I2cAlert: "i2c", Flash: "flash", Spi: "spi", Fill: "spi", JtagLoop: "jtag", JtagPath: "jtag",
           UartLoop: "uart",
           UartCross: "uart", UartPath: "uart", Power: "power", Reset: "reset"}
# The Tester method that runs a check, where it is not the group's name
METHOD = {MuxLines: "mux_lines", Watch: "watch", I2cAlert: "i2c_alert", Fill: "fill", JtagPath: "jtag_path",
          UartCross: "uart_cross", UartPath: "uart_path"}


def intro(check):
    """What a check tests and what the operator does, said before it runs."""
    if isinstance(check, Read):
        return f"input {check.pin.name}: {signal(check.pin)}{check.why}."
    if isinstance(check, Sensor):
        return f"sensor {check.name}: {check.what}, read and expected between {check.low:g} and {check.high:g} C."
    if isinstance(check, MuxLines):
        return f"mux {check.mux}: its select lines {' '.join(p.name for p in check.lines)} read back on each route."
    if isinstance(check, Switch):
        return (f"switch {check.name}: on the {check.mux} mux lines {', '.join(p.name for _, p, _ in check.sections)}."
                f" Set its sections as asked, and leave it at {check.restore}.")
    if isinstance(check, Drive):
        return f"GPIO {check.pin.name}: {signal(check.pin)}driven high and low. {check.do or 'Probe ' + check.where}."
    if isinstance(check, Watch):
        return f"GPIO {check.pin.name}: {signal(check.pin)}driven by the firmware. Watch {check.where}."
    if isinstance(check, Loop):
        return (f"GPIO {check.a.name} and {check.b.name}: {signal(check.a)}{signal(check.b)}each driven while the"
                f" other reads. Jumper {check.how}.")
    if isinstance(check, External):
        return f"input {check.pin.name}: {signal(check.pin)}driven from {check.how}."
    if isinstance(check, I2cBus):
        return f"I2C bus {check.bus}: {check.name}, scanned and read.{' Asks whether ' + check.need + '.' if check.need else ''}"
    if isinstance(check, I2cAlert):
        return (f"I2C bus {check.bus}: {check.name}'s alert on {check.pin.name}, its limit written so that it must "
                "assert, then put back.")
    if isinstance(check, Flash):
        via = f" with {check.mux} on {check.route}" if check.mux else ""
        then = f", then, if told to, {FLASH_TEST_CHUNK // 1024} KiB of its {check.test} partition erased, written and read back" if check.test else ""
        return f"flash {check.dev}: {check.name}, its JEDEC ID read{via}{then}."
    if isinstance(check, Fill):
        via = f" with {check.mux} on {check.route}" if check.mux else ""
        return (f"SPI device {check.dev}: {check.name}, the whole chip erased, written with a pattern and read back{via}, "
                "if told to: everything on it is lost.")
    if isinstance(check, Spi):
        return (f"SPI device {check.dev}: {check.name}, {SPI_READ_BYTES // 1024} KiB of its {check.test} partition read"
                f" {SPI_READ_PASSES} times at {', '.join(mhz(r) for r in check.rates)} MHz.")
    if isinstance(check, JtagLoop):
        return (f"JTAG chain {check.chain}: each of its lines jumpered to TDO at the far end in turn, {check.bits} bits "
                "driven out and read back. Jumper as asked.")
    if isinstance(check, JtagPath):
        return (f"JTAG chain {check.chain} by {check.route}: TDI jumpered to TDO at the far end with {check.mux} on "
                f"{check.route}, and driven from {check.how} on this PC. Jumper, and drive, as asked.")
    if isinstance(check, UartLoop):
        rates = ", ".join(str(b) for b in sorted({check.baud, *check.bauds}))
        return (f"console {check.console}: its UART looped at the far end, {UART_LOOP_BYTES * UART_LOOP_PASSES // 1024} KiB"
                f" sent and read back at {rates} baud. Jumper {check.where}.")
    if isinstance(check, UartCross):
        rates = ", ".join(str(b) for b in sorted({check.baud, *check.bauds}))
        return (f"consoles {check.a} and {check.b}: wired to each other at the far end, "
                f"{UART_LOOP_BYTES * UART_LOOP_PASSES // 1024} KiB sent from each and read back on the other at {rates} baud."
                f" Wire {check.where}.")
    if isinstance(check, Reset):
        return (f"reset {check.button}: {check.signal}, pressed when asked; the shell must go away and come back with "
                "a fresh uptime.")
    if isinstance(check, UartPath):
        rates = ", ".join(str(b) for b in sorted({check.baud, *check.bauds}))
        return (f"console {check.console} by {check.route}: its UART looped at the far end with {check.mux} on {check.route}, "
                f"{UART_LOOP_BYTES * UART_LOOP_PASSES // 1024} KiB sent from {check.port} on this PC and read back there "
                f"at {rates} baud. Jumper {check.where}.")
    if isinstance(check, Power):
        return (f"{check.name}: {check.reset}, {len(check.goods)} power goods and the handshakes read with the host off, then "
                f"power on, its {len(check.steps)} steps, the pins{' and the PMICs' if check.pmic else ''}, a {check.fault.signal} "
                f"trip from its far side, grounded and then driven high, and off. 12 V on and the socket empty or the SoC "
                "meant to run; the rest is asked.")
    raise TypeError(check)


def signal(pin):
    """The pin's signal name for an intro, with its comma, or nothing."""
    return f"{pin.signal}, " if pin.signal else ""


def describe(check):
    """A check's name, as its result lines say it."""
    if isinstance(check, Loop):
        return f"{check.a.name} and {check.b.name}"
    if isinstance(check, UartCross):
        return f"{check.a} and {check.b}"
    if isinstance(check, UartPath):
        return f"{check.console} by {check.route}"
    if isinstance(check, JtagPath):
        return f"{check.chain} by {check.route}"
    if isinstance(check, Switch):
        return f"{check.name} ({check.mux} mux)"
    if isinstance(check, (I2cBus, I2cAlert)):
        return check.bus
    if isinstance(check, (Flash, Spi, Fill)):
        return check.dev
    if isinstance(check, Power):
        return "power"
    if isinstance(check, Reset):
        return f"{check.button} ({check.signal})"
    if hasattr(check, "pin"):
        return check.pin.name
    for attr in ("name", "mux", "bus", "chain", "console"):
        if hasattr(check, attr):
            return str(getattr(check, attr))
    raise TypeError(check)


# ---------------------------------------------------------------------------
# The boards. Pins are the MCU's; the signal names are the schematics'.

# The SLT's console UARTs at the socket pads, where they are looped
HOST_PADS = "UART1_TXD_1V8, ball AT40, to UART1_RXD_1V8, ball AR39 (needs DVDD_1V8: host on to step 3)"
RCPU_PADS = "UART0_TXD_1V8, ball AT39, to UART0_RXD_1V8, ball AU39 (needs DVDD_1V8: host on to step 3)"

# Atlantis SLT: boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst has the pin map. The expectations
# are for the host off, slot S2 empty and nothing on the headers: the SoC-side shifters are unpowered
# then, so the lines through them say nothing until the host rails are up.
ATLANTIS_SLT = [
    Read(Pin("PD10", "STM32_ID0"), 0, "board ID strap, low on the SLT"),
    Read(Pin("PD11", "STM32_ID1"), 0, "board ID strap, low on the SLT"),
    Read(Pin("PD3", "Sensor_ALERT"), 0, "TMP117 alert, active low, 4.7K pull-up: 0 is no alert", flags="l"),
    Read(Pin("PG8", "button B2"), 0, "active low, MCU pull-up: 0 is released", flags="ul", hold="B2", held=1),
    Read(Pin("PF10", "MPM54304_GPIO"), 0, "power good, low while MPM54304_EN is low", flags="u"),
    Read(Pin("PG6", "PWR_GOOD_5V"), 0, "low with the host off"),
    Read(Pin("PC7", "PG_PH1"), 0, "low with VCORE off"),
    Read(Pin("PC6", "PG_PH2"), 0, "low with VCORE off"),
    Read(Pin("PG7", "PWR_GOOD_LPDDR5"), 0, "low with the host off"),
    Read(Pin("PA10", "PWR_GOOD_0V9"), 0, "low with the host off"),
    Read(Pin("PG0", "TJ_MAX_3V3"), None, "through U61, undriven until DVDD_1V8 is up"),
    Read(Pin("PA8", "SDIO0_DET"), None, "S1 card detect, 1 is a card; its pull-up is on DVDD_3V3", flags="l"),
    Read(Pin("PA9", "SDIO1_DET"), None, "S2 card detect, 1 is a card; its pull-up is on DVDD_3V3", flags="l"),
    Read(Pin("PC0", "FT232_GPIO"), None, "U42 ADBUS5 through R815; never driven"),
    Sensor("die temperature", "the STM32's own sensor", 0, 80),
    # The select lines, as the gpio-mux controllers and wallabmc,mux nodes in atlantis_wallabmc.dtsi
    MuxLines("Uart", [Pin("PD15", "SYS_UART_SEL0"), Pin("PD14", "SYS_UART_SEL1")], {"bmc": 0, "usb": 1, "header": 3}),
    MuxLines("JtagRcpu", [Pin("PA5", "SYS_JTAG0_SEL0"), Pin("PA6", "SYS_JTAG0_SEL1")], {"usb": 0, "bmc": 1, "header": 2}),
    MuxLines("JtagAscalon", [Pin("PA11", "SYS_JTAG1_SEL0"), Pin("PA12", "SYS_JTAG1_SEL1")],
             {"usb": 0, "bmc": 1, "header": 2}),
    # EN is the enable, active low, so it reads 1 connected and 0 for off, which leaves the selects
    # where they were: bmc's, read after it
    MuxLines("BootFlash", [Pin("PE6", "QSPI_MUX_IN1"), Pin("PE7", "QSPI_MUX_IN2"), Pin("PE5", "QSPI_MUX_EN")],
             {"soc": 4, "bmc": 7, "off": 3}),
    # One section a select line, ON grounds it through 499R, OFF leaves the 4.7K pull-up. SYS_UART_SEL0
    # is the active-low line of its mux.
    Switch("SW2", "JtagRcpu", [(1, Pin("PA5", "SYS_JTAG0_SEL0"), False), (2, Pin("PA6", "SYS_JTAG0_SEL1"), False)],
           "1 OFF, 2 ON (the MCU)"),
    Switch("SW3", "JtagAscalon", [(1, Pin("PA11", "SYS_JTAG1_SEL0"), False), (2, Pin("PA12", "SYS_JTAG1_SEL1"), False)],
           "1 OFF, 2 ON (the MCU)"),
    Switch("SW4", "Uart", [(1, Pin("PD15", "SYS_UART_SEL0"), True), (2, Pin("PD14", "SYS_UART_SEL1"), False)],
           "1 OFF, 2 ON (the MCU)"),
    # Outputs to measure: the spare pins reach test points M24-M32 (schematic sheet 53), SYS_RSTN the
    # x16 slot's PERST# with J81 fitted and J51 open, the other way up: high asserts the reset through Q1
    Drive(Pin("PG5", "SYS_RSTN_3V3"), "the x16 slot PERST# or U100's input", owned=True, high="low", low="high"),
    *(Drive(Pin(p), f"test point {tp}") for p, tp in (("PA0", "M24"), ("PB15", "M25"), ("PB10", "M26"),
                                                       ("PB9", "M27"), ("PB5", "M28"), ("PD4", "M29"),
                                                       ("PD7", "M30"), ("PF5", "M31"), ("PG14", "M32"))),
    # The firmware's status LED, which its boot thread blinks for as long as it runs
    Watch(Pin("PG15", "DS4"), "blink O K in Morse, three dashes, then dash dot dash", "the green LED DS4"),
    Drive(Pin("PA3", "GPIO2_3V3"), "the SoC side of its shifter (needs DVDD_1V8: host on to step 3)"),
    Drive(Pin("PA4", "GPIO8_3V3"), "the SoC side of its shifter (needs DVDD_1V8: host on to step 3)"),
    # GPIO11 and GPIO12 are on J53 pins 3 and 1, through the shifters, so they need DVDD_1V8 too
    Loop(Pin("PD1", "GPIO11_3V3"), Pin("PD0", "GPIO12_3V3"), "J53 pins 3 and 1 (needs DVDD_1V8: host on to step 3)"),
    # The USB bridges' spare lines, from a host PC. Both bridges are FT4232Hs and the lines are on
    # channel A of each, beside the SoC JTAG0 lines and SYS_RSTN (U73) or the MCU's SWD lines (U42),
    # so drive them in pyftdi's bitbang mode, which makes outputs of the chosen bits alone, never in
    # MPSSE mode, which takes ADBUS0-3 as well. With the bridge's serial number in the URL, or one
    # bridge plugged in:
    #   python3 -c "from pyftdi.gpio import GpioAsyncController as G; g = G();
    #               g.configure('ftdi://ftdi:4232h/1', direction=0xc0); g.write(0x40)"
    External(Pin("PF3", "FT4232_GPIO2"), "U73 channel A ADBUS6 (J71), bit 6 in pyftdi"),
    External(Pin("PF4", "FT4232_GPIO3"), "U73 channel A ADBUS7 (J71), bit 7 in pyftdi"),
    External(Pin("PC0", "FT232_GPIO"), "U42 channel A ADBUS5 (J39), bit 5 in pyftdi, direction 0x20"),
    # The buses, by the MCU's peripheral: I2C6 is i2c2, the SoC link I2C2 is i2c1, the PMIC bus I2C5 is i2c4
    I2cBus("i2c2", "I2C6", {0x49: "TMP117 U41", 0x56: "M24M01 U24", 0x57: "M24M01 upper half"}, [
        ("TMP117 device ID", 0x49, "0f", 2, tmp117_id),
        ("TMP117 temperature", 0x49, "00", 2, tmp117_temp),
        ("M24M01 first bytes", 0x56, "0000", 16, readable),
    ], speeds=I2C_SPEEDS, speed=2),  # the TMP117 and the M24M01-R are rated to 400 kHz, the bus runs at it
    # The TMP117's T_HIGH limit (0x02) taken to 0 C, which the next conversion, within its second,
    # must raise the alert at; put back to its 192 C default, and the flags cleared by a read of the
    # configuration register (0x01). The limit registers are EEPROM-backed, but the EEPROM is locked
    # unless unlocked first, so the writes change the running values alone.
    I2cAlert("i2c2", 0x49, "TMP117 U41", Pin("PD3", "Sensor_ALERT"), "l", arm="02 00 00", disarm="02 60 00", clear="01 2"),
    I2cBus("i2c1", "I2C2 to the SoC through U67", {}),
    # The PMICs run from 12 V and P3V3, so they answer with the host off. The MPM54304's registers
    # reset only on its input UVLO; whether the TPS62868s answer with their enables low is not known.
    I2cBus("i2c4", "I2C5, the PMIC bus", {0x68: "MPM54304 U53"}, [
        ("MPM54304 vendor ID", 0x68, "13", 1, mpm54304_vendor),
        ("MPM54304 MTP code", 0x68, "0f", 1, mpm54304_mtp),
        ("MPM54304 status", 0x68, "12", 1, judged(mpm54304_status)),
        ("TPS628681 status", 0x49, "05", 1, judged(tps62868_status)),
        ("TPS628682 status", 0x41, "05", 1, judged(tps62868_status)),
    ], need="J67 and J68 are jumpered 1-2, the MCU on the PMIC bus", maybe={0x49: "TPS628681 U51", 0x41: "TPS628682 U52"},
        speeds=I2C_SPEEDS, speed=1),  # the PMICs take 3.4 MHz, the bus runs at 100 kHz
    # The boot flash, on the MCU's QUADSPI with BootFlash on bmc; the node is in the board-test snippet
    Flash("mx25l12833f", "MX25L12833F U19 over QUADSPI", "BootFlash", "bmc", jedec="c2 20 18"),
    Fill("mx25l12833f", "MX25L12833F U19, the SoC's boot flash", "BootFlash", "bmc"),
    # The links to the host, looped at the socket pads: the JTAG chains through their muxes and the
    # shifters U77 and U64, TDO back through U88; the console UARTs through the Uart mux and U89. The
    # STM32's USART3 is the SoC's UART1, the Host console, and USART2 is UART0, the RCPU console.
    JtagLoop("Ascalon", [("tck", Pin("PG10", "STM32_JTAG1_TCK"), "ASC_JTGTCK, ball AU3"),
                         ("tms", Pin("PG9", "STM32_JTAG1_TMS"), "ASC_JTGTMS, ball AV3"),
                         ("tdi", Pin("PG11", "STM32_JTAG1_TDI"), "ASC_JTGTDI, ball AU2"),
                         ("trst", Pin("PG13", "STM32_JTAG1_TRST"), "ASC_JTGTRSTN, ball AU5")],
             tdo="ASC_JTGTDO, ball AU1 (needs DVDD_1V8: host on to step 3)"),
    JtagLoop("RCPU", [("tck", Pin("PF12", "STM32_JTAG0_TCK"), "JTAG_TCK_SOC_1V8, ball AV1"),
                      ("tms", Pin("PF11", "STM32_JTAG0_TMS"), "JTAG_TMS_SOC_1V8, ball AW2"),
                      ("tdi", Pin("PF13", "STM32_JTAG0_TDI"), "JTAG_TDI_SOC_1V8, ball AY2"),
                      ("trst", Pin("PF15", "STM32_JTAG0_TRST"), "JTAG_TRSTN_SOC_1V8, ball AW1")],
             tdo="JTAG_TDO_SOC_1V8, ball AW3 (needs DVDD_1V8: host on to step 3)"),
    # The chains' usb routes, the bridge U73 driving TDI and reading TDO at the same pads, in
    # pyftdi's bitbang mode as the external checks are, which drives the chosen bits alone; its
    # channel A is JTAG0 with SYS_RSTN on ADBUS4, channel B JTAG1 with the 12 V eFuse's disable
    # on BDBUS7, both to be left inputs, so the direction is 0x02, TDI, and no more:
    #   python3 -c "from pyftdi.gpio import GpioAsyncController as G; g = G();
    #               g.configure('ftdi://ftdi:4232h/1', direction=0x02); g.write(2);
    #               print(g.read() >> 2 & 1); g.write(0); print(g.read() >> 2 & 1)"
    JtagPath("RCPU", "JtagRcpu", "JTAG_TDI_SOC_1V8, ball AY2, to JTAG_TDO_SOC_1V8, ball AW3 (needs DVDD_1V8: host on to "
             "step 3)", "U73 channel A, ftdi://ftdi:4232h/1, TDI ADBUS1 as direction 0x02 and TDO bit 2"),
    JtagPath("Ascalon", "JtagAscalon", "ASC_JTGTDI, ball AU2, to ASC_JTGTDO, ball AU1 (needs DVDD_1V8: host on to step 3)",
             "U73 channel B, ftdi://ftdi:4232h/2, TDI BDBUS1 as direction 0x02 and TDO bit 2, BDBUS7 left an input"),
    UartLoop("Host", HOST_PADS, 115200),
    UartLoop("RCPU", RCPU_PADS, 9600),
    UartCross("Host", "RCPU", "UART1_TXD_1V8, ball AT40, to UART0_RXD_1V8, ball AU39, and UART0_TXD_1V8, ball AT39, "
              "to UART1_RXD_1V8, ball AR39 (needs DVDD_1V8: host on to step 3)", 115200),
    # The same loops with the Uart mux on its other routes, the near end then a tty on this PC: the
    # SoC-side bridge U73's channels C and D, the third and fourth ttyUSB the J71 cable makes, carry
    # UART0 and UART1; headers J77 and J78 take a 3.3 V USB serial cable, its TX to pin 1, RX to
    # pin 2, GND to pin 4. Each is given with --far-tty route/console=DEV.
    UartPath("Host", "Uart", "usb", "U73 channel D, the fourth tty J71 makes", HOST_PADS, 115200),
    UartPath("RCPU", "Uart", "usb", "U73 channel C, the third tty J71 makes", RCPU_PADS, 9600),
    UartPath("Host", "Uart", "header", "a 3.3 V USB serial cable on J78, TX to pin 1, RX to pin 2, GND to pin 4",
             HOST_PADS, 115200),
    UartPath("RCPU", "Uart", "header", "a 3.3 V USB serial cable on J77, TX to pin 1, RX to pin 2, GND to pin 4",
             RCPU_PADS, 9600),
    # The sequence of boards/atlantis_slt_mcu.overlay, its steps named by the enables' labels; PG_PH2
    # is not used by the sequencer and TJ_MAX reads the shifter's pull-up with no SoC
    Power("host rails", Pin("PG5", "SYS_RSTN_3V3"),
          goods=[Pin("PG6", "PWR_GOOD_5V"), Pin("PC7", "PG_PH1"), Pin("PF10", "MPM54304_GPIO"), Pin("PG7", "PWR_GOOD_LPDDR5"),
                 Pin("PA10", "PWR_GOOD_0V9")],
          outs=[Pin("PG1", "PWR1_GD_3V3"), Pin("PG2", "PWR2_GD_3V3"), Pin("PF2", "OTP_PWRRDY_3V3")],
          steps=["POWER_5V_EN", "VCORE_0V8_EN", "MPM54304_EN", "DDR_VDD_EN", "DDR_VDD2L_EN", "DDR_VDDQ_EN", "PCIE_VP_EN",
                 "PCIE_VPH_EN", "PWR1_GD_3V3", "PWR2_GD_3V3", "OTP_PWRRDY_3V3"],
          fault=Pin("PG0", "TJ_MAX_3V3"), also=[Pin("PC6", "PG_PH2")],
          trip="TJ_MAX_1V8 at the socket's BC7 or at R868 on sheet 46, the input of U61",
          pmic=Pmic("i2c4", "J67 and J68 are jumpered 1-2, the MCU on the PMIC bus", [
              ("MPM54304", 0x68, "12", mpm54304_status, True),
              ("TPS628681", 0x49, "05", tps62868_status, False),
              ("TPS628682", 0x41, "05", tps62868_status, False)])),
    Reset("B3"),
]

# The Nucleo F767ZI: Arduino header pins that WallaBMC leaves alone. D7 and D8 are the Atlantis
# variant's Uart mux, so they are left out of the loop.
NUCLEO = [
    Read(Pin("PC13", "user button B1"), 0, "high while pressed, pull-down on the board", hold="B1", held=1),
    Sensor("die temperature", "the STM32's own sensor", 0, 80),
    Drive(Pin("PB14", "LD3"), "the red LED", high="on", low="off", do="Watch the red LED"),
    Drive(Pin("PE11", "D5"), "CN10 D5"),
    Drive(Pin("PE9", "D6"), "CN10 D6"),
    Loop(Pin("PF15", "D2"), Pin("PF14", "D4"), "D2 to D4 on CN10"),
    I2cBus("i2c1", "Arduino D14 SDA, D15 SCL", {}),
    UartLoop("Host", "CN10 D1, USART6 TX, to D0, its RX", 115200),
    Reset("B2, the black button"),
]

# The Nucleo F767ZI as Atlantis: the Nucleo's checks with the variant's Uart mux and its SPI NOR on spi1,
# read through the flash driver and then at rising clocks (a Nucleo without the chip has no nor_flash
# device, and both checks say so)
NUCLEO_ATLANTIS = NUCLEO[:2] + [MuxLines("Uart", [Pin("PF12", "D8"), Pin("PF13", "D7")], {"bmc": 0, "usb": 1, "header": 2})] + NUCLEO[2:-1] + [
    Flash("nor_flash", "SPI NOR on spi1, selected by PD14 (D10)"),
    Spi("nor_flash", "the SPI NOR's clock"),
    Fill("nor_flash", "the SPI NOR"),
    UartLoop("RCPU", "PD5, USART2 TX, to PD6, its RX, on CN9", 115200),
    UartCross("Host", "RCPU", "CN10 D1, USART6 TX, to PD6, USART2 RX, on CN9, and PD5, USART2 TX, on CN9, to D0, USART6 RX, "
              "on CN10", 115200),
    NUCLEO[-1],
]

BOARDS = {"atlantis_slt": ATLANTIS_SLT, "nucleo": NUCLEO, "nucleo_atlantis": NUCLEO_ATLANTIS}
# The board, from the start of what "vpd show" gives as the BMC board target (CONFIG_BOARD_TARGET);
# the first match wins, so the variant comes before the plain Nucleos
TARGETS = {"atlantis_slt_mcu": "atlantis_slt", "nucleo_f767zi/stm32f767xx/atlantis": "nucleo_atlantis", "nucleo_f7": "nucleo"}


# ---------------------------------------------------------------------------


# What a check group's result lines call the thing checked
NOUN = {"read": "input", "sensor": "sensor", "mux": "mux", "switch": "switch", "drive": "GPIO", "loop": "GPIO", "external": "input",
        "i2c": "I2C bus", "flash": "flash", "spi": "SPI device", "jtag": "JTAG chain", "uart": "console",
        "power": "host", "reset": "reset"}
# The power group's stages, as its lines say them
STAGE = {"idle": "before power on", "on": "with power on", "off": "after power off"}


def report_line(status, kind, what, detail):
    stop = "" if detail.endswith((".", "?")) else "."
    print(f"{status}: {NOUN[kind]} {what} {detail}{stop}", flush=True)


async def read_key(prompt):
    """A key pressed at the prompt, echoed: "" for Enter, else the character. A line, as input()
    gives it, when stdin is not a terminal. Ctrl-C and Ctrl-D raise as input() would. The key
    is read on the event loop, not a thread, so nothing is left to wait for at exit."""
    if not sys.stdin.isatty():
        return await asyncio.to_thread(input, prompt)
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
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
    if key == "\x03":
        raise KeyboardInterrupt
    if key == "\x04":
        raise EOFError
    if key in ("\r", "\n"):
        key = ""
    print(key if key.isprintable() else "", flush=True)
    return key


async def ask_operator(text, question=False):
    """Say what to do and wait for Enter, or ask what is seen and wait for y or n; s skips either,
    and a key acts as pressed. Returns "y", "n" or "s"."""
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
                        help="BMC address, https://address or http://address; or give its console with --tty")
    parser.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                        help="BMC admin password over the network (default $WALLABMC_PASSWORD, else prompted for)")
    parser.add_argument("-k", "--insecure", action="store_true", help="don't verify the BMC's certificate")
    parser.add_argument("--tty", metavar="DEV",
                        help="the BMC's serial console, /dev/ttyUSB2: the shell is driven there, with no network")
    parser.add_argument("--baud", type=int, default=115200, help="the console tty's rate (default 115200)")
    parser.add_argument("--far-tty", metavar="ROUTE/CONSOLE=DEV", action="append", default=[],
                        help="a tty on this PC at the far end of a console's mux route, for the uart group's loops "
                        "through it: usb/Host=/dev/ttyUSB7 is the USB bridge's channel for the Host console, "
                        "header/RCPU=/dev/ttyUSB8 a serial cable on the RCPU console's header")
    parser.add_argument("--board", choices=sorted(BOARDS), help="the board, when the BMC's board target does not say")
    parser.add_argument("--only", metavar="GROUPS", help="run these check groups alone, comma separated")
    parser.add_argument("--skip", metavar="GROUPS", help="leave these check groups out, comma separated")
    parser.add_argument("--batch", action="store_true", help="no operator: skip the checks that need hands")
    parser.add_argument("--list", action="store_true", help="list the checks and exit")
    args = parser.parse_args()

    def groups(arg):
        kinds = set(filter(None, (arg or "").split(",")))
        if kinds - set(KINDS):
            parser.error(f"no such check group: {', '.join(sorted(kinds - set(KINDS)))}")
        return kinds

    only, skip = groups(args.only), groups(args.skip)
    far_ttys = {}
    for arg in args.far_tty:
        key, _, dev = arg.partition("=")
        if not dev or key.count("/") != 1:
            parser.error(f"--far-tty takes route/console=DEV, not {arg!r}")
        far_ttys[key] = dev
    selected = lambda check: (not only or KIND_OF[type(check)] in only) and KIND_OF[type(check)] not in skip

    if args.list:
        if not args.board:
            parser.error("--list needs --board")
        for check in filter(selected, BOARDS[args.board]):
            print(intro(check))
        return 0
    if args.tty and args.bmc:
        parser.error("the BMC is reached over the network or its console, not both")
    if not args.tty and not args.bmc:
        parser.error("the BMC's address, or its console with --tty, is needed")
    if args.tty:
        link = TtyLink(args.tty, args.baud)
    else:
        try:
            url = bmc_url(args.bmc)
        except ValueError as e:
            parser.error(str(e))
        if args.password is None:
            args.password = getpass.getpass("BMC password: ")
        link = WsLink(url, args.password, args.insecure)

    counts = {}

    def report(status, kind, what, detail):
        counts[status] = counts.get(status, 0) + 1
        report_line(status, kind, what, detail)

    try:
        rc = await run_checks(link, args, selected, report, counts, far_ttys)
    except CheckError as e:
        print(f"{link.name}: {e}", file=sys.stderr)
        rc = 2
    return 1 if counts.get("FAIL") else rc


async def run_checks(link, args, selected, report, counts, far_ttys):
    """Open the shell, name the board, run its checks; 0, or 2 when the board or the build is not
    one to test."""
    async with Shell(link) as sh:
        target = next((line.partition(": ")[2] for line in await sh.run("vpd show")
                       if line.startswith("BMC board target: ")), "")
        board = args.board or next((b for t, b in TARGETS.items() if target.startswith(t)), None)
        if board is None:
            print(f"{link.name}: {'its BMC board target is ' + repr(target) if target else 'no board target from vpd show'}:"
                  f" say which board it is with --board ({', '.join(sorted(BOARDS))})", file=sys.stderr)
            return 2
        checks = list(filter(selected, BOARDS[board]))
        print(f"{link.name}: {target or 'unknown target'} ({board}), {len(checks)} checks")
        out = await sh.run("gpio devices")
        if not any(line.startswith("Device") for line in out):
            print(f"{link.name}: its shell has no gpio command: build the BMC with the board-test snippet"
                  f" (docs/board-test.md)", file=sys.stderr)
            return 2
        tester = Tester(sh, report, None if args.batch else ask_operator, far_ttys)
        for check in checks:
            print(f"Testing {intro(check)}", flush=True)
            await tester.run(check)
            print(flush=True)
    summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
    print(f"{len(checks)} checks: {summary or 'none run'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
