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
scripts/fw-upload.py -k https://<addr> build/wallabmc/zephyr/zephyr.signed.bin
```

The password is ``-p``, ``$WALLABMC_PASSWORD`` or prompted for.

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
websocket in ``Oem.WallaBMC.WebSocketUri`` and its TCP port in
``Oem.WallaBMC.RawTcpPort``, and the web UI shows a terminal for each.
Boards with one console have "Host", on port 22 and
/console/host; the Atlantis boards add "RCPU", on port 23 and
/console/rcpu. See
[the bindings](dts/bindings/).

### Console history

Add ``?history=1`` to the websocket URL to first get the console output the BMC
has kept, the last ``CONFIG_APP_CONSOLE_LOG_SIZE`` bytes, so that what the host
printed before anyone was connected isn't lost; the web UI's terminal does
this.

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

### JTAG

Each ``wallabmc,jtag-gpio`` devicetree node is a chain the BMC bit-bangs for
OpenOCD's ``remote_bitbang`` driver, served raw on a TCP port, 7777 for the
first node and the next port for the next, and on a websocket, /jtag/ and
the node's ``label`` in lower case, which takes the admin password like the
consoles; ``CONFIG_JTAG_SERVER_TCP`` and ``CONFIG_JTAG_SERVER_WS`` build each
in, as ``CONFIG_CONSOLE_BRIDGE`` and ``CONFIG_APP_WEB_TERMINAL_HOST_SERIAL`` do
for the consoles, the raw TCP port off by default where the websocket is
built. Redfish lists the chains in the manager's NetworkProtocol under
``Oem.WallaBMC.JTAG``, each with its name, whether it is served, its port and
the path of its websocket:

```
$ curl -sk -u admin:$PW https://wallabmc.local.net/redfish/v1/Managers/bmc/NetworkProtocol | jq .Oem.WallaBMC.JTAG
[
  {
    "Name": "Ascalon",
    "ProtocolEnabled": true,
    "Port": 7777,
    "WebSocketUri": "/jtag/ascalon"
  }
]
```

### Terminal UI

``scripts/wallabmctl.py`` is a terminal UI for a BMC and its host. It brings the
host consoles, BMC shell and JTAG websockets out to local TCP ports, one
client at a time, for a terminal program or OpenOCD's ``remote_bitbang``,
and shows the host's power state and the BMC's firmware version from
Redfish. Up and Down select through its menus, the endpoints, the host
control and the BMC control, and Enter opens the selected endpoint's menu,
or does the selected action: host power on, off, cycle or reset, or a BMC
reboot, each after a confirmation, or a firmware update, which asks for
the image, offering the last one so that Enter uploads a new build of it,
typed with Tab completion or picked from a tree of the directory typed so
far, and uploads it with ``fw-upload.py`` for the BMC reboot to install.
An endpoint's menu takes the terminal to the console, until Enter ~ .
brings it back, logs the console to a file, arms the YMODEM sender with a
file, picked as the image is, or disconnects the endpoint's local client.
q quits. It needs the ``websockets`` and ``textual`` packages:

```
scripts/wallabmctl.py -k wallabmc.local.net
openocd -c 'set BMC 127.0.0.1' -f boards/tenstorrent/common/openocd/ascalon-bmc.cfg
nc 127.0.0.1 5001
```

The password is ``-p``, ``$WALLABMC_PASSWORD`` or prompted for. The BMC
shell is on local port 5000, the host consoles that Redfish lists on 5001
upward in that order, and the JTAG chains it lists on 7777 upward, the
numbers of the BMC's own TCP ports; the first ports are at the top of the
script. Host console input is paced by pings as above; BMC shell and JTAG
input isn't. An endpoint the BMC serves only on its raw TCP port, its
websocket not built in, is reached on that port instead, with no password
and no TLS, which the State column shows as ``raw TCP``: no latency is
measured, and input is paced by TCP alone. The BMC shell has no such
fallback, Redfish not giving its telnet port.

An endpoint's websocket is held while anything wants it: the terminal or
a local client, a log file, or an armed YMODEM sender, so that a console
is logged, and a receiver on the host served, with nobody attached. A
websocket lost to a BMC reboot is reconnected, which the terminal, the
client and the log hear of in lines like ``[<----- BMC connection lost,
reconnecting ----->]``, that the BMC's own output can't be mistaken for;
what the BMC said meanwhile is missed. OpenOCD on a JTAG chain hears
nothing of the kind, its stream being samples, and is disconnected instead,
the chain's state having gone with the websocket, to connect again and
start afresh. One the BMC closes, as it does when
another client takes the console, is let go, and the endpoint's menu then
offers to take the console back.

Armed, the YMODEM sender watches the host console for a receiver asking
for a file, U-Boot's ``loady`` or lrzsz's ``rb`` on the host: once it has
asked three times over at least two seconds with nothing else said, the
sender announces it on the console, sends the file, at the UART's speed,
and gives the console back; the terminal, the client and the log see the
announcements and the progress and nothing else of the transfer, and
Ctrl-C aborts it. The sender stays armed for the next receiver until
disarmed, so a build loads boot after boot.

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

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for information on how to contribute to this project.

## License

This project is licensed under the terms described in:

* [LICENSE](LICENSE) – code license
* [LICENSE_understanding.txt](LICENSE_understanding.txt) – license summary and clarification
* [LICENSE-DOCS](LICENSE-DOCS) – Creative Commons license for all documentation and logos
