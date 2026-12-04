# Bring-up scripts

What is run against a board when it is brought up, to validate its
hardware from the outside, and what tries those tests without a board.
The clients that a BMC's user runs, such as
[sd-write.py](../sd-write.py), and the tests of the firmware on QEMU,
such as [run_qemu_sd.py](../run_qemu_sd.py), are in `scripts`.

| Script | What it is |
| --- | --- |
| [test-sd.py](test-sd.py) | Validates the SD card slot of an Atlantis SLT board, over the network and on the BMC's serial console. **It overwrites the card**, and every run powers part of the host. Read [docs/sd-slt.md](../../docs/sd-slt.md) first: it has the steps in order, and what to ask before the first one |
| [sd_sim.py](sd_sim.py) | A simulated board for `test-sd.py`, to try the test without a board and to see what a failure looks like: [Try it without a board](../../docs/sd-slt.md#try-it-without-a-board) |
| [run_sd_selftest.py](run_sd_selftest.py) | Runs `test-sd.py` against simulated boards and checks what it says of each. It tests the test, not the firmware: [Testing the card writer](../../docs/sd-card.md#testing-the-card-writer) says what does. Run it after a change to `test-sd.py` or `sd_sim.py` |
