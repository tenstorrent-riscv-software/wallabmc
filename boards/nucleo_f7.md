## Nucleo F7 family Documentation

WallaBMC is developed using Nucleo STM32F7 family of microcontrollers. The
primary target is the nucleo_f767zi. The following boards are supported:

 * nucleo_f767zi
 * nucleo_f756zg

### BMC serial console

The Nucleo exposes an STM32 UART as a serial device over the USB port.
WallaBMC puts the BMC console on this serial device that displays boot
and log messages, and can be used to query and configure the device.

The fingerprint of the BMC's HTTPS certificate is printed here at boot, and
shown by ``bmc cert``. Check it against the certificate your browser or client
sees before trusting it, see [HTTPS certificates](../docs/https-certificates.md).

### Host serial console

The Nucleo has USART6 connected to pins D0/D1 RX/TX on the CN10 connector.
WallaBMC uses this as the host serial console which can be accessed with the
WebUI terminal or raw TCP port 22 (``nc``, not ``telnet``). The pins would
have to be connected to something useful (e.g., each other have a loopback
UART that echoes back what is transmitted to it).

### SD card breakout

A passive SD card breakout (for example SparkFun BOB-12941) on CN8 gives
the BMC's card writer a card. ``scripts/sd-write.py`` and the ``sd``
shell command use the writer; see
[Writing an SD card](../README.md#writing-an-sd-card) in the top-level
README. SDMMC1 runs in 4-bit mode at 12 MHz with the MCU's internal
pull-ups.

| Breakout | MCU pin | Nucleo pin | Zio name |
| --- | --- | --- | --- |
| D0 | PC8 | CN8-2 | D43 |
| D1 | PC9 | CN8-4 | D44 |
| D2 | PC10 | CN8-6 | D45 |
| D3 | PC11 | CN8-8 | D46 |
| CLK | PC12 | CN8-10 | D47 |
| CMD | PD2 | CN8-12 | D48 |
| VCC | 3V3 | CN8-7 | |
| GND | GND | CN8-11 | |

Card detect and write protect are not used. Keep the wires short, and
insert the card before powering the board. There is no host on the Nucleo:
the "host" that must be off is the power LED, so run ``power off`` first.
``sd probe`` then checks the wiring without writing to the card:

```
uart:~$ power off
uart:~$ sd probe
card: <n> sectors (<m> MiB)
```

``card init failed`` points at 3V3, GND, CMD or CLK. A probe that stands
still for minutes before it fails points at D0. ``read failed`` points at
D1 to D3.
The breakout has run on these pins of a NUCLEO-F756ZG that ran the
Atlantis SLT image ([sd-nucleo.md](../docs/sd-nucleo.md)); the builds of
this page have not run with it.

### Building
```
cd wallabmc
west build -p --sysbuild -b nucleo_f767zi
```

To build with the flash and RAM limits of the Atlantis STM32F746ZG, see the
[Atlantis variant](nucleo_f767zi_atlantis.md).

### Flashing

```
west flash --runner openocd
```

Alternatively, use the `build/wallabmc/zephyr/zephyr.signed.hex` and
`build/mcuboot/zephyr/zephyr.hex` files, and run the openocd commands:

```
flash write_image erase build/mcuboot/zephyr/zephyr.hex
flash write_image erase build/wallabmc/zephyr/zephyr.signed.hex
```

Nucleo also supports online updates via the WallaBMC web interface redfish
firmware upload.
