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
| [board-test.py](board-test.py) | Validates a board's MCU pins and buses through the BMC shell, over the network or on the BMC's serial console: the inputs' idle levels, each mux's select lines on every route, the DIP switches, the spare pins at their test points, the I2C buses, the SLT's identity EEPROM, the host power sequence and its rails on a scope, the TMP117's alert, the JTAG chains and host UARTs looped at the socket and through the muxes' USB and header routes, the host UARTs against a tty at their far end, the SoC I2C link from an I2C master at its far end, the MCU's die temperature and its reset button, and, through the BMC's two writers, the SD card slot and the boot flash: its groups `sd` and `nor`, which **overwrite the card and the boot flash**, asked first. It needs the `board-test` build. Read [docs/board-test.md](../../docs/board-test.md) first |
| [run_board_selftest.py](run_board_selftest.py) | Runs the `sd` and `nor` groups of `board-test.py` against the simulated boards `sd_sim.py` and `nor_sim.py` and checks what it says of each; a few cases hold the script's prompts, its reopen of a shell and its reading of a console's log. It tests the script, not the firmware. Run it after a change to the script or to either simulated board |
| [run_test_data_selftest.py](run_test_data_selftest.py) | Builds `src/test_data.c`, the test data of `sd fill` and `nor fill`, for this computer and checks that it makes the bytes of `test_data()` in `test-sd.py`, which the scripts and the simulated boards take a card or a flash to hold. It needs a C compiler. Run it after a change to either |
| [test-sd.py](test-sd.py) | Validates the SD card slot of an Atlantis SLT board, over the network and on the BMC's serial console. **It overwrites the card**, and every run powers part of the host. Read [docs/sd-slt.md](../../docs/sd-slt.md) first: it has the steps in order, and what to ask before the first one |
| [sd_sim.py](sd_sim.py) | A simulated board for `test-sd.py` and for the `sd` group of `board-test.py`, to try the test without a board and to see what a failure looks like: [Try it without a board](../../docs/sd-slt.md#try-it-without-a-board) |
| [run_sd_selftest.py](run_sd_selftest.py) | Runs `test-sd.py` against simulated boards and checks what it says of each. It tests the test, not the firmware: [Testing the card writer](../../docs/sd-card.md#testing-the-card-writer) says what does. Run it after a change to `test-sd.py` or `sd_sim.py` |
| [test-nor.py](test-nor.py) | Validates the boot flash path of an Atlantis SLT board, over the network and on the BMC's serial console. **It overwrites the boot flash.** Read [docs/nor-slt.md](../../docs/nor-slt.md) first: it has the steps in order, and what to ask before the first one |
| [nor_sim.py](nor_sim.py) | A simulated board for `test-nor.py` and for the `nor` group of `board-test.py`, to try the test without a board and to see what a failure looks like: [Try it without a board](../../docs/nor-slt.md#try-it-without-a-board) |
| [run_nor_selftest.py](run_nor_selftest.py) | Runs `test-nor.py` against simulated boards and checks what it says of each. It tests the test, not the firmware: [Testing the flash writer](../../docs/nor.md#testing-the-flash-writer) says what does. Run it after a change to `test-nor.py` or `nor_sim.py` |
| [eeprom_sim.py](eeprom_sim.py) | A simulated board for the `eeprom` checks of `board-test.py` and the scan of their bus, to try them without a board and to see what a failure looks like: [Try it without a board](../../docs/eeprom-slt.md#try-it-without-a-board). It answers no other check of that script |
| [run_eeprom_selftest.py](run_eeprom_selftest.py) | Runs the `eeprom` checks of `board-test.py` against simulated boards, a healthy one and one for each fault, and checks what they say of each and what they leave in the EEPROM. With `--qemu` the board is the firmware on QEMU: [qemu_cortex_m3.md](../../boards/qemu_cortex_m3.md). It tests the checks, not a board. Run it after a change to those checks, to the way `board-test.py` drives the shell, or to `eeprom_sim.py` |
