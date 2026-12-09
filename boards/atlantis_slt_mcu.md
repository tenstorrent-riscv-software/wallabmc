## Atlantis SLT MCU Documentation

The STM32F746ZGT6 BMC on the Tenstorrent Atlantis SLT board. The board
definition, pin map and bring-up notes are in
[tenstorrent/atlantis_slt_mcu/doc](tenstorrent/atlantis_slt_mcu/doc/index.rst).
The port has so far run only on a
NUCLEO-F756ZG stand-in, not on an Atlantis board; see Known issues and the
bring-up checklist in the hardware reference.

### BMC serial console

The MCU console (UART8) is channel C of the FT4232H behind the USB-C debug
port and header J70.

### Identity EEPROM

[scripts/bringup/test-eeprom.py](../scripts/bringup/test-eeprom.py)
checks at bring-up that the BMC reaches the board's identity EEPROM,
`eeprom@56` on the bus `i2c@40005800`, on the BMC's serial console:
[docs/eeprom-slt.md](../docs/eeprom-slt.md) is the procedure. It needs
an image with Zephyr's `eeprom` and `i2c` shell commands, which this
image does not have. Its `test` variant, the build of
[Board validation](../docs/board-test.md), has them, and the procedure
has the line that builds this image with them. No Atlantis board has
run it.

### Host serial consoles

Two consoles come through the board's UART muxes, which the MCU points
at itself by default: its ``UART`` mux, which the ``mux`` shell command
and Redfish can point at the USB bridge or the headers instead. USART3
carries SoC UART1, the OpenSBI/Linux console: TCP port 22 and the web
UI's Host Console. USART2 carries SoC UART0, the RCPU boot ROM and HILT
console at 9600 baud (``config bmc console RCPU 115200`` in the BMC
shell once the OTP option is fused, kept across reboots): TCP port 23
and the RCPU Console. The TCP ports are raw; use ``nc``, not ``telnet``.

### SD card slot

With the host off the BMC can write a raw image to the card in slot S2:
[Writing an SD card](../README.md#writing-an-sd-card) in the README,
with `scripts/sd-write.py` as the client. The slot has no power then,
so for the length of a write the BMC brings up P5V, VCORE_0V8 and the
MPM54304 with the SoC held in reset. Host power on and power off are
refused until it is done.

On a new board, validate the slot before the first write:
[docs/sd-slt.md](../docs/sd-slt.md) is the procedure, with
`scripts/bringup/test-sd.py`, which overwrites the card. It starts
with questions to ask, since nothing in this repository says how
long the SoC may be held in that state. Its steps are also the SD card
items of the bring-up checklist in the
[hardware reference](tenstorrent/atlantis_slt_mcu/doc/hardware.rst).

### Boot flash

With the host off the BMC can write an image to the SoC's boot flash,
U19: [Writing the boot flash](../README.md#writing-the-boot-flash) in
the README, with `scripts/nor-write.py` as the client. The flash is
behind the mux U21, which the BMC turns to the MCU for the length of a
write and back to the SoC afterwards. The flash has power whenever the
board has, so a write brings up no host rail. Host power on is refused
until it is done. The writer has not run on an Atlantis board:
[Testing the flash writer](../docs/nor.md#testing-the-flash-writer)
says what it has run on.

On a new board, validate the boot flash path before the first write:
[docs/nor-slt.md](../docs/nor-slt.md) is the procedure, with
`scripts/bringup/test-nor.py`, which overwrites the whole flash. It
starts with questions to ask, since nothing in this repository says
what supplies the mux while the host is off. Its steps are also the
boot flash items of the bring-up checklist in the
[hardware reference](tenstorrent/atlantis_slt_mcu/doc/hardware.rst).

### Building
```
cd wallabmc
west build -p --sysbuild -b atlantis_slt_mcu
```

### Flashing

```
west flash --runner openocd
```

Also see instructions on
[flashing the Atlantis SLT](tenstorrent/atlantis_slt_mcu/support/README.md)
