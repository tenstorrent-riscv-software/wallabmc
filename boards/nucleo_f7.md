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
