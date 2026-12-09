# Bring-up scripts

What is run against a board when it is brought up, to validate its
hardware from the outside, and what tries those tests without a board.
The clients that a BMC's user runs, such as
[sd-write.py](../sd-write.py) and [nor-write.py](../nor-write.py), and
the tests of the firmware on QEMU, such as
[run_qemu_sd.py](../run_qemu_sd.py) and
[run_qemu_nor.py](../run_qemu_nor.py), are in `scripts`.

| Script | What it is |
| --- | --- |
| [board-test.py](board-test.py) | Validates a board's MCU pins and buses through the BMC shell, over the network or on the BMC's serial console: the inputs' idle levels, each mux's select lines on every route, the DIP switches, the spare pins at their test points, the I2C buses, the host power sequence, the TMP117's alert, the JTAG chains and host UARTs looped at the socket and through the muxes' USB and header routes, the MCU's die temperature and its reset button. It needs the `board-test` build. Read [docs/board-test.md](../../docs/board-test.md) first |
| [test-sd.py](test-sd.py) | Validates the SD card slot of an Atlantis SLT board, over the network and on the BMC's serial console. **It overwrites the card**, and every run powers part of the host. Read [docs/sd-slt.md](../../docs/sd-slt.md) first: it has the steps in order, and what to ask before the first one |
| [sd_sim.py](sd_sim.py) | A simulated board for `test-sd.py`, to try the test without a board and to see what a failure looks like: [Try it without a board](../../docs/sd-slt.md#try-it-without-a-board) |
| [run_sd_selftest.py](run_sd_selftest.py) | Runs `test-sd.py` against simulated boards and checks what it says of each. It tests the test, not the firmware: [Testing the card writer](../../docs/sd-card.md#testing-the-card-writer) says what does. Run it after a change to `test-sd.py` or `sd_sim.py` |
| [test-nor.py](test-nor.py) | Validates the boot flash path of an Atlantis SLT board, over the network and on the BMC's serial console. **It overwrites the boot flash.** Read [docs/nor-slt.md](../../docs/nor-slt.md) first: it has the steps in order, and what to ask before the first one |
| [nor_sim.py](nor_sim.py) | A simulated board for `test-nor.py`, to try the test without a board and to see what a failure looks like: [Try it without a board](../../docs/nor-slt.md#try-it-without-a-board) |
| [run_nor_selftest.py](run_nor_selftest.py) | Runs `test-nor.py` against simulated boards and checks what it says of each. It tests the test, not the firmware: [Testing the flash writer](../../docs/nor.md#testing-the-flash-writer) says what does. Run it after a change to `test-nor.py` or `nor_sim.py` |
| [test-eeprom.py](test-eeprom.py) | Checks that the BMC of an Atlantis SLT board reaches the board's identity EEPROM, on the BMC's serial console alone. It writes nothing unless it is given `--write`: then the last 4 bytes of the EEPROM, where they are blank or hold its own marker, which it leaves blank. Read [docs/eeprom-slt.md](../../docs/eeprom-slt.md) first: it has the steps, and what a run needs |
| [eeprom_sim.py](eeprom_sim.py) | A simulated board for `test-eeprom.py`, to try the test without a board and to see what a failure looks like: [Try it without a board](../../docs/eeprom-slt.md#try-it-without-a-board) |
| [run_eeprom_selftest.py](run_eeprom_selftest.py) | Runs `test-eeprom.py` against simulated boards, a healthy one and one for each fault, and checks what it says of each and what it leaves in the EEPROM. With `--qemu` the board is the firmware on QEMU: [qemu_cortex_m3.md](../../boards/qemu_cortex_m3.md). It tests the test, not a board. Run it after a change to `test-eeprom.py` or `eeprom_sim.py` |
