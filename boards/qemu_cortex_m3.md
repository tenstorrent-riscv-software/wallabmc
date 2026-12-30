## QEMU Cortex M3 Documentation

The Zephyr QEMU Cortex M3 board is very limited but usable
for basic testing. It is used by CI, so that can show some
hints for how to use the machine, see
[scripts/run_qemu_ci.py](../scripts/run_qemu_ci.py).

### Building

QEMU does not use sysbuild.

```
cd wallabmc
west build -p always -b qemu_cortex_m3
```

### SD card writer

The overlay gives the machine a RAM disk of four sectors as its SD card
slot. It also gives the slot a host rail and the host a reset line.
Neither line drives anything. With them CI runs the writer's jobs that
need no card image, a probe, a dump, a write of two bytes and a hold,
which is a command of the board validation build,
`CONFIG_APP_BOARD_TEST`, set in this build's
`boards/qemu_cortex_m3.conf`. In each job the rail is held up with the
host in reset, and host power on is refused.
[The SD card writer](../docs/sd-card.md) describes the writer, and its
section [Testing the card writer](../docs/sd-card.md#testing-the-card-writer)
lists the tests.

A card image comes over HTTP, and the build that CI tests has no HTTP
server. [scripts/run_qemu_sd.py](../scripts/run_qemu_sd.py) writes the
RAM disk through the writer's HTTP endpoints. It needs a build of its
own, which fits the Redfish server into the machine's 64 KB of RAM:

```
west build -p always -b qemu_cortex_m3 -- -DCONFIG_REDFISH=y \
    -DCONFIG_APP_HTTPS=n -DCONFIG_APP_NOR=n -DCONFIG_PSA_CRYPTO=y \
    -DCONFIG_HTTP_SERVER_MAX_CLIENTS=4 -DCONFIG_APP_HEXDUMP=n \
    '-DCONFIG_DEFAULT_ADMIN_PASSWORD="testpw"' -DCONFIG_NET_MAX_CONTEXTS=10 \
    -DCONFIG_NET_BUF_RX_COUNT=20 -DCONFIG_NET_BUF_TX_COUNT=20 \
    -DCONFIG_SHELL_BACKEND_TELNET=n -DCONFIG_SHELL_TELNET_SUPPORT_COMMAND=n \
    -DCONFIG_MAIN_STACK_SIZE=3072 -DCONFIG_NET_LOG=y \
    -DCONFIG_NET_HTTP_SERVER_LOG_LEVEL_WRN=y
scripts/run_qemu_sd.py build/zephyr/zephyr.elf
```

`CONFIG_HTTP_SERVER_MAX_CLIENTS=4` gives the web server a client slot
for each client that a service accepts at a time (`N_HTTP_CLIENTS` in
`Kconfig`). `Kconfig` sets it only for a build with the web UI, and
with fewer slots Zephyr stops the build.
`CONFIG_APP_NOR=n` leaves the boot flash writer out: the machine has
no room for both writers beside the web server. A build that leaves a
writer out prints a Kconfig warning for the option that
`boards/qemu_cortex_m3.conf` sets for that writer:
`CONFIG_APP_NOR_SECTOR_SIZE` here, and `CONFIG_APP_SD_CHUNK_SIZE` in
a build without the SD card writer. The warning does no harm.
`CONFIG_APP_HEXDUMP=n` leaves the `hexdump` command out. The test does
not type it, and its shell buffers would take most of the RAM that
this build has left.

The last two options build the web server's warnings in: the test looks
for one of them. The run needs `qemu-system-arm` and port 8080 of this
computer free, so only one run at a time is possible. It tests HTTP/2
with frames that it makes itself and, if curl is installed, with curl.
`-v` prints the BMC's console at the end.

That build has no TLS, because the machine has no room for it. So this
test does not send a card image over HTTPS.

CI does not make that build or run that test.

### Boot flash writer

The overlay also gives the machine a simulated flash of four sectors
of 512 bytes as the host's boot flash, and puts the flash behind a
board mux of three lines, `BootFlash`. The lines drive nothing. With
them CI runs the writer's jobs that need no image, a probe, a hold, a
write of four bytes and a dump. In each job the writer holds the mux on
the BMC, as the `mux` command then shows, and host power on is refused.
CI also checks that a job of one writer keeps the other writer's jobs
out. The hold is a command of the board validation build
([docs/board-test.md](../docs/board-test.md)), which this build is
configured as.
[The boot flash writer](../docs/nor.md) describes the writer, and its
section [Testing the flash writer](../docs/nor.md#testing-the-flash-writer)
lists the tests.

An image comes over HTTP, and the build that CI tests has no HTTP
server. [scripts/run_qemu_nor.py](../scripts/run_qemu_nor.py) writes
the simulated flash through the writer's HTTP endpoints, and reads the
flash's bytes out of the machine's memory to check them. It needs a
build of its own: that of `scripts/run_qemu_sd.py`, above, with the SD
card writer left out in place of the boot flash writer, and with the
`hexdump` command, which this test types:

```
west build -p always -b qemu_cortex_m3 -- -DCONFIG_REDFISH=y \
    -DCONFIG_APP_HTTPS=n -DCONFIG_APP_SD=n -DCONFIG_PSA_CRYPTO=y \
    -DCONFIG_HTTP_SERVER_MAX_CLIENTS=4 \
    '-DCONFIG_DEFAULT_ADMIN_PASSWORD="testpw"' -DCONFIG_NET_MAX_CONTEXTS=10 \
    -DCONFIG_NET_BUF_RX_COUNT=20 -DCONFIG_NET_BUF_TX_COUNT=20 \
    -DCONFIG_SHELL_BACKEND_TELNET=n -DCONFIG_SHELL_TELNET_SUPPORT_COMMAND=n \
    -DCONFIG_MAIN_STACK_SIZE=3072 -DCONFIG_NET_LOG=y \
    -DCONFIG_NET_HTTP_SERVER_LOG_LEVEL_WRN=y
scripts/run_qemu_nor.py build/zephyr/zephyr.elf
```

The run needs `qemu-system-arm`. It takes a free port of this computer
by itself. It tests HTTP/2 with frames that it makes itself and, if
curl is installed, with curl. `-v` prints the BMC's console at the
end.

That build has no TLS, because the machine has no room for it. So this
test does not send an image over HTTPS.

CI does not make that build or run that test.

### hexdump command

CI types a dump and a write of the RAM disk and of the simulated flash
with the [hexdump command](../docs/sd-card.md#the-hexdump-command).
[scripts/run_qemu_hexdump.py](../scripts/run_qemu_hexdump.py) tests far
more of the command. The RAM disk and the simulated flash always answer,
and at once. So that test needs a build with
[sim/test-devices](../sim/test-devices), a Zephyr module that puts a
test disk between the SD slot and the RAM disk and a test flash between
the boot flash writer and the simulated flash:

```
T=$PWD/sim/test-devices
west build -p always -b qemu_cortex_m3 -- -DEXTRA_ZEPHYR_MODULES=$T \
    -DEXTRA_DTC_OVERLAY_FILE=$T/hexdump.overlay \
    -DEXTRA_CONF_FILE=$T/hexdump.conf
scripts/run_qemu_hexdump.py build/zephyr/zephyr.elf
```

- The test disk is a card of 8 GiB whose first two sectors and last two
  are the RAM disk's four. The sectors between them read as zeros and
  fail a write. So the test reaches offsets beyond 4 GiB.
- Its shell command `testsd` makes the next read or the next write of
  the card slow, or makes a read or a write fail, or a read return a
  wrong byte: `testsd` alone lists what it takes.
- The test flash hands every call on to the simulated flash, and its
  shell command `testnor` makes the next read or the next write slow,
  or makes a read or a write fail.
- The configuration stops the BMC on a stack that overflows and builds
  `kernel thread stacks` in, which the test prints at its end.

The run needs `qemu-system-arm` and takes about four minutes. It takes
a free port of this computer by itself. The test does not take the
BMC's word for what a device holds: it has QEMU save the RAM disk and
the simulated flash from the machine's memory and compares them with
every dump and after every write. `--stress SECONDS` then has both
shells, the UART's and telnet's, type random dumps and writes at once.
There each shell writes to bytes of its own and checks what its dumps
show of them, and the two devices are compared once at the end.

The module changes no file of the firmware: its `hexdump.overlay` adds
the two devices and their commands, and its `hexdump.conf` the stack
checks.

CI does not make that build or run that test.

### Testing the EEPROM checks

The `eeprom` checks of
[scripts/bringup/board-test.py](../scripts/bringup/board-test.py)
check the identity EEPROM of an Atlantis SLT board through the BMC's
shell ([docs/eeprom-slt.md](../docs/eeprom-slt.md)). QEMU has no I2C
bus that this firmware can use. [sim/test-devices](../sim/test-devices)
is a Zephyr module with one for tests: on it are a model of that
EEPROM, an M24M01, and a device where those boards have a temperature
sensor. Zephyr's own AT24 driver and its `eeprom` and `i2c` shell
commands run on top of it, and the bus and the EEPROM have the names
that they have on an Atlantis board. `fakei2c` in the shell gives the
bus or the part a fault that a board can have, and by itself says
which faults are set, how many writes the part took and how many of
its pages are not blank. The module's configuration leaves the SD
card writer out of the image: the checks do not use it, and the
machine's 64 KB of RAM have little room. It adds the `gpio` shell,
without which `board-test.py` takes an image for no board validation
build. Its overlay and configuration put it on this board:

```
cd wallabmc
T=$PWD/sim/test-devices
west build -p always -b qemu_cortex_m3 -d build-eeprom -- \
    -DEXTRA_ZEPHYR_MODULES=$T \
    -DEXTRA_DTC_OVERLAY_FILE=$T/eeprom.overlay \
    -DEXTRA_CONF_FILE=$T/eeprom.conf
```

[scripts/bringup/run_eeprom_selftest.py](../scripts/bringup/run_eeprom_selftest.py)
runs `board-test.py` against that image, with QEMU's console on a
pseudo-terminal and `--board atlantis_slt`, since the image names
another board. It needs `qemu-system-arm` on the PATH, as
`run_qemu_ci.py` does:

```
python3 scripts/bringup/run_eeprom_selftest.py --qemu build-eeprom/zephyr/zephyr.elf
```

It takes the cases of the self-test that can run there, 35 of them,
in four minutes, and expects of the firmware what it expects of
the simulated board: the same results of each check, as many
writes and the same bytes in the EEPROM afterwards. For the bytes it
reads the three pages whole where a case can leave some, and asks the
model how many pages are not blank. Which lines the firmware's shell
ran it cannot see: that is for the simulated board to show. The run
shows what the simulated board cannot: that the script reads the real
shell, with its colours, its echo and its late log lines, and that
Zephyr's driver makes of the checks' lines the transfers that such a
part takes, at both of its addresses and through its write cycle. It
shows nothing about the I2C controller of an Atlantis board's MCU,
its serial port or the part itself, nor about the 5 ms that the driver
waits for a write: QEMU's kernel clock ticks every 10 ms, so that the
wait is 20 ms there, and the case `slow` takes 40. It runs the script
on the console alone: this image has no web server, and so no shell
on a websocket. The script needs no host port, so it can run next to
`run_qemu_ci.py`. CI neither builds this image nor runs the test.
