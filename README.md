![WallaBMC logo](img/logo.png)

# WallaBMC

## Overview

WallaBMC is a simple, lightweight Baseboard Management Controller (BMC) firmware suitable for STM32 and similar class microcontrollers. Built on the Zephyr RTOS, WallaBMC provides essential BMC functionality including network management, host power control, and web-based administration through a Redfish-compliant interface.

WallaBMC is designed for embedded systems requiring BMC capabilities without the complexity of full-featured BMC solutions. It provides core functionality for monitoring and managing host systems through industry-standard interfaces.

### Features

* **LED Status Indicators**: Visual feedback for system status
* **IPv4 Networking**: Static IP or DHCP with mDNS hostname resolution
* **Redfish Interface**: Industry-standard RESTful API for management
* **Web Interface**: HTTP/HTTPS web UI for administration
* **BMC Console**: Management console accessible via serial or web interface
* **Persistent Configuration**: Settings stored across reboots
* **Host Power Control**: Power on/off management for host systems
* **Host Consoles**: Serial console access
* **SD Card Imaging**: Write a raw image to a host SD card over the network ([Writing an SD card](#writing-an-sd-card))
* **Boot Flash Writing**: Write an image to the host's boot flash over the network ([Writing the boot flash](#writing-the-boot-flash))

### Hardware Support

WallaBMC currently supports the following hardware platforms:

| Hardware | Zephyr board name | Description |
| --- | --- | --- |
| **Tenstorrent Atlantis SLT MCU** | atlantis_slt_mcu | STM32F746 BMC on the Atlantis SLT board (not yet run on hardware) |
| **Tenstorrent Atlantis EVB MCU** | atlantis_evb_mcu | STM32F746 BMC on the Atlantis EVB board (not yet run on hardware) |
| **SiFive HiFive Premier P550 MCU** | hifive_premier_p550_mcu | RISC-V based platform |
| **STM32 Nucleo F767ZI** | nucleo_f767zi | ARM Cortex-M7 development board (standalone, no host CPU) |
| **STM32 Nucleo F767ZI as Atlantis** | nucleo_f767zi/stm32f767xx/atlantis | Nucleo F767ZI limited to the flash, RAM and flash layout of the Atlantis STM32F746 |
| **STM32 Nucleo F756ZG** | nucleo_f756zg | ARM Cortex-M7 development board (standalone, no host CPU) |
| **Seeed Studio XIAO ESP32-C6** | xiao_esp32c6/esp32c6/hpcore | RISC-V, Wi-Fi 6, on a 21×17.5 mm board with USB-C; BMC console over USB Serial/JTAG (see [below](#seeed-xiao-esp32-c6)) |
| **qemu** | qemu_cortex_m3 | see [run_qemu_ci.py](scripts/run_qemu_ci.py) |

### Screenshot

The main page of the web interface is shown below, click to enlarge.

[![Web UI screenshot](img/web-ui-thumbnail.png)](img/web-ui.png)

## Using

### Prerequisites

Before getting started, ensure you have a proper Zephyr development environment. Follow the official [Zephyr Getting Started Guide](https://docs.zephyrproject.org/latest/develop/getting_started/index.html).

Required tools:

* West (Zephyr's meta-tool)
* CMake (version 3.20.0 or later)
* Python 3
* A toolchain for your target platform (ARM or RISC-V)
* OpenOCD or appropriate flashing tool for your hardware

### Installation

#### Initialize Workspace

The first step is to initialize the workspace folder where WallaBMC and all Zephyr modules will be cloned:

```
# Initialize workspace for WallaBMC (main branch)
west init -m https://github.com/tenstorrent/wallabmc.git --mr main workspace
# update Zephyr modules
cd workspace
west update
```

### Configuring

WallaBMC and Zephyr have some configuration options. Defaults generally should be used,
though there are some particular options for interest.

`CONFIG_DEFAULT_ADMIN_PASSWORD` - By default a random default admin password is generated
by the build. This can be overidden.

`CONFIG_DEFAULT_WIFI_SSID` - If the board supports WIFI, provide a default SSID. This can
be overidden by runtime configuration.

`CONFIG_DEFAULT_WIFI_PASSWORD` - If the board supports WIFI, provide a default passowrd.
This can be overidden by runtime configuration.

`CONFIG_APP_HTTP` - Serve the web UI, Redfish and websocket consoles over plain HTTP on
port 80. Credentials are sent unencrypted over HTTP. Disabled by default when
`CONFIG_APP_HTTPS` is enabled, in which case port 80 redirects to HTTPS instead.

### Building

Append config options to the end of the build string
as such:

    `-- -DCONFIG_DEFAULT_ADMIN_PASSWORD='"admin"'`

Or run west `build -b <board> -t menuconfig` to change
these options.

### Building

Different boards have different build steps. Refer to the
board specific documentation for details.

[Atlantis SLT MCU](boards/atlantis_slt_mcu.md)
[Atlantis EVB MCU](boards/atlantis_evb_mcu.md)
[Nucleo F767ZI](boards/nucleo_f7.md)
[Nucleo F767ZI Atlantis variant](boards/nucleo_f767zi_atlantis.md)
[Nucleo F756ZG](boards/nucleo_f7.md)
[P550 MCU](boards/hifive_premier_p550_mcu.md)
[XIAO ESP32-C6](boards/xiao_esp32c6_hpcore.md)
[QEMU](boards/qemu_cortex_m3.md)

### Firmware image signing

On boards that use MCUboot, the bootloader checks a signature on the
application before starting it. The default scheme is ECDSA P-256.

With no key given, the build generates one in the build directory and signs
the application with it. A clean build generates a new key, so the bootloader
and the application must come from the same build and be flashed together.

To sign with your own key, generate it once and keep it somewhere safe:

    python3 ../bootloader/mcuboot/scripts/imgtool.py keygen -t ecdsa-p256 -k /path/to/key.pem

Then pass it to each build:

    `-- -DSB_CONFIG_BOOT_SIGNATURE_KEY_FILE='"/path/to/key.pem"'`

Ed25519 signatures are also supported, with
`-DSB_CONFIG_BOOT_SIGNATURE_TYPE_ED25519=y` and a key generated with
`-t ed25519`. They are quicker to check at boot, but MCUboot grows from about
24 KiB to 35 KiB, which doesn't fit the 32 KiB bootloader partition of the
Nucleo F767ZI and P550 MCU builds.

## Running

Each board has different features and capabilities, full details in
the board specific documentation. In general though, boards tend to:

* Be either standalone, that must have pins connected to a target to monitor
  and interact with it as a BMC. Or they are integrated MCU controllers on a
  system board that includes main CPUs, in the case of the P550 MCU.

* Have a status LED, which blinks slowly to indicate WallaBMC is running.

* Have a UART and power/reset control GPIOs.

* Have some networking link, either ethernet or Wi-Fi. WallaBMC by default uses
  DHCP with the hostname ``wallabmc`` to get an IP address lease.

* Support HTTP (and some HTTPS), and provide Redfish and a Web UI which can
  control the BMC and host system.

* Support an MCU serial console, JTAG, and flashing interface over a USB
  connection.  See board specific documentation for details about how to use
  JTAG, console, flash, etc.

### Online firmware updates

WallaBMC supports online firmware updates (via the application rather than
openocd/jtag) by uploading new firmware to flash slot1 partition and using
mcuboot to switch to it on the next reboot.

This requires supported board and a sysbuild build with mcuboot firmware
and the first wallabmc flashed using ``west flash`` or similar. Then
``build/wallabmc/zephyr/zephyr.signed.bin`` images can be uploaded via the
webui or redfish.

If the flash partition scheme or mcuboot options change, a full ``west flash``
must be used.

Firmware updates can be initiated via the Web UI, or with a Redfish HTTP push
update: a ``POST`` of the image to the URI given by the ``HttpPushUri``
property of ``/redfish/v1/UpdateService``, currently
``/redfish/v1/UpdateService/upload``. Over HTTPS the image has to reach the
BMC in TLS records of at most 4 KiB, which curl can't arrange, so use
``scripts/fw-upload.py``, which sends it that way, checks the image header
first, and can reboot the BMC afterwards (``--reboot``):

```
scripts/fw-upload.py -k <addr> build/wallabmc/zephyr/zephyr.signed.bin
```

The password is ``-p``, ``$WALLABMC_PASSWORD`` or prompted for. A BMC that
serves no HTTPS is http, which needs ``-k``, as the
password then crosses the network in the clear.

Over plain HTTP, when the BMC serves it, curl works too:

```
curl -u admin:password -H 'Content-Type: application/octet-stream' \
    --data-binary @build/wallabmc/zephyr/zephyr.signed.bin \
    http://<addr>/redfish/v1/UpdateService/upload
```

The image can also be sent in pieces, in order, each a ``POST`` with a
``Content-Range`` header (``bytes first-last/total``) saying where it goes.
That is how the Web UI uploads it, since a browser can't limit the size of
the TLS records it sends.

### BMC shell

Most MCUs provide serial consoles via USB serial and via the Web UI. The Zephyr
application shell and logging is connected to this console. The shell includes
wallabmc commands.

The websocket BMC shell endpoint URL is /console/bmc and supports ws and
wss if ``CONFIG_APP_HTTPS`` (e.g., ``wss://wallabmc.local.net/console/bmc``).
It needs the admin password, and gives the same commands as the serial
console, so by default the shell is available over the network. Build with
``CONFIG_APP_WEB_TERMINAL_BMC_SHELL=n`` to keep it off the network. See
[Where the shell is available](docs/https-certificates.md#where-the-shell-is-available).
Redfish describes it as the ``CommandShell`` of ``/redfish/v1/Managers/bmc``,
with ``Oem`` in ``ConnectTypesSupported`` for the websocket, and gives the
path in ``Oem.WallaBMC.CommandShellWebSocketUri``.

### Host serial consoles

Each ``wallabmc,console-uart`` devicetree node is a host UART the BMC logs
into a ring buffer and serves on a websocket, ws or wss if
``CONFIG_APP_HTTPS`` (e.g.,
``wss://wallabmc.local.net/console/host``), and raw on a TCP port with
``CONFIG_CONSOLE_BRIDGE``, off by default when the websocket is built (``nc
<bmc> 22``). The websocket of a node is /console/ and its ``label`` in lower
case, and the first node has port 22, the next 23. Redfish lists the consoles under
``/redfish/v1/Managers/bmc/SerialInterfaces``, each with the path of its
websocket in ``Oem.WallaBMC.WebSocketUri`` and, when it has one, its TCP port
in ``Oem.WallaBMC.RawTcpPort``, and the web UI shows a terminal for each. A
websocket client, on a console or a JTAG chain, that is silent for 30 s is
sent a ping, and is dropped when three pings 5 s apart go unanswered, the
times a raw TCP client is probed on; prj.conf sets them.
Boards with one console have "Host", on port 22 and
/console/host; the Atlantis boards add "RCPU", on port 23 and
/console/rcpu. See
[the bindings](dts/bindings/).

A console's UART runs at its node's ``current-speed`` until a rate is set
for it: ``config bmc console RCPU 115200`` in the BMC shell, a PATCH of
``BitRate`` on its SerialInterface, the rate selector on its web terminal,
or its menu in wallabmctl. The BMC keeps the rate across reboots, and
``config show`` lists the consoles' rates. The SerialInterface reports
the rate in ``BitRate``, as a number in a string, with the devicetree's
in ``Oem.WallaBMC.DefaultBitRate``. The schema's ``BitRate`` enumeration
stops at 230400; a faster rate is reported all the same.

### Console history

Add ``?history=1`` to the websocket URL to first get the console output the BMC
has kept, the last ``CONFIG_APP_CONSOLE_LOG_SIZE`` bytes, so that what the host
printed before anyone was connected isn't lost; the web UI's terminal does
this.

### JTAG

Each ``wallabmc,jtag-gpio`` devicetree node is a chain the BMC bit-bangs for
OpenOCD's ``remote_bitbang`` driver, served raw on a TCP port, 7777 for the
first node and the next port for the next, and on a websocket, /jtag/ and
the node's ``label`` in lower case, which takes the admin password like the
consoles; ``CONFIG_JTAG_SERVER_TCP`` and ``CONFIG_JTAG_SERVER_WS`` build each
in, as ``CONFIG_CONSOLE_BRIDGE`` and ``CONFIG_APP_WEB_TERMINAL_HOST_SERIAL`` do
for the consoles, the raw TCP port off by default where the websocket is
built. A chain behind a board mux, as both of the Atlantis boards' are,
has the mux held on its route to the BMC for the length of a session, the
chain's name as the mux's ``Owner`` (see Board muxes), and on the route
chosen for it between sessions. Redfish lists the chains in the manager's
NetworkProtocol under ``Oem.WallaBMC.JTAG``, each with its name, whether
it is served, the path of its websocket and, with ``CONFIG_JTAG_SERVER_TCP``,
its port:

```
$ curl -sk -u admin:$PW https://wallabmc.local.net/redfish/v1/Managers/bmc/NetworkProtocol | jq .Oem.WallaBMC.JTAG
[
  {
    "Name": "Ascalon",
    "ProtocolEnabled": true,
    "WebSocketUri": "/jtag/ascalon"
  }
]
```

### Console input pacing

The BMC passes input to the host only as fast as the UART sends it, and it
answers a websocket ping only once it has sent the input that came before
the ping. A client that sends a lot of input, such as a file piped to the
console, can wait for the pong after each piece before sending the next,
so that the input doesn't pile up ahead of the BMC and reaching the end of
it means the BMC has it all. ``scripts/ws-pipe.py`` does this. It connects
a console websocket to a terminal, a pipeline, a command or a socket:

```
scripts/ws-pipe.py -k wss://wallabmc.local.net/console/host
cat commands.txt | scripts/ws-pipe.py -k wss://wallabmc.local.net/console/host
```

The password is ``-p``, ``$WALLABMC_PASSWORD`` or prompted for. The BMC shell
websocket doesn't answer pings, so input to it isn't paced.

### wallabmctl

``scripts/wallabmctl.py`` is a terminal UI for a BMC and its host. It shows
the host's power state and the BMC's firmware over Redfish, offers the power
actions, a BMC reboot and a firmware update, and brings the host consoles,
the BMC shell and the JTAG chains from their websockets to local TCP ports,
where a terminal, a YMODEM sender or OpenOCD can use them over the one
secure connection to the BMC. It can also log a console to a file and serve
a YMODEM receiver on the host with a file armed in advance, sets a
console's baud rate, and it lists the board's muxes (see Board muxes) and
routes them.

```
export WALLABMC_PASSWORD=<password>
scripts/wallabmctl.py -k wallabmc.local.net
openocd -c 'set BMC 127.0.0.1' -f boards/tenstorrent/common/openocd/ascalon-bmc.cfg
nc 127.0.0.1 5001
```

The password is ``-p``, ``$WALLABMC_PASSWORD`` or prompted for; a BMC that
serves no HTTPS is http, which needs ``-k``.

### Board muxes

Each ``wallabmc,mux`` devicetree node is a signal mux on the board that
the BMC routes: the Atlantis boards have "UART", which routes both SoC
UARTs between the BMC (``BMC``), the FT4232 USB bridge (``USB``) and
the headers (``Header``); "JTAG-Ascalon" and "JTAG-RCPU", which route
each JTAG chain the same way, ``USB`` by default; "BootFlash", which
gives the boot flash to the SoC (``SoC``) or the BMC (``BMC``) or
isolates it (``Off``), held-only, so on ``SoC`` until a subsystem takes
it; and "SD", which gives slot S2 to the SoC (``SoC``) or the BMC
(``BMC``) the same way, held-only too, on ``BMC`` while the card writer
has a job. The P550 has "UART", ``BMC`` or ``USB``. Each mux takes
its saved route at boot, or its devicetree default, and keeps a change
across reboots;
``config clear_and_reboot`` restores the defaults. A mux the host needs
on one route, the boot flash on ``SoC``, says so in its devicetree
``host-route``: ``power on`` is refused while a subsystem holds it
elsewhere, and logs a warning when it was routed elsewhere, since the
host may boot some other way; a mux a failed change left on no route
is put back on its route first. On the BMC shell,
``mux`` lists the muxes, ``mux UART`` shows one and ``mux UART USB``
routes it. Redfish lists them under
``/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes``, linked from the
manager's ``Oem.WallaBMC.Muxes``, each with its ``Routes``, ``Route``
and ``DefaultRoute``, and a PATCH of ``Route`` moves it; the web UI's
System page has the same as a table, a selector a mux:

```
curl -k -u admin:admin -X PATCH -H 'Content-Type: application/json' \
     -d '{"Route": "USB"}' https://<bmc>/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART
```

A console whose UART is routed away from the BMC stays listed and
logging, and sees nothing until the UART comes back; its
SerialInterface says so, in ``Oem.WallaBMC``: ``Mux``, a link to the
mux, ``MuxRoute``, the route that reaches the BMC, and ``Connected``,
whether the mux is on it, and the web UI's terminal notes it when
opened.

A subsystem that needs a route for a while holds the mux on it: the
member's ``ActiveRoute``, the route the lines are on, then differs from
``Route``, the choice the mux goes back to, ``Owner`` names the holder
for as long as it holds, and the PATCH is refused with 409 until it
lets go. A failed change leaves ``ActiveRoute`` out, the lines on no
route. The shell's listing says the same. A mux whose devicetree node
says ``held-only`` is routed that way alone: it stays on its default
route, its member says ``HeldOnly``, and the shell, a PATCH, wallabmctl
and the web UI refuse to move it. See [the bindings](dts/bindings/).

### Host control over I2C

Boards with a ``wallabmc,host-ctrl-i2c`` node give the host processor a
small control channel as an I2C target: the host can power itself off or
cycle its power, and the BMC can ask the host to shut down or reboot
gracefully, optionally raising an alert GPIO. See [Host control over
I2C](docs/host-ctrl-i2c.md) for the protocol.

### Board validation

``scripts/bringup/board-test.py`` checks a board's MCU pins and buses through the
BMC shell, over the network or the console UART: the inputs' idle levels, each mux's select lines on every
route, the DIP switches, the spare pins at their test points, the I2C
buses and what answers on them, the TMP117's alert made and seen, the
JTAG chains and host console UARTs looped at the socket and the UARTs
wired to each other, the muxes' USB and header routes looped from the
bench PC, the host power sequence with the PMICs' view of it, the MCU's
die temperature and its reset button, and, through the BMC's two
writers, the SD card slot and the boot flash, which it overwrites once
it has been told that it may. It
needs the BMC built as its ``test`` board variant, which adds Zephyr's
``gpio``, ``i2c`` and ``kernel`` shells and commands of its own. See
[Board validation](docs/board-test.md).

### HTTPS certificates

With ``CONFIG_APP_HTTPS`` each BMC generates its own HTTPS key on first boot
and a self-signed certificate for its hostname. Check the certificate's
fingerprint with ``bmc cert`` on the board's serial console before trusting
it, not in the web UI's BMC Shell, which runs over the connection being
checked. It can be replaced with a certificate signed by your own CA through
Redfish or the web UI. There are some limitations. See [HTTPS
certificates](docs/https-certificates.md).

### BMC shell settings and configuration

* ``help`` command listing with hierarchical help (e.g., ``help config``).
* ``config`` shell command can be used to configure the BMC.
* ``power`` can power the host on and off. On the Nucleo board there is no
  host CPU so one of the LEDs is a stand-in for a host power GPIO. Boards
  that describe their rails with ``wallabmc,power-rail`` devicetree nodes
  and list them in a ``wallabmc,power-sequencer`` node bring them up in
  that order with power-good checks and down in the reverse, power the
  host off when an input listed as a ``fault`` (such as an
  over-temperature line) asserts, and, with a ``reset-gpio-1`` alias,
  hold the host in reset until the last rail is up; see
  [the bindings](dts/bindings/).
* ``sd`` shows what the writer of the host's SD card is doing, probes
  the card and stops a job; see
  [Writing an SD card](#writing-an-sd-card).
* ``nor`` shows what the writer of the host's boot flash is doing,
  probes the flash and stops a job; see
  [Writing the boot flash](#writing-the-boot-flash).
* ``hexdump sd <offset> [<bytes>]`` shows up to 256 bytes of the host's
  SD card in hex while the host is off, and ``hexdump write sd <offset>
  <count> <hex digits>`` writes up to 128 bytes there; see
  [The hexdump command](docs/sd-card.md#the-hexdump-command).
  ``hexdump nor`` and ``hexdump write nor`` do the same with the host's
  boot flash; see [docs/nor.md](docs/nor.md#the-hexdump-command).

### Writing an SD card

The BMC can write a raw image to the host's SD card while the host is
off. **Everything on the card is overwritten.**
[sd-write.py](scripts/sd-write.py) sends the image and checks the
result:

```
scripts/sd-write.py -k <addr> os.img
```

The password is ``-p``, ``--password-file``, ``$WALLABMC_PASSWORD`` or
prompted for. A BMC that serves no HTTPS is http, which needs
``-k``, as the password then crosses the network in the clear.

``os.img`` is the image, and ``-k`` accepts the BMC's self-signed
certificate. On a terminal the tool shows the progress of the upload,
then that of the read-back of the card. When the BMC has written the
card, has read it back and has found the same data, the tool prints its
last line: ``ok, crc32`` and a number.

In the BMC shell, ``power state`` says whether the host is off and
``power off`` turns it off. ``sd status`` shows the progress of a write
and the last result, ``sd probe`` checks that a card answers without
writing to it, and ``sd abort`` stops a write.

* Host power on is refused until the write is over.
* A card that holds part of an image has zeros in sector 0 (the MBR,
  or the protective MBR of a GPT image), so that it does not look
  like a whole one. A write that fails before the BMC has written
  anything leaves the card as it was.
* If the tool ends with ``sd-write:`` and a reason such as ``card init
  failed``, or ``sd status`` says that a write has stalled, see
  [When a write fails or stalls](docs/sd-card.md#when-a-write-fails-or-stalls).

The Nucleo F7 builds take a card breakout for this
([nucleo_f7.md](boards/nucleo_f7.md#sd-card-breakout)).
The Atlantis SLT has its slot S2
([atlantis_slt_mcu.md](boards/atlantis_slt_mcu.md#sd-card-slot)).
The Atlantis EVB describes the same slot and keeps it disabled.
On an Atlantis SLT whose slot has never been used, validate the slot
first: see [below](#validating-the-sd-card-slot-at-board-bring-up).

[The SD card writer](docs/sd-card.md) has the rest: what the BMC does
during a write, the HTTP endpoints, and how to test a change to the
writer.

### Validating the SD card slot at board bring-up

On a new Atlantis SLT board, validate the slot before the first write.
[docs/sd-slt.md](docs/sd-slt.md) is the procedure, and its scripts are
in [scripts/bringup](scripts/bringup/). The validation overwrites the
card. Read the procedure's "Before you start" first: every use of
the slot powers part of the host, with the SoC in reset, and that needs
somebody's leave. The first step then powers the slot for a meter and
writes nothing; its ``sd hold`` is a command of the board validation
build, so the BMC runs the board's ``test`` variant for it
([docs/board-test.md](docs/board-test.md)). ``<tty>`` is the BMC's
serial console, where the test types the shell's ``sd`` commands:

```
scripts/bringup/test-sd.py -k --tty <tty> <bmc> hold
```

``scripts/bringup/board-test.py`` has the procedure's probe and most
tests of the procedure's validation as its group ``sd``, with the rest
of a board's checks. The procedure says which, and what stays its own.

### Writing the boot flash

The BMC can write an image to the host's boot flash while the host is
off. **The flash is overwritten from the image's offset for the length
of the image**, and the rest of it is kept.
[nor-write.py](scripts/nor-write.py) sends the image and checks the
result:

```
scripts/nor-write.py -k --offset <n> <addr> fw.bin
```

The password is ``-p``, ``--password-file``, ``$WALLABMC_PASSWORD`` or
prompted for. A BMC that serves no HTTPS is http, which needs
``-k``, as the password then crosses the network in the clear.

``fw.bin`` is the image, and ``-k`` accepts the BMC's self-signed
certificate. ``--offset`` says at which byte of the flash the image
goes, as a decimal number or as a hexadecimal one behind ``0x``:
without it the image goes at the start of the flash. On a terminal the
tool shows the progress of the upload. When the BMC has written the
last sector of the image, each sector read back as it was written, the
tool prints its last line: ``ok, crc32`` and a number, then how many
sectors the BMC had to write and how many already held the image's
bytes.

In the BMC shell, ``power state`` says whether the host is off and
``power off`` turns it off. ``nor status`` shows the progress of a
write and the last result, ``nor probe`` checks that the flash answers
without writing to it, and ``nor abort`` stops a write.

* Host power on is refused until the write is over.
* A flash that holds part of an image has the sectors that were
  written and, behind them, what it held before: nothing marks it as
  incomplete. After a write that failed or was stopped, write the
  image again before the host is powered on. A write that fails
  before the BMC has written anything leaves the flash as it was.
* If the tool ends with ``nor-write:`` and a reason such as ``no
  flash``, or ``nor status`` says that a write has stalled, see
  [When a write fails or stalls](docs/nor.md#when-a-write-fails-or-stalls).

The Atlantis SLT has its boot flash behind a mux that the BMC turns
([atlantis_slt_mcu.md](boards/atlantis_slt_mcu.md#boot-flash)).
The Atlantis EVB describes the same flash and keeps it disabled: the
flash and its mux have no power while the host is off.
On an Atlantis SLT whose flash the BMC has never written, validate the
boot flash path first: see
[below](#validating-the-boot-flash-path-at-board-bring-up).

[The boot flash writer](docs/nor.md) has the rest: what the BMC does
during a write, the HTTP endpoints, and how to test a change to the
writer.

### Validating the boot flash path at board bring-up

On a new Atlantis SLT board, validate the boot flash path before the
first write. [docs/nor-slt.md](docs/nor-slt.md) is the procedure, and
its scripts are in [scripts/bringup](scripts/bringup/). The validation
overwrites the whole flash. Read the procedure's "Before you start"
first: its questions are about the board, and need somebody who knows
it. The first step then turns the mux to the BMC for a meter and
writes nothing; its ``nor hold`` is a command of the board validation
build, so the BMC runs the board's ``test`` variant for it
([docs/board-test.md](docs/board-test.md)). ``<tty>`` is the BMC's
serial console, where the test types the shell's ``nor`` commands:

```
scripts/bringup/test-nor.py -k --tty <tty> <bmc> hold
```

``scripts/bringup/board-test.py`` has the procedure's probe and most
tests of the procedure's validation as its group ``nor``, with the rest
of a board's checks. The procedure says which, and what stays its own.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for information on how to contribute to this project.

## License

This project is licensed under the terms described in:

* [LICENSE](LICENSE) – code license
* [LICENSE_understanding.txt](LICENSE_understanding.txt) – license summary and clarification
* [LICENSE-DOCS](LICENSE-DOCS) – Creative Commons license for all documentation and logos
* [NOTICE](NOTICE) – attribution for third-party code

To list the third-party code in a particular firmware build, generate a
software bill of materials, see [docs/sbom.md](docs/sbom.md).
