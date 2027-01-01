.. _atlantis_slt_mcu_bringup:

Atlantis SLT Bring-up
#####################

What is still to be checked on the board, and the open hardware issues.
:doc:`hardware` has the pin map and the board's jumpers, switches and test
points.

Test build and scripts
**********************

The board test build is the ``test`` variant:
``west build --sysbuild -b atlantis_slt_mcu/stm32f746xx/test``. It adds the
shell commands the scripts use (``gpio``, ``i2c``, ``eeprom``, the bench
loops, ``nor hold``/``sd hold``) and leaves out HTTPS, so connect with
``-k`` over plain HTTP and ``ws://``.

- ``scripts/bringup/board-test.py``: the board checks, run over the BMC's
  console (``--tty``) or the network. ``docs/board-test-slt.md`` is the
  quick start, ``docs/board-test.md`` the reference. At its start it
  powers the host off and disables auto power-on, checked in flash.
- ``scripts/bringup/test-sd.py`` and ``test-nor.py``: holds for a meter and
  the full SD and boot flash validation (``docs/sd-slt.md``,
  ``docs/nor-slt.md``).

Checklist
*********

Board set-up
============

#. Jumpers as the quick start lists them: J31 fitted (ATX on), J17 at 2-5
   (MCU enables VCORE), SoC socket empty. SW2 and SW3 all ON, SW4 all OFF
   (see the mux selects issue). PCIe root-port mode, which the SYS_RSTN
   check expects: J51 open, J80 and J81 fitted.
#. Before fitting a fan on J64, check its pinout with a meter: as drawn
   pin 1 is NC, 2 is 12 V and 3 is ground, unlike a usual fan plug.
#. Before WallaBMC first runs, reset the MCU's backup domain: 12 V and the
   cell in J62 off together until P_VBATL reads 0 V. A factory test or
   another image may have chosen the RTC's clock, started the LSE or set
   its bypass, which ``clock lse`` then misreads. This also clears the
   SoC-side S35390A RTC. Leave the cell out until the RTC step.
#. Flash the test build over SWD (FT4232 channel A on J39, J61 as the
   fallback).

Without a SoC
=============

#. Network: a link and an address prove the PHY's MDIO address (1, per
   SNLS647I rev I). Otherwise read the boot log: ``No PHY found at address
   1`` means it is 0, so change ``reg`` on ``eth_phy`` ("Troubleshooting" in
   ``docs/board-test-slt.md``).
#. ``board-test.py --skip eeprom,sd,nor``, with this computer's clock
   NTP-synchronised: first the ``clock`` group, HSE (Y12) against this
   computer's clock over up to five minutes, then ``clock lse`` starts Y13
   with a timeout and measures it, the RTC left on the LSI (``clock lse
   high`` tries the highest drive). Then pins, muxes, switches, I2C
   buses, JTAG and UART loops, MCU reset, and the power sequence with the
   PMICs read at each stage and TJ_MAX tripped from the SoC side. With
   ``--ftdi``, ``--far-tty`` and ``--far-i2c`` it also tests the SoC side of
   the links with no SoC (quick start, step 1).
#. ``board-test.py --only eeprom,sd,nor``: the identity EEPROM's last four
   bytes, slot S2 and the whole boot flash are overwritten. Answer "Questions
   to ask first" in ``docs/sd-slt.md`` and ``docs/nor-slt.md`` before the
   first run.
#. Read the card back in a card reader with ``test-sd.py --check-card``;
   check the flash keeps data across a power cycle with ``test-nor.py``
   ``unique``, B1 off and on, then ``reread``.
#. Measure, as the scripts cannot:

   - PG_PH1 at PC7 with VCORE up, J13 open (see issues).
   - MPM54304_GPIO (PF10): low before MPM54304_EN, high after. ``power on``
     failing at step 3 with ``still good`` means U53 has no input or its
     MTP does not set the pin as PG.
   - The handshakes at the SoC side of R866, R867 and R871: about 1.65 V.
   - SYS_RSTN_3V3 (PG5, high asserts reset) on a scope across ``power on``
     and ``power off``: high until after OTP_PWRRDY rises, low while the
     host runs, high again before the enables drop. With J81 fitted and
     J51 open the x16 slot's PERST# is low whenever PG5 is high.
   - With J39 out, the console receive line at J70 pin 2: if it does not
     rest high, try ``bias-pull-up`` on ``uart8_rx_pe0``. Until then keep
     J39 connected.

#. RTC on the LSE: once the ``clock`` group passes, enable ``clk_lse`` and
   set ``rtc`` to ``STM32_SRC_LSE RTC_SEL(1)`` in a test build. If Y13 does
   not start the boot hangs silently: raise ``driving-capability``.
   ``devmem 0x40023870`` (RCC_BDCR): third hex digit from the right is ``1``
   on the LSE, ``2`` on the LSI. The RTC source changes only after 12 V and
   the cell are both removed. Fit a CR1220 in J62 only once the RTC runs
   from Y13.

With a SoC
==========

#. Consoles through a ``power on``: boot ROM and HILT on TCP port 23 at
   9600 baud (``config bmc console RCPU 115200`` if fused for it), then
   OpenSBI/Linux on port 22.
#. TJ_MAX (PG0) with the SoC running: low, and no ``TJ_MAX_3V3 asserted at
   reset release`` from ``power on``. Also read it with the SoC held in
   reset through J71.
#. SYS_RSTN with a USB-C cable on J71 to an idle host.
#. Boot the SoC from slot S2 and from the boot flash after writing them
   with ``scripts/sd-write.py`` and ``scripts/nor-write.py``: the proof that
   each mux gives the device back. Which J42 setting selects each is not
   documented.

Known issues
************

- **PG_PH1 level**: PG of the TPS546E25 also drives LED DS2 through 1K, so
  high sits near 2 V, between the STM32's VIH of 1.8 V (design) and 2.3 V
  (tested). A low read fails ``power on`` at step 2 with ``VCORE_0V8_EN:
  PG_PH1 not good``. Fix: buffer the LED or remove DS2; meanwhile replace
  ``power-good`` on ``vcore_0v8`` with ``settle-ms`` in
  ``atlantis_wallabmc.dtsi``.
- **PG_PH2**: undocumented for the secondary of a stacked pair, so unused.
  Add it to ``power-good`` if PC6 follows VCORE with J13 open.
- **SoC reset from the USB bridge**: U73 ADBUS4 (DTR#) drives the SoC reset
  directly and is high unless the host drives it low, so a J71 cable to an
  idle host, or a port close, resets the SoC. It needs a pull-down and series
  resistor, an inverted sense or an EEPROM setting.
- **Mux selects**: WallaBMC drives all six JTAG and UART select lines; the
  board's documentation has the JTAG selects, and in places the UART ones,
  as inputs that read SW2/SW3/SW4. Driving high into an ON section draws
  6.6 mA. Not settled. With the settings above no UART select is ever
  driven into a closed section, but a JTAG select is while its mux is on
  ``BMC`` or ``Header``, as the ``mux`` checks route it.
- **BOOT0**: R591 (0R) holds BOOT0 low, so J69 cannot select the system
  bootloader. Recovery is SWD. R591 should become a pull-down, or J69 go.
- **TJ_MAX polarity**: undocumented. The sequencer takes high as hot. If
  it is active low, ``tj_max`` needs ``GPIO_ACTIVE_LOW``. While the SoC is
  in reset U61's pull-up holds it high, which a reset from J71 with the host
  on would take as a trip.
- **eFuse**: only B1 and the SoC-side FT4232 (BDBUS7) reach it; the MCU path
  (R814) is not fitted, so the BMC cannot power-cycle the board.

Feature work
************

#. Watch the power goods while the host is on and act on a loss.
#. A timed power-off order, if the SoC needs one.
#. Keep the host power state across a BMC reset, which powers it off.
#. TMP117 readings in ``sensors`` and Redfish (it is in the devicetree).
#. PMBus telemetry on ``i2c4`` when J67/J68 give the bus to the MCU.
#. RTC on the LSE once Y13 is verified.
#. Report the fault inputs and the last trip in the shell and Redfish.
