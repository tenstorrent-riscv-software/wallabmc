.. SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
..
.. SPDX-License-Identifier: Apache-2.0

Atlantis SLT BMC Hardware Reference
***********************************

This document maps the STM32F746ZGT6 pins to board signals on the
Tenstorrent Atlantis SLT board and records what WallaBMC does with them.
Board signal names are used throughout. "The board's documentation"
means the documentation written for the board itself, which is not in
this repository.

MCU overview
============

- **MCU**: STM32F746ZGT6 (U23, LQFP144), Cortex-M7 at 216 MHz, 1 MB flash,
  256 KB SRAM + 64 KB DTCM
- **Supply**: P3V3 from U50 (TPS548B28, 12 V to 3.3 V). U50 is enabled by a
  fixed divider, so the MCU is powered whenever 12 V is present and cannot
  power itself off. ATX standby power for the BMC was deferred to the EVB.
- **Clocks**: 8 MHz crystal Y12 (HSE), 32.768 kHz crystal Y13 (LSE, not yet
  enabled: the RTC runs from LSI until the crystal is verified)
- **RTC backup**: VBAT is P_VBATL, the D18 diode-OR of the CR1220 coin cell
  in J62 and P3V3, shared with the SoC-side S35390A RTC. While
  12 V is present VBAT sits at P3V3 minus a diode drop and the cell is
  not loaded; the cell carries the backup domain only with the board
  unpowered, and VBAT never floats. Without a cell the MCU RTC loses time
  on every power cycle, and with one as well until it runs from the LSE
  (see the bring-up checklist). The ADC VBAT channel reads P_VBATL, not
  the cell.
- **BOOT0**: strapped low by R591 (0R), so the MCU always boots from flash
  (MCUboot). The J69 jumper only adds R590 4.7K to P3V3 and does nothing
  while R591 is fitted; the ST system bootloader needs R591 removed and
  the jumper fitted.
- **Reset**: button B3 on NRST
- **Board ID**: PD10/PD11 strapped low on SLT ("STM32ID: 00")

Debug and console
=================

The FT4232H U42 on USB-C port J39 provides:

.. list-table::
   :header-rows: 1

   * - Channel
     - Function
     - Notes
   * - A (ADBUS0-2, ADBUS5)
     - MCU SWD
     - ADBUS0 SWCLK, ADBUS1 (DO) to SWDIO via 470R, ADBUS2 (DI) to SWDIO.
       ADBUS5 is wired to PC0 (``ft232_gpio``), purpose undefined. See
       ``support/README.md``.
   * - B
     - unused
     -
   * - C (CDBUS0/1)
     - MCU console
     - UART8 (PE1 TX, PE0 RX), 115200 8N1. Zephyr console and shell.
       As drawn nothing pulls the receive line up on the board, and the
       MCU's own pull-up is off; U42, which drives it, has no supply
       with the cable out of J39 (see the bring-up checklist).
   * - D
     - unused
     -

Headers: J61 SWD (1 SWCLK, 2 SWDIO, 3 3V3, 4 GND), J70 UART (1 MCU TX,
2 MCU RX, 3 3V3, 4 GND).

Pin map
========

Implemented in WallaBMC
-----------------------

.. list-table::
   :header-rows: 1

   * - STM32 pin
     - Signal
     - DTS node / alias
     - Description
   * - PE1 / PE0
     - STM32_UART_TX / RX
     - ``uart8``
     - MCU console, FT4232 channel C and J70
   * - PD5 / PD6
     - STM_USART2_TX / RX
     - ``usart2``, ``uart`` of ``console_rcpu``
     - SoC UART0 through mux U82, the RCPU boot ROM and HILT console at
       9600 baud (TCP port 23, ``/console/rcpu``)
   * - PD8 / PD9
     - STM_USART3_TX / RX
     - ``usart3``, ``uart`` of ``console_host``
     - SoC UART1 through mux U83, the Ascalon OpenSBI/Linux console
       (TCP port 22, ``/console/host``)
   * - PD15
     - SYS_UART_SEL0
     - ``host_uart_mux``, the ``UART`` mux
     - UART mux S0, high on the ``BMC`` route (see Host console UART mux)
   * - PD14
     - SYS_UART_SEL1
     - ``host_uart_mux`` + gpio-hog
     - UART mux S1, low on the ``BMC`` and ``USB`` routes and through MCUboot
   * - PG15
     - LED DS4
     - ``green_led`` / ``status-led``
     - Green LED, active high, Morse "OK" blinker
   * - PG8
     - button B2
     - ``user_button`` / ``reset-button``
     - Active low, internal pull-up. Hold 10 s to clear config and reboot
   * - PG5
     - SYS_RSTN_3V3
     - ``sys_rstn`` / ``reset-gpio-1``
     - SoC reset request, active high (see SoC reset)
   * - PE9
     - POWER_5V_EN
     - ``power_5v_en``, rail ``p5v`` (step 1)
     - P5V enable (see Power)
   * - PE13
     - VCORE_0V8_EN
     - ``vcore_0v8_en``, rail ``vcore_0v8`` (step 2)
     - TPS546E25 x2 CNTL via J17 (0.8 V, 80 A)
   * - PE12
     - MPM54304_EN
     - ``mpm54304_en``, rail ``mpm54304`` (step 3)
     - DVDD_3V3, DVDD_1V8, AVDD_1V8, AVDD_0V8
   * - PE15
     - DDR_VDD_EN
     - ``ddr_vdd_en``, rail ``ddr_vdd`` (step 4)
     - TPS51488 VDD1 1.8 V and VDD2 1.05 V
   * - PB14
     - DDR_VDD2L_EN
     - ``ddr_vdd2l_en``, rail ``ddr_vdd2l`` (step 5)
     - TPS746 0.9 V (from VDD1)
   * - PE14
     - DDR_VDDQ_EN
     - ``ddr_vddq_en``, rail ``ddr_vddq`` (step 6)
     - TPS51488 VDDQ 0.5 V
   * - PE10
     - PCIE_VP_EN
     - ``pcie_vp_en``, rail ``pcie_vp`` (step 7)
     - TPS628681 PCIE_0V8
   * - PE11
     - PCIE_VPH_EN
     - ``pcie_vph_en``, rail ``pcie_vph`` (step 8)
     - TPS628682 PCIE_1V8
   * - PG6
     - PWR_GOOD_5V
     - ``pwr_good_5v``, rail ``p5v`` (step 1) power good
     - P5V in regulation (high)
   * - PC7 / PC6
     - PG_PH1 / PG_PH2
     - ``pg_ph1``, rail ``vcore_0v8`` (step 2) power good; ``pg_ph2``
       unused
     - VCORE phases in regulation, high. PG_PH1 gates the step. PG_PH2
       sits at the ~4.4 V LDO with J13 open; PG_PH1 is clamped by
       LED DS2 to about 2 V (see Known issues)
   * - PF10
     - MPM54304_GPIO
     - ``mpm54304_gpio``, rail ``mpm54304`` (step 3) power good
     - MPM54304 power good (open drain with the -0001 MTP, no board
       pull-up, internal pull-up enabled)
   * - PG7
     - PWR_GOOD_LPDDR5
     - ``pwr_good_lpddr5``, rail ``ddr_vdd`` (step 4) power good
     - VDD1 and VDD2 good (high, ~3.4 V level)
   * - PA10
     - PWR_GOOD_0V9
     - ``pwr_good_0v9``, rail ``ddr_vdd2l`` (step 5) power good
     - DDR_VDD2L good (high)
   * - PG1 / PG2
     - PWR1_GD_3V3 / PWR2_GD_3V3
     - ``pwr1_gd_out`` / ``pwr2_gd_out`` + gpio-hogs, rails ``pwr1_gd`` /
       ``pwr2_gd`` (steps 9 / 10)
     - Power-good handshakes to the SoC through R864-R867 beside U61
       (push-pull only), raised at step 9 / 10 of a power on
   * - PF2
     - OTP_PWRRDY_3V3
     - ``otp_pwrrdy_out`` + gpio-hog, rail ``otp_pwrrdy`` (step 11)
     - OTP power-ready handshake to the SoC through R870/R871 beside
       U85 (push-pull only), raised at step 11 of a power on
   * - PG0
     - TJ_MAX_3V3
     - ``tj_max``, ``fault`` of ``power_sequencer``
     - SoC junction over-temperature output through U61; a rising edge
       while the host runs powers it off (see Power)
   * - PG10/PG9/PG11/PG12/PG13
     - STM32_JTAG1_TCK/TMS/TDI/TDO/TRST
     - ``jtag_ascalon``
     - Ascalon JTAG bit-bang, TCP port 7777, the default chain (see JTAG)
   * - PA11 / PA12
     - SYS_JTAG1_SEL0 / SEL1
     - ``ascalon_jtag`` mux
     - Ascalon JTAG mux select, the ``JTAG-Ascalon`` mux: on its route,
       ``USB`` (00) by default, and on ``BMC`` (01) while a client is
       connected; SW3 counts only through MCUboot
   * - PF12/PF11/PF13/PF14/PF15
     - STM32_JTAG0_TCK/TMS/TDI/TDO/TRST
     - ``jtag_rcpu``
     - RCPU JTAG bit-bang, TCP port 7778
   * - PA5 / PA6
     - SYS_JTAG0_SEL0 / SEL1
     - ``rcpu_jtag`` mux
     - RCPU JTAG mux select, the ``JTAG-RCPU`` mux, same scheme with SW2
   * - PA1,PA2,PA7,PB0,PB1,PB11-PB13,PC1-PC5,PE2
     - ETH_MII_* / ETH_MDC / ETH_MII_MDIO
     - ``mac``, ``mdio``
     - MII to DP83826E PHY
   * - PE3
     - ETH_RSTN
     - ``eth_phy`` reset-gpios
     - PHY reset, active low
   * - PF1 / PF0
     - I2C6_SCL / SDA
     - ``i2c2``
     - TMP117 and M24M01 EEPROM, 4.7K pull-ups (R873/R874)
   * - PB8 / PB7
     - I2C2_SCL_3V3 / SDA_3V3
     - ``i2c1``
     - Level-shifted link to SoC I2C2 (enabled, unused)
   * - PE5, PE6, PE7
     - QSPI_MUX_EN, IN1, IN2
     - ``boot_flash_mux``, the ``BootFlash`` mux, + gpio-hogs
     - Boot flash to the SoC by default (all low), see Boot flash and SD
       muxes; the ``boot-nor`` node's mux, held on the MCU for a job
   * - PF6-PF9, PB2, PB6
     - STM_QSPI_*
     - ``quadspi``, ``mx25l12833f``; PB6 + gpio-hog
     - MCU access to the boot flash when the mux selects it;
       ``mx25l12833f`` is the ``flash`` of the ``boot-nor`` node. The
       hog pulls the chip select, PB6, up from boot
   * - PE8, PG3, PG4
     - SDIO_MUX_EN, IN1, IN2
     - ``sd_mux``, the ``SD`` mux, + gpio-hogs
     - SD slot S2 given to the SoC (all low); the ``sd-slot`` node's
       mux, held on the MCU for a job
   * - PC8-PC12, PD2
     - STM_SDIO_*
     - ``sdmmc1``
     - MCU access to SD slot S2 when the mux selects it; the ``disk`` of
       the ``sd-slot`` node
   * - PA9
     - SDIO1_DET
     - ``sdio1_det``
     - Card detect of slot S2, assumed active low; read by the card
       writer at the start of a job

Defined in the DTS, not yet used
--------------------------------

.. list-table::
   :header-rows: 1

   * - STM32 pin
     - Signal
     - DTS node
     - Direction
     - Description
   * - PA3, PA4, PD1, PD0
     - GPIO2/8/11/12_3V3
     - ``soc_gpio*``
     - Bidir
     - SoC GPIO_DATA[2/8/11/12] through auto-direction shifters. GPIO11/12
       also on header J53 pins 3/1
   * - PA8
     - SDIO0_DET
     - ``sdio0_det``
     - In
     - Card detect for slot S1, assumed active low
   * - PD3
     - Sensor_ALERT
     - ``tmp117`` alert-gpios
     - In
     - TMP117 alert, active low, 4.7K pull-up
   * - PD12 / PD13
     - I2C5_SCL / SDA
     - ``i2c4`` (disabled)
     -
     - PMIC bus when J67/J68 are jumpered 1-2
   * - PF3 / PF4
     - FT4232_GPIO2 / GPIO3
     - ``ft4232_gpio*``
     -
     - Spare lines from the SoC-side FT4232 U73 channel A
   * - PC0
     - FT232_GPIO
     - ``ft232_gpio``
     - In
     - MCU-side FT4232 U42 ADBUS5 through R815, purpose undefined; never
       drive it
   * - PD10 / PD11
     - STM32_ID0 / ID1
     - ``stm32_id*``
     - In
     - Board ID straps, both low on SLT
   * - PC14 / PC15
     - Y13
     - ``clk_lse`` (disabled)
     -
     - 32.768 kHz crystal, enable once it is seen to start

Not connected or spare
----------------------

PA0, PB5, PB9, PB10, PB15, PD4, PD7, PF5 and PG14 only reach test points
M24-M32. The eFuse enable from U42 ADBUS4 is behind the
unpopulated 0R link R814. PC13 and PB3 are unconnected. PA15 and PB4
have 4.7K pull-ups only.

Ethernet
========

- **PHY**: TI DP83826E (U25) in BASIC pin mode, 25 MHz crystal, RJ45 J20
- **Interface**: MII (straps "100M Auto negotiation / MII MAC mode / Full
  Duplex"). The fitted strap resistors are R680/R681 1.5K (MII) and R233
  1.5K (full duplex); auto-negotiation and 100M are the PHY's internal
  defaults, the LED0/LED1 pull-ups R235/R236 are not fitted. RX_ER, CRS
  and COL are not wired to the MCU; fine for full duplex.
- **MDIO address**: no address straps are fitted, so the address is the
  datasheet default. SNLS647I rev I gives PHY_ADD0 = 1 (RX_D3 has an
  internal pull-up) so the DTS uses address 1. Older datasheet revisions
  and app note SNLA338A say 0. **Verify at bring-up** by reading
  PHYIDR1/PHYIDR2 (0x2000/0xA131) at addresses 0 and 1; a wrong address
  logs "No PHY found" and leaves the BMC without network.
- **Reset**: ETH_RSTN (PE3), active low, 4.7K pull-up. The DTS asserts it
  for 100 us and waits 5 ms before the first MDIO access, per the datasheet.
- **Interrupt**: ETH_MII_INTR (PE4), open drain, active low, 4.7K pull-up.
  Not in the DTS: the generic ``ethernet-phy`` driver polls.
- **ModeSelect**: pin 1 is pulled down through 1K (R679), which holds it
  below the 0.6 V bootstrap VIL for any internal pull-up above 4.5K, so
  BASIC mode is fixed. The RJ45 LEDs are PHY-driven, active low, with no
  firmware involvement.

Host console UART mux
=====================

SoC UART0 and UART1 are 1.8 V signals level shifted by U89 and then routed
by two SN74CB3Q3253 muxes (U82 for UART0, U83 for UART1) that share the
select lines:

.. list-table::
   :header-rows: 1

   * - SEL1 (PD14) : SEL0 (PD15)
     - UART0 / UART1 connected to
   * - 0 0
     - SoC-side FT4232 U73 channels C / D (USB-C J71)
   * - 0 1
     - MCU USART2 / USART3
   * - 1 0
     - Headers J77 / J78 (1 TX in, 2 RX out, 3 3V3, 4 GND)
   * - 1 1
     - nothing (SoC RX lines float)

Both lines have 4.7K pull-ups and a DIP switch (SW4) that grounds them
through 499R when ON. WallaBMC routes them as its ``UART`` mux, a
``wallabmc,mux`` node (see ``dts/bindings``) with the routes ``BMC``
(01), ``USB`` (00) and ``Header`` (10), on ``BMC`` by default: while the
BMC runs both SoC UARTs are on the MCU and the USB channels see nothing.
``mux UART USB`` on the BMC shell, or a Redfish PATCH of the mux, gives
them to the FT4232 instead, and the choice is kept across reboots. SEL1
is hogged low so that through MCUboot, which runs no mux driver, SEL0
alone chooses: the MCU with SW4 section 1 off (its pull-up), the
FT4232 with it on. Each UART is a
``wallabmc,console-uart`` node with its own log, raw TCP port and web
terminal. UART1 is the Ascalon OpenSBI/Linux console (ttyS0, 115200 8N1
in the Linux ``atlantis-evb.dts``): ``console_host``, TCP port
22 and ``/console/host``. UART0 is the console and Ymodem image loader
of the RCPU boot ROM and of HILT, the first-stage boot loader (FSBL),
at 9600 baud until the OTP "UART full speed" option is fused, after
which ``config bmc console RCPU 115200`` in the BMC shell moves the
console to that rate and keeps it: ``console_rcpu``, TCP port 23 and
``/console/rcpu``. The MCU pushes about 7 mA into a closed SW4 section;
set SW4 OFF when the BMC owns the selects.

SoC reset
=========

SYS_RSTN_3V3 (PG5) and FT4232__SYS_RSTN_3V3 (U73 ADBUS4) are diode-ORed
into Q1, which pulls the SoC RESETN low: **either input high asserts
reset**. R589 pulls PG5 high, so the SoC is held in reset whenever the MCU
is unpowered, in reset, or has not configured the pin. WallaBMC maps the
pin as ``reset-gpio-1`` with ``GPIO_ACTIVE_HIGH``. ``reset_init()`` drives
it high at BMC boot, so the SoC stays in reset until ``power on`` releases
it after the last sequence step. ``power off`` asserts it before the rails
drop, and ``reset`` pulses it for one second while the host is on. SYS_RSTN
also asserts PERST# on the x8 and x4 slots through the diodes D9 and D11
and on the x16 slot through the AND gate U100 when jumper
J81 is fitted (fit it when the SoC is a root port). The x16 PERST# shifter
U84 takes its direction from the PCIe strap: with J51 open
(strap high, root port) the SoC side drives the slot; with J51 shorted
(strap low, endpoint) the slot drives the SoC's PERSTN, J81 must be open
and the BMC cannot reset that slot. Neither strap level is
documented; root port with J51 open is inferred from the U84 direction
(strap high drives the slot) and the purpose of J81. RESETN has an internal
pull-up in the SoC.

U73 ADBUS4 has no series resistor or pull-down. It is DTR# in the
FT4232H's default UART mode and sits high unless the host actively drives
it low (a port open with DTR asserted, or an MPSSE layout with that bit
low), so a USB-C cable on J71 to an idle host can hold the SoC in reset
no matter what PG5 does. See Known issues.

Power
=====

What comes up by itself
-----------------------

ATX 12 V (J30) passes fuse F1 and the TPS259830 eFuse U54 (UVLO about
10.8 V, ILIM 18 A) to P12V ("12V Ready" LED DS3), and U50 makes P3V3 for
the MCU, PHY and the QSPI flash. Both FT4232H bridges (U42 on J39, U73 on
J71) run from their own USB VBUS, so they enumerate with or without 12 V.
The eFuse enable is reachable only from push-button B1 and the SoC-side
FT4232 U73 (BDBUS7, R816 fitted) through MOSFET Q12, so **BDBUS7 high
disables the eFuse**; the MCU-side path R814 is not populated. ATX PS_ON
is a jumper on J31. So the MCU cannot power-cycle the board or itself:
"power off" means dropping the SoC rails. The fan header J64 is fed from
P12V, and no line from it reaches the MCU: a fan has power whenever P12V
is up, with the host off too, and its speed cannot be read or set.

SoC rails controlled by the MCU
-------------------------------

Every enable has a pull-down, so all of these rails stay off until the
firmware drives them. The SoC requires only the rail order
P12V > P3V3 > P5V > VCORE_0V8 > DVDD_3V3 > DDR / PCIe, with LPDDR5
VDD1 > VDD2 > 0.9 V > VDDQ.

.. list-table::
   :header-rows: 1

   * - Step
     - Enable
     - Regulator
     - Rails
     - Power good
   * - 1
     - POWER_5V_EN (PE9)
     - U57 TPS548B28
     - P5V 10 A (USB, HDMI, DDR regulators)
     - PWR_GOOD_5V (PG6)
   * - 2
     - VCORE_0V8_EN (PE13)
     - U22 + U2 TPS546E25
     - VCORE_0V8 80 A
     - PG_PH1 (PC7)
   * - 3
     - MPM54304_EN (PE12)
     - U53 MPM54304
     - DVDD_1V8, DVDD_3V3, AVDD_1V8, AVDD_0V8
     - MPM54304_GPIO (PF10)
   * - 4
     - DDR_VDD_EN (PE15)
     - U26 TPS51488
     - VDD1 1.8 V, VDD2 1.05 V
     - PWR_GOOD_LPDDR5 (PG7)
   * - 5
     - DDR_VDD2L_EN (PB14)
     - U27 TPS746
     - DDR_VDD2L 0.9 V
     - PWR_GOOD_0V9 (PA10)
   * - 6
     - DDR_VDDQ_EN (PE14)
     - U26 TPS51488
     - VDDQ 0.5 V
     - none
   * - 7
     - PCIE_VP_EN (PE10)
     - U51 TPS628681
     - PCIE_0V8
     - none (I2C status only)
   * - 8
     - PCIE_VPH_EN (PE11)
     - U52 TPS628682
     - PCIE_1V8
     - none (I2C status only)
   * - 9
     - PWR1_GD (PG1)
     -
     - handshake to the SoC
     -
   * - 10
     - PWR2_GD (PG2)
     -
     - handshake to the SoC
     -
   * - 11
     - OTP_PWRRDY (PF2)
     -
     - handshake to the SoC
     -

Steps 3 to 8 follow the rail order above, which does not order the DDR and
PCIe groups relative to each other; DDR before PCIe is the firmware's
choice.

The SoC also constrains the handshakes: OTP_PWRRDY, PWR1_GD and
PWR2_GD must be driven low before DVDD_1V8 ramps and asserted only once
VDD/VDDIO are good (200 ns setup for PWRRDY). No inter-rail delays and
no other handshake or reset timing are specified. For power off the
board's documentation asks for the reverse order.
The VCORE enable reaches the regulators through jumper J17, whose
printed default is "2-5 short" since schematic rev 1.0: VCORE_0V8_EN
(pin 2) to CNTL (pin 5). Revisions 0.996 to 0.999 renumbered the header
column-wise but kept the older "3-4" note, which on that numbering ties
CNTL to ground and holds VCORE off; a board jumpered from that note
does not power VCORE. Check the real header.

The rails are the ``wallabmc,power-rail`` nodes in
``boards/tenstorrent/common/atlantis_wallabmc.dtsi`` (shared with the EVB) and
``boards/atlantis_slt_mcu.overlay``; ``power-on-sequence`` in the overlay's
``power_sequencer`` node lists them in the table's order; power off walks
it in reverse. ``power on`` walks the sequence forwards.
SYS_RSTN is asserted first. Each step waits for its power-good
inputs to read low (a power good that is already high before its enable
cannot be trusted), asserts the enable, waits for the inputs to read high
and then sleeps the step's settle time. PWR_GOOD_5V gates step 1, PG_PH1
step 2, MPM54304_GPIO step 3, PWR_GOOD_LPDDR5 step 4 and PWR_GOOD_0V9 step
5. PG_PH1 is the primary TPS546E25's power good and is required so that a
VCORE that never starts stops the sequence instead of letting the IO rails,
the handshakes and the reset release go ahead with no core supply; the
TPS546E25 datasheet says PG is actively pulled low while CNTL is low with
VCC present, so the low reading before the enable is a valid check. PG_PH2
is not used: the TPS546E25 datasheet does not say what the
secondary device's PG pin does in a stacked pair (see Known issues). If the
LED DS2 clamp makes PC7 read low while VCORE is fine, step 2 fails with
``VCORE_0V8_EN: PG_PH1 not good after 1000 ms`` and backs out; VCORE is up
for that second, long enough to measure PC7. The fix is to remove or buffer
DS2; until then replace ``power-good`` on ``vcore_0v8`` with a
``settle-ms`` in
``boards/tenstorrent/common/atlantis_wallabmc.dtsi``, which leaves VCORE
ungated. Steps 6 to 11 have no power-good input. Every wait
allows 1 s (``power-good-timeout-ms``, polled each millisecond). A rail's
timeout, settle time and off delay can each be at most 65535 ms (65.5 s);
a larger devicetree value is a build error. The settle
times are 1 ms after VDDQ and 5 ms after each PCIe rail, nothing elsewhere;
they cover the soft-start of regulators with no power-good input, are the
firmware's choice and are not yet verified on hardware. After step 11 the
sequencer releases SYS_RSTN, marks the host on and logs ``System Power State
changed to: ON``; each step also logs ``<ENABLE> on`` at debug level, where
``<ENABLE>`` is the enable's DTS label.

A step that times out logs ``<ENABLE>: <PG> still good after 1000 ms`` or
``<ENABLE>: <PG> not good after 1000 ms``, then ``Power on failed at
<ENABLE>, powering off``: every enable is driven inactive in reverse
``power-on-sequence`` order as for ``power off``, SYS_RSTN stays asserted
and the error is returned to the shell or Redfish. ``power off`` asserts
SYS_RSTN and walks ``power-on-sequence`` in reverse. Steps 11 to 2
drop with no delay; step 1 has ``off-delay-ms`` 100, so P5V stays up for 100
ms after the SoC regulator enables have dropped. The TPS51488 is powered
from P5V and needs it while it shuts down: it drops VDD2 as soon as
DDR_VDD_EN goes low and holds VDD1 for 30 to 60 ms before discharging it
(TPS51488 datasheet). Power off therefore takes about 100 ms. Among the SoC
rails the order is by enable only and is not timed; the real collapse order
is set by the regulators and the load. ``power on`` with the host already on
and ``power off`` with it already off do nothing and log ``System Power
State already: ON`` (or ``OFF``) instead of ``changed to``. Power cycle is
off, 2 s, on. The shell, Redfish and the boot-time auto power-on (``config
host auto_poweron``) take one host power lock without waiting: a second
operation during another is refused with ``-EBUSY`` (503 from Redfish)
rather than queued. ``power force-off`` and Redfish ``ForceOff`` are the
same power off here, and ``power state`` reports the state the BMC drives.

The host power state is not persisted across BMC reboots: a BMC reset powers
the host off, and the sequence runs at boot only when auto power-on is
enabled. MCUboot's devicetree carries the rail nodes too (the sysbuild build
shares the application's bindings) but MCUboot has no code for them, so only
the gpio-hogs act and every enable stays low until the application runs.

**Thermal trip**: TJ_MAX_3V3 (PG0, ``tj_max``) is the SoC's junction
over-temperature output, listed as a ``fault`` of the ``power_sequencer``
node. It comes through U61 (see Level shifters): it floats until DVDD_1V8 is
up and reads high through the shifter's pull-up whenever the SoC does not
drive it, presumably in reset too (undocumented, see Known issues), so the
sequencer does not act on its level. After the last step, once SYS_RSTN is
released, it arms a rising-edge interrupt on PG0 and disarms it again before
``power off`` or ``reset`` asserts SYS_RSTN. Every rising edge logs
``TJ_MAX_3V3 asserted, powering off`` and runs the normal power off from a
thread of its own (the blocking workqueue can be busy with NTP for seconds):
the handshakes and the SoC enables drop within about a millisecond, P5V 100
ms later, and ``System Power State changed to: OFF`` follows. ``power on``
brings the host back. The edge is not qualified by reading the line again,
because a SoC that resets itself on a trip may stop driving the pin at once.
PG0 already high when it is armed logs ``TJ_MAX_3V3 asserted at reset
release`` and does not stop the power on, since that is what the pull-up
gives before the SoC drives the pin; an alarm already active then is not
seen until it drops and returns. The polarity is an assumption (see Known
issues). A pin-0 EXTI line is needed, so no other PA0 to PK0 interrupt can
be added while ``tj_max`` is a fault.

PMIC I2C
--------

The regulators share one I2C/PMBus bus (board net I2C4): TPS546E25 at
0x0D (PMBus), TPS628681 at 0x49, TPS628682 at 0x41, MPM54304 at 0x68.
Headers J67 (SCL) and J68 (SDA) select the master: 1-2 puts the MCU's I2C5
(STM32 ``i2c4``, PD12/PD13) on the bus, 2-3 the SoC's I2C4. The pull-ups
R179/R180 to the TPS546E25 4.4 V LDO are not fitted (the MPM54304 pins are
rated to 4 V), so in the 1-2 position the only pull-ups are the MCU-side
R204/R205 (4.7K to P3V3) and in the 2-3 position only the U67 shifter's
internal ones while DVDD_1V8 is up.

JTAG
====

Two SoC TAPs, each behind SN74CB3Q3253 muxes with the same select
encoding as the UART mux (SEL1:SEL0 00 FT4232 U73, 01 MCU, 10 header,
11 none) and a DIP switch that forces 00 when ON:

.. list-table::
   :header-rows: 1

   * - Chain
     - MCU pins (TCK/TMS/TDI/TDO/TRST)
     - Select
     - Switch
     - Header
   * - JTAG0 (RCPU)
     - PF12/PF11/PF13/PF14/PF15
     - PA5 (SEL0), PA6 (SEL1)
     - SW2
     - J40
   * - JTAG1 (Ascalon)
     - PG10/PG9/PG11/PG12/PG13
     - PA11 (SEL0), PA12 (SEL1)
     - SW3
     - J73

WallaBMC serves both chains to OpenOCD's ``remote_bitbang`` driver, one
TCP port each, counted from 7777 in the order of the
``wallabmc,jtag-gpio`` nodes in
``boards/tenstorrent/common/atlantis_wallabmc.dtsi``:

.. list-table::
   :header-rows: 1

   * - Chain
     - Node
     - TCP port
     - OpenOCD config
   * - JTAG1 (Ascalon)
     - ``jtag_ascalon``
     - 7777
     - ``boards/tenstorrent/common/openocd/ascalon-bmc.cfg``
   * - JTAG0 (RCPU)
     - ``jtag_rcpu``
     - 7778
     - ``boards/tenstorrent/common/openocd/rcpu-bmc.cfg``

The Ascalon CPU is the default chain and keeps the port the daemon has
always used. WallaBMC routes each chain's selects as a mux,
``JTAG-Ascalon`` and ``JTAG-RCPU``, ``wallabmc,mux`` nodes with the
routes ``USB`` (00), ``BMC`` (01) and ``Header`` (10), on ``USB`` by
default, so the USB path through U73 works between sessions whatever
SW2/SW3 say; ``mux JTAG-Ascalon Header`` on the BMC shell, or a Redfish
PATCH of the mux, gives the chain to J73 instead, kept across reboots.
Each daemon leaves its TCK/TMS/TDI/TDO/TRST pins as inputs until a
client connects; it then holds the mux on ``BMC``, drives TCK and TDI
low and TMS high and releases TRST, and undoes both when the client
goes away, the mux returning to its route. A chain left on ``BMC``
between sessions rests on the 4.7K pull-ups of the MCU's mux inputs,
every line high and the TAP still, and neither the FT4232 nor the
header reaches it. The ``remote_bitbang``
reset commands drive TRST;
SRST is not wired to the daemon, the host reset belongs to the
sequencer (see SoC reset). The bridge has no TRST on the Ascalon chain
(U80 1B1 carries only pull-up R694), so the USB path cannot assert it;
the BMC (01) and header J73 (10) can.
``boards/tenstorrent/common/openocd/README.md`` covers the host side.

Each switch section grounds its select line through 499R (R626/R627 for
JTAG0, R636/R637 for JTAG1) against a 4.7K pull-up (R607/R608,
R634/R635), so the MCU overrides either position with at most 6.6 mA
per line, which it does whenever WallaBMC runs; the switches decide
only through MCUboot, which drives nothing. Leave them all ON: with
both sections OFF the selects read 11, the mux outputs float into the
level shifters U64/U77 and the SoC's JTAG inputs are undefined,
whereas 00 parks the chain on the FT4232, whose pull-ups hold every
line high.

Boot mode
=========

BOOT_MODE0/1/2 and TEST_MODE come from DIP switch J42 alone:
R395-R398 (4.7K) pull them up to DVDD_1V8 and sections 1 to 4 ground
BOOT_MODE0, BOOT_MODE1, BOOT_MODE2 and TEST_MODE when ON; sections 5 to 8
are not connected. No STM32 pin reaches these nets, so the BMC cannot select
the SoC boot mode on the SLT. The EVB turns PD7/PF5/PG14, test points here,
into SOC_BTM0/1/2, which can only pull a bit low. The BOOT_MODE[2:0]
encoding is not documented here.

Boot flash and SD muxes
=======================

- **QSPI**: the 16 MiB MX25L12833F (U19) sits behind TS3A27518E U21.
  EN (PE5) is pulled up, so the flash is isolated from everyone until the
  MCU drives it low; IN1/IN2 (PE6/PE7) both low route it to the SoC, both
  high to the MCU QUADSPI. Never drive IN1 and IN2 differently (it splits
  the bus): a change of route raises EN first and lowers it last. WallaBMC
  hogs all three low so the SoC can boot from NOR as soon as it is
  released from reset, in MCUboot as well as the app, and routes the flash
  as its ``BootFlash`` mux, with the routes ``SoC`` and ``BMC`` and the
  state ``Off`` (EN high) and ``SoC`` the default and the host's route.
  The mux is held-only: the shell and Redfish show it and refuse to move
  it, since a change under a running SoC takes its flash away. The boot
  flash writer holds it on ``BMC`` for a job, and nothing else moves it.
  U19 and U21 are on P3V3 and have power whenever the board has. The
  chip select has 4.7K pull-ups to P3V3 on both sides of U21, R139 at
  U19 and R212 at the MCU. The reset pin of U19, its IO3, has R738, 10K
  to P3V3, and its write-protect pin, IO2, has no resistor.
- **SD**: slot S1 is wired straight to SoC SDIO0 (the MCU sees only its
  card detect on PA8). Slot S2 is behind U20 with the same control scheme
  (PE8 EN, PG3/PG4 IN); WallaBMC hogs them low so S2 belongs to SoC SDIO1,
  and routes U20 as its ``SD`` mux, ``SoC`` or ``BMC`` and the state
  ``Off`` like ``BootFlash``, held-only: the card writer holds it on
  ``BMC`` for a job, and nothing else moves it, since the slot has no
  power while the host is off. U20, both slots and their pull-ups are on
  DVDD_3V3 and are dead until MPM54304 is enabled, so the card-detect
  inputs read low until then.

The ``sd-slot`` node in
``boards/tenstorrent/common/atlantis_wallabmc.dtsi`` describes S2 for
the BMC's SD card writer (``sd`` shell command, ``scripts/sd-write.py``):
``sdmmc1`` in 4-bit mode at 24 MHz, the ``SD`` mux and its route to the
MCU, held for the length of a write, a probe or a hold, with U20 opened
(EN high) while IN1 and IN2 change, and card detect on PA9.
``boards/atlantis_slt_mcu.overlay`` enables it and ``sdmmc1``.

The writer takes the slot only while the host is off, when S2, U20 and
the pull-ups have no power. So the node lists the rails they need
(``power-on-sequence = <&p5v &vcore_0v8 &mpm54304>``), and for the
length of a job the writer has them brought up with SYS_RSTN asserted:
steps 1 to 3 of the table under "SoC rails controlled by the MCU", P5V,
VCORE_0V8 and the MPM54304. The DDR and PCIe rails stay off and the
handshakes low; what else P5V feeds has power meanwhile. The BMC logs
``Host rails held up to MPM54304_EN, host in reset``, reads card detect
50 ms later, and at the end of the job takes the three rails down again
(``Host rails released``). ``power state`` says off throughout; ``power
on`` is refused until the job is over, and so is ``power off``, which
would take the rail away under the card. A step that fails logs what
``power on`` logs for it and fails the job with ``slot power failed``.

A write lasts as long as its sender takes, and the rails stay up for
that time: ``sd abort`` ends such a job. A job whose card stops
answering after a transfer does not end, and its rails stay up until
the BMC is reset. A BMC that stops on a fatal error takes the held
rails down first. No document says how long the SoC may be held in this
state, not even whether one second is allowed. The rail order is kept,
and no times between rails are specified. If the node lists every rail
of the board's sequence, a job gives the SoC every rail, and the SoC is
still held in reset. ``sd hold`` takes the slot and leaves the card
alone, so that the rail, the mux lines and card detect can be measured.

The first probe or write that card detect lets through turns on the
MCU's internal pull-ups on its six SDMMC1 pins, whether a card answers
or not, and they stay on until the BMC reboots. With the host off these
pins then pull up against a mux that has no supply. A hold does not
initialise the card and leaves the pins alone.

The writer has not run on this board. ``docs/sd-slt.md`` is the
procedure that validates the path, with
``scripts/bringup/test-sd.py``: the SD card items of the bring-up
checklist below are its steps.

The ``boot-nor`` node in
``boards/tenstorrent/common/atlantis_wallabmc.dtsi`` describes U19 for
the BMC's boot flash writer (``nor`` shell command,
``scripts/nor-write.py``): the flash ``mx25l12833f`` on ``quadspi``,
single-line at 8 MHz, and the ``BootFlash`` mux and its route to the
MCU, held for the length of a write, a probe or a hold, with U21 opened
(EN high) while IN1 and IN2 change. ``boards/atlantis_slt_mcu.overlay``
enables it, ``quadspi`` and ``mx25l12833f``.

The writer takes the flash only while the host is off. U19 and U21
have power then, so a job brings up no rail. ``power state`` says off
throughout and ``power on`` is refused until the job is over;
``power off`` is not refused.

The flash driver cannot reach the flash while U21 is at the SoC, as it
is when the BMC boots. So the flash's node has
``zephyr,deferred-init``, and the first probe or write starts the
driver. Until then the QUADSPI does not drive its pins, while a hold,
or the start of that first job, already has U21 at the MCU: so the MCU
pulls the chip select, PB6, up from boot, in MCUboot as well. The MCU
also pulls the flash's data output, PF9, down: a flash that does not
answer then reads as ready and as zeroes, and its job fails where it
would otherwise stand still. ``nor hold`` takes the flash and leaves it
alone, so that the mux lines and the chip select can be measured.

A write lasts as long as its sender takes: ``nor abort`` ends such a
job. A job whose flash never reads as ready does not end, and U21 stays
at the MCU until the BMC is reset. A BMC that stops on a fatal error
during a job leaves U21 there as well. A reset gives the flash back:
the hogs set U21 in MCUboot as in the app. The board files must not
delete the ``quadspi_memory`` node of the STM32F7 devicetree, which
makes the MPU refuse access to the QUADSPI memory-mapped window:
``docs/nor.md`` has the reason under "Known issues and open questions",
with what else is open about this path.

The writer has not run on this board. ``docs/nor-slt.md`` is the
procedure that validates the path, with
``scripts/bringup/test-nor.py``: the boot flash items of the bring-up
checklist below are its steps.

I2C buses
=========

.. list-table::
   :header-rows: 1

   * - Board name
     - STM32 peripheral
     - Pins
     - Devices
   * - I2C6
     - I2C2 (``i2c2``)
     - PF1 SCL, PF0 SDA
     - TMP117 (0x49, alert PD3), M24M01 EEPROM (128 KiB at 0x56; the
       driver uses 0x57 for the upper half; write control tied low). 4.7K
       pull-ups R873/R874, fast mode.
   * - I2C2
     - I2C1 (``i2c1``)
     - PB8 SCL, PB7 SDA
     - SoC I2C2 through auto-direction shifter U67, 4.7K pull-ups both
       sides. Protocol and master undefined.
   * - I2C5
     - I2C4 (``i2c4``, disabled)
     - PD12 SCL, PD13 SDA
     - Headers J67/J68 (PMIC bus when jumpered 1-2)

Level shifters
==============

All TXS0108E/TXS0102 shifters between the SoC and the MCU have their OE
pulled to DVDD_1V8. Until MPM54304 is enabled, TJ_MAX_3V3 and
GPIO2/8/11/12_3V3 are undriven on the MCU side; firmware must ignore them
until DVDD_1V8 is up, and must not add pull-downs (they would fight the
shifters' internal pull-ups once enabled). Those pull-ups also make
TJ_MAX_3V3 read high whenever the SoC does not drive it, so the
sequencer acts only on its edges (see Power).

PWR1_GD, PWR2_GD and OTP_PWRRDY do not go through a shifter channel.
On sheet 46 the 0R links R868/R869 from PWR1_GD_1V8/PWR2_GD_1V8 into
U61's A7/A8 are marked NONE; instead R864/R865 join PWR1_GD_3V3 and
PWR2_GD_3V3 to the 1.8 V nets directly and R866/R867 take those nets
to ground. On sheet 47 the link R872 from OTP_PWRRDY into U85's A2 is
NONE in the same way, R870 joins OTP_PWRRDY_3V3 to OTP_PWRRDY and R871
takes it to ground. In revs 0.996 to 0.999 those were 15K/18K
dividers, so the SoC saw 1.8 V when the MCU drove 3.3 V and 0 V when
the pin was low or floating (MCU unpowered or in reset). Rev 1.0
(change of 2026-11-20) made R864-R867 200R and R870/R871 470R
"because the TI chip has an internal pull-up": each pair is now an
equal divider, so by the resistors alone the SoC sees about 1.65 V at
AW5 (PWR1_GD), AV5 (PWR2_GD) and BC41 (OTP_PWRRDY) while the MCU
drives 3.3 V, with 8.3 mA (200R) or 3.5 mA (470R) out of the MCU pin,
and what the SoC's own pull-up or input does to that is not drawn.
Measure it during the first power on, across R866, R867 and R871,
whose other pad is ground (the socket's contacts are not a probe
point, see below). The pins must be push-pull: open drain would never
reach a high. The shifters' B ports stay attached to the 3.3 V nets,
so once DVDD_1V8 is up their internal pull-ups lift a floating pin, to
about 1.5 V at the SoC through the 15K/18K dividers and to about
0.15 V at most through the 200R and 470R ones; the gpio-hogs keep the
three pins driven low from boot, in MCUboot and the app, and
``power_init()`` reconfigures them as push-pull outputs, still low,
until steps 9 to 11 of the sequence raise them.

**Probing the SoC side.** The SLT carries the SoC in a socket, on a
0.8 mm pitch footprint in the gerbers; the EVB solders it down. A lab
is not assumed able to probe or connect socket contacts. The 1.8 V
nets between the socket and the shifters on sheets 46 to 48 have no
test point and no series part, so with the socket empty a SoC-side
signal is reached at its shifter's pin, a TSSOP at 0.65 mm pitch:

* JTAG: U64 pins 4, 6, 5, 7 for the RCPU chain's TCK, TMS, TDI,
  TRST and U77 pins 4, 6, 5, 7 for the Ascalon chain's; TDO at U88
  pin 4 (RCPU) and pin 5 (Ascalon).
* UART: U89 pin 4 UART0_TXD, pin 6 UART0_RXD, pin 5 UART1_TXD, pin 7
  UART1_RXD. A loopback is pin 4 to 6 or pin 5 to 7.
* TJ_MAX_1V8 enters U61 at pin 7 with no resistor; GPIO11/GPIO12 are
  U61 pins 5/6 (J53 pins 3/1 on the 3.3 V side); GPIO2/GPIO8 are U67
  pins 8/9.
* PWR1_GD, PWR2_GD and OTP_PWRRDY at R866, R867 and R871 as above;
  SYS_RSTN at R533, Q1's drain (sheet 8).

``scripts/bringup/board-test.py`` names these in its steps.

Controls, connectors and test points
====================================

Everything on the board that a user can set, press, plug into or probe.
"Fitted" means a jumper is on; pin 1 of a 3-pin header is the end marked
on the silkscreen. No sheet prints a default unless one is given here.

Jumpers
-------

.. list-table::
   :header-rows: 1
   :widths: 15 25 60

   * - Ref
     - Function
     - Settings
   * - J17
     - VCORE enable source
     - 2-5: MCU (VCORE_0V8_EN, PE13) enables VCORE, the printed default.
       1-4: PMBus CONTROL enables it. 3-6: VCORE held off. The "3-4" of
       the 0.996-0.999 drawings also holds VCORE off
   * - J13
     - VCORE power goods
     - Fitted joins PG_PH1 and PG_PH2, so PC6 reads what PC7 reads and
       either regulator can hold both low
   * - J18
     - VCORE alert to J9
     - Fitted puts the primary's SMB_ALERT on J9 pin 8; no MCU path
   * - J19
     - VCORE alerts
     - Fitted joins the two regulators' SMB_ALERT lines
   * - J23
     - VCORE PMBus address strap
     - 1-2: 22.1K to AGND (0x0D, two-phase primary). 2-3: 174K to VCC
   * - J67 / J68
     - PMIC bus master (SCL / SDA)
     - 1-2: MCU I2C5 (``i2c4``). 2-3: SoC I2C4
   * - J31
     - ATX PS_ON
     - Fitted turns the ATX supply on
   * - J69
     - MCU BOOT0
     - No effect while R591 (0R) holds BOOT0 low; with R591 removed,
       fitted selects the ST system bootloader
   * - J51
     - PCIe strap
     - Open: PCIE_STRAP high (root port). Fitted: low (endpoint). Sets the
       x16 PERST# direction (see SoC reset)
   * - J80
     - PCIe strap to SoC GPIO_DATA[3]
     - Fitted applies PCIE_STRAP to the SoC pin; open leaves the GPIO free
   * - J81
     - x16 PERST# driver
     - Fitted in root port mode (J51 open); open in endpoint mode
   * - J47
     - x16 PERST# source
     - Open: SYS_RSTN only. 2-3: SYS_RSTN or SoC RST_PCIE_X16. 1-2: held
       asserted
   * - J45 / J46
     - x8 slot PERST# source
     - J45 2-3: SYS_RSTN or SoC RST_PCIE_X8. J45 1-2 with J46 2-3, or J45
       open: SYS_RSTN only. J45 1-2 with J46 1-2: held asserted
   * - J49 / J50
     - M.2 PERST# source
     - As J45 / J46, with SoC RST_PCIE_X4
   * - J32 / J36 / J35
     - CLKREQ# of the x16 slot / x8 slot / M.2
     - Fitted grounds CLKREQ#; open leaves its pull-up
   * - J33 / J34
     - WAKE# of the x16 / x8 slot
     - 2-3: high, 1-2: low, open: floating. Not routed to the SoC or MCU
   * - J76
     - PCIe lane 8-15 mux select
     - Open: x16 slot (lanes 8-15). Fitted: x8 slot. The SoC's GPIO4 also
       drives it if R719 is fitted
   * - J54 / J55 / J74 / J75
     - USB ID of U3C0 / OTG0 / U3C1 / OTG1
     - 1-2: ID low (host, by the OTG convention). 2-3: ID high (device).
       Open: floating
   * - J57 / J58
     - Boot flash mux IN1 / IN2 straps
     - 4.7K up or down; the MCU's outputs override them
   * - J79 / J56
     - SD mux IN1 / IN2 straps
     - As J57 / J58

Switches
--------

.. list-table::
   :header-rows: 1
   :widths: 15 25 60

   * - Ref
     - Function
     - Settings
   * - SW2 / SW3 / SW4
     - RCPU JTAG / Ascalon JTAG / host console mux
     - Section 1 is SEL0, 2 is SEL1; ON grounds the line. Both ON: SoC USB
       bridge (J71). 1 OFF, 2 ON: MCU. 1 ON, 2 OFF: header (J40 / J73 /
       J77-J78). Both OFF: nothing. WallaBMC drives the lines once it runs,
       as its ``JTAG-RCPU``, ``JTAG-Ascalon`` and ``UART`` muxes, so the
       switches count only until then (see Known issues)
   * - J42
     - SoC boot mode
     - Sections 1-4 ground BOOT_MODE0, BOOT_MODE1, BOOT_MODE2 and TEST_MODE
       when ON; 5-8 unused. No MCU path (see Boot mode)
   * - J44
     - SoC I2S0 inputs
     - Sections 1-5 ground I2S0_SDI0-3 and I2S0_WS when ON; 6-8 unused.
       Purpose not given on the sheet

Buttons
-------

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Ref
     - Function
   * - B1
     - Turns the 12 V eFuse off while held: everything but the USB bridges
       loses power. The SoC-side bridge (J71) can do the same, through Q12
   * - B2
     - MCU user button, PG8. Held 10 s, WallaBMC clears its settings
   * - B3
     - MCU reset

Debug and USB ports
-------------------

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Ref
     - Function
   * - J39
     - USB-C to the MCU's FT4232H: channel A MCU SWD, C MCU console (the
       third port). See Debug and console
   * - J71
     - USB-C to the SoC's FT4232H: A RCPU JTAG, B Ascalon JTAG, C UART0
       (RCPU console), D UART1 (host console), through SW2-SW4's muxes
   * - J72
     - USB-C to the CH9340K: SoC UART3
   * - J61
     - MCU SWD: 1 SWCLK, 2 SWDIO, 3 3V3, 4 GND
   * - J70
     - MCU console UART8: 1 TX, 2 RX, 3 3V3, 4 GND
   * - J40 / J73
     - RCPU / Ascalon JTAG, 5x2 1.27 mm, 3.3 V: 1 3V3, 2 TMS, 4 TCK, 6 TDO,
       8 TDI, 10 TRST, 3/5/9 GND. Live when SW2 / SW3 select the header
   * - J77 / J78
     - SoC UART0 / UART1, 3.3 V: 1 TX, 2 RX, 3 3V3, 4 GND. Live when SW4
       selects the header
   * - J9
     - VCORE PMBus: 6 GND, 7 PMB_CONTROL, 8 SMB_ALERT (with J18), 9 CLK,
       10 DATA; 1-5 unconnected. The bus is the PMIC bus
   * - J52
     - SoC I2C1, UART2, UART4 and I2S1 at 3.3 V
   * - J53
     - SoC GPIO9, GPIO11, GPIO12, GPIO13 and SPI0-SPI3 at 3.3 V

Host and power connectors
-------------------------

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Ref
     - Function
   * - J30
     - ATX 24-pin, the board's 12 V input (12 V pins only; PWR_OK unused)
   * - J43
     - DC jack, not fitted
   * - J64
     - Fan, 12 V whenever P12V is up: 1 NC, 2 P12V, 3 GND. No tach; a PC
       fan's sense and ground are swapped here
   * - J62
     - CR1220 cell for the board RTC (U13, on the SoC's I2C3) and the MCU's
       backup domain
   * - J20
     - RJ45, MCU Ethernet (WallaBMC)
   * - J1 / J2
     - RJ45, SoC GMAC0 / GMAC1
   * - J5 / J6
     - PCIe x16 slot 0 / x8 slot 1
   * - J3
     - M.2 key M, PCIe x4 (NVMe)
   * - S1 / S2
     - microSD: S1 SoC SDIO0; S2 SDIO1 or the MCU, through the SD mux
   * - J7 / J8
     - Dual USB-A: USB 2.0 OTG0 / OTG1, USB 3 U3C0 / U3C1
   * - J4
     - HDMI
   * - J41
     - MIPI DSI LCD, 40-pin FPC
   * - J37 / J38
     - CAN0 / CAN1 terminals: 1 CANL, 2 CANH. No termination fitted

Test points
-----------

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Ref
     - Function
   * - M24-M32
     - MCU spare pins, in order: PA0, PB15, PB10, PB9, PB5, PD4, PD7, PF5,
       PG14
   * - M9-M23
     - SoC timer TRIG / PWM pins
   * - M1-M4
     - SoC DDR0/1 BP_DTO / BP_ATO

LEDs
----

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Ref
     - Function
   * - DS3
     - 12 V ready
   * - DS14 / DS15
     - P3V3 / P5V up
   * - DS1 / DS2
     - VCORE PMB_CONTROL / PG_PH1
   * - DS4
     - MCU status, PG15; WallaBMC blinks it
   * - DS16
     - M.2 activity
   * - J20 LEDs
     - MCU Ethernet link and activity, from the PHY

Flash layout
============

.. list-table::
   :header-rows: 1

   * - Sectors
     - Offset
     - Size
     - Partition
   * - 0-1 (2 x 32 KB)
     - 0x00000
     - 64 KB
     - ``mcuboot``
   * - 2-3 (2 x 32 KB)
     - 0x10000
     - 64 KB
     - ``storage`` (NVS, two sectors)
   * - 4 (128 KB)
     - 0x20000
     - 128 KB
     - unallocated
   * - 5-7 (3 x 256 KB)
     - 0x40000
     - 768 KB
     - ``image-0``

The devicetree also marks a megabyte of the SoC's boot flash, U19, for a
firmware update of the BMC: ``image-1`` (768 KB) at 0xee0000 and
``image-scratch`` (256 KB) at 0xfa0000. Nothing uses them yet, and neither
where WallaBMC's part lies nor how large it is to be is settled. Nothing
protects them either: the boot flash writer takes an image for any
offset.

Known issues
============

None of these is fixed by firmware; the TJ_MAX entries need a
measurement before the DTS can be settled.

- **PG_PH1 level**: the TPS546E25 PG output is pulled up by
  R178 10K to the ~4.4 V LDO but also feeds LED DS2 through R185 1K, so
  when PG releases the node sits at the LED forward voltage plus a little,
  roughly 2 V (the LED part is unknown). That is between the
  STM32's design-guaranteed VIH of 1.8 V and its production-tested 2.3 V,
  so PC7 may read low or be noisy while VCORE is fine.
  PG_PH2 has no LED and, with J13 open, is unaffected. The sequencer
  lists ``pg_ph1`` as
  ``power-good`` on step 2 so that a VCORE that never starts stops the
  power on; a bad reading therefore fails step 2 with ``VCORE_0V8_EN:
  PG_PH1 not good after 1000 ms`` and backs the rails out. VCORE is up
  for that second, long enough to measure PC7. The fix is to buffer the
  LED or remove DS2. Until then replace ``power-good`` on
  ``vcore_0v8`` with a ``settle-ms`` in
  ``boards/tenstorrent/common/atlantis_wallabmc.dtsi``, which
  leaves VCORE ungated. With J13 fitted the secondary's power good can
  fail the step as well: open J13 before either.
- **PG_PH2 in the stacked pair**: the TPS546E25 datasheet does not say
  what the secondary device's PG pin does when two are stacked (over PMBus
  a secondary always reports power good), so ``pg_ph2`` is
  not used. If PC6 is measured to follow VCORE with J13 open, add
  it to ``power-good`` so both phases gate the step.
- **SoC held in reset by the USB bridge**: U73 ADBUS4 drives
  the reset OR directly and is DTR#, high unless the host drives it low.
  A J71 cable to a host that has not asserted DTR, or any port close,
  asserts SoC reset. The fix is a pull-down and series resistor, an
  inverted sense, or an EEPROM/host configuration that keeps ADBUS4 low.
- **Mux selects driven by the MCU**: the board's documentation has two
  views of the six select lines. It lists the control of the JTAG and
  UART muxes among the MCU's tasks. Its pin descriptions make the JTAG
  selects (PA5/PA6, PA11/PA12) inputs: the MCU is to read where SW2 and
  SW3 stand, never to drive the lines, and to drive its JTAG pins only
  while the switch selects the MCU. Of the UART selects (PD14/PD15) it
  says in one place that the MCU drives them, though not against SW4,
  and in another that it only reads them. WallaBMC reads none of the
  six lines and drives all of them whenever it runs, which puts 6.6 mA
  into a switch section that is ON wherever a line is driven high.
  Whether the firmware is to go on driving the selects is not settled.
  Until it is, the settings given under "Host console UART mux" and
  "JTAG" stand, SW4 all OFF and SW2 and SW3 all ON: with them a JTAG
  select is driven high into a closed section only while its mux is on
  ``BMC`` or ``Header``, and no UART select ever is.
- **BOOT0 recovery**: R591 0R
  straps BOOT0 low whether or not J69 is fitted, so the ST system
  bootloader needs R591 removed; SWD (FT4232 channel A or J61) remains
  the recovery path. The board's documentation gives J69 as the way into
  the system bootloader, which it cannot be while R591 is fitted. With
  R591 removed and no jumper, nothing on the board holds BOOT0 low. Ask
  hardware whether J69 should go or R591 should become a pull-down about
  ten times R590.
- **TJ_MAX polarity**: nothing documents the SoC's TJ_MAX pin.
  The sequencer assumes it is driven high while the junction is at its
  maximum temperature and low otherwise. ``TJ_MAX_3V3 asserted at reset
  release`` on every ``power on`` means the SoC had not started driving the
  pin when SYS_RSTN was released (U61's pull-up) or the alarm is
  active low; in the second case the host would be powered off when the
  alarm clears, not when it starts, and ``tj_max`` in
  ``atlantis_mcu.dtsi`` needs ``GPIO_ACTIVE_LOW``. Measure PG0 with the
  SoC running.
- **TJ_MAX while the SoC is reset behind the BMC's back**:
  when U73 ADBUS4 resets the SoC with the host on (see above), a SoC
  that stops driving TJ_MAX lets U61's pull-up raise PG0, which the
  sequencer would take as a trip. Measure PG0 with the SoC held in reset
  by DTR#; if it rises, a J71 event ends in a power off until the reset
  path is fixed.

Bring-up checklist
==================

#. Read the PHY ID at MDIO addresses 0 and 1 and fix ``reg`` on
   ``eth_phy`` if needed.
#. Confirm SW2/SW3/SW4 positions, J42 sections 1-4, the J17 jumper, J67/J68,
   and the PCIe jumpers J51/J80/J81 (no default is printed; root-port mode,
   which the SYS_RSTN step below expects, is J51 open, J80 fitted, J81
   fitted).
#. Before a fan goes on J64, find the header's ground pin with a meter,
   by continuity with the board unpowered: as drawn it is pin 3 and pin
   1 is not connected, where the usual three-pin fan plug has ground on
   pin 1 and its tachometer on pin 3. Plug a fan in only once its ground
   lead meets that pin.
#. Enable ``clk_lse`` and switch ``rtc`` to ``STM32_SRC_LSE RTC_SEL(1)``
   on a test build. If Y13 does not start, the STM32 clock driver spins
   waiting for it and neither MCUboot nor the app prints anything; raise
   ``driving-capability`` on ``clk_lse`` in that case. Make it the default
   once it boots. The RTC's clock is chosen once for as long as the
   backup domain has power: a board that has run from the LSI takes Y13
   for the RTC only after it has been without 12 V and without a cell,
   so a cell that is in J62 comes out for that. ``devmem 0x40023870``
   in the BMC's shell reads RCC_BDCR: its third hexadecimal digit from
   the right is ``1`` once the RTC runs from Y13 and ``2`` on the LSI.
#. Fit a CR1220 in J62 if the RTC should keep time, and only now: a
   cell keeps the RTC running only once its clock is Y13. On the LSI the
   RTC is not guaranteed to run while P3V3 is off, and a cell fitted
   earlier keeps it on the LSI.
#. Check the FT4232 channel A SWD path programs the MCU; J61 is the
   fallback.
#. With the BMC running, the cable out of J39 and nothing else on J70,
   look at the console's receive line at J70 pin 2 with a scope. U42
   has no supply then, while the transmit pin, PE1, idles high into it
   through 33R, and nothing pulls the line up, so it rests wherever
   U42's pin leaves it: write that level down. If the line does not
   rest, the shell takes the noise as typing: try ``bias-pull-up`` on
   ``uart8_rx_pe0`` in ``atlantis_mcu.dtsi`` and measure again, since
   the MCU's pull-up, about 40K, may not lift the line to a high level,
   2.3 V or more, against that pin. The board's documentation asks for
   this pull-up.
#. Run ``power on`` and watch the console: ``System Power State changed
   to: ON`` means all eleven steps passed; ``Power on failed at <ENABLE>,
   powering off`` names the first rail whose power good did not rise
   (``<PG> not good``) or was already high (``<PG> still good``). The
   per-step ``<ENABLE> on`` lines are at debug level.
   ``scripts/bringup/board-test.py --only power`` on the board-test build
   does this, reads the pins and the PMICs at each stage and asks for
   TJ_MAX to be driven at the SoC side (``docs/board-test.md``).
#. Watch both consoles through a ``power on``: the boot ROM and HILT
   banners on the RCPU console (TCP port 23, ``nc <bmc> 23``, or the web
   terminal) at 9600 baud, then the OpenSBI/Linux banner on the host
   console (TCP port 22). Garbage on the RCPU console means the part is
   fused for 115200: ``config bmc console RCPU 115200`` in the BMC shell.
#. With the host running, read PG0 (TJ_MAX_3V3): it must be low and
   ``power on`` must not have logged ``TJ_MAX_3V3 asserted at reset
   release``; if it did, see Known issues. If the SoC can be made to
   raise TJ_MAX, check the BMC logs ``TJ_MAX_3V3 asserted, powering off``
   followed by ``System Power State changed to: OFF``. Also read PG0 with
   the SoC held in reset through J71 (Known issues). If the host powers
   off on its own with ``TJ_MAX_3V3 asserted`` in the log and the SoC
   was not hot, drop ``fault`` from ``power_sequencer`` in
   ``boards/atlantis_slt_mcu.overlay`` until the cause is found.
#. Measure PG_PH1 at PC7 and PG_PH2 at PC6 with VCORE on and J13 open
   (fitted, it joins the two). PG_PH1 is
   required: if PC7 stays low, step 2 fails with ``VCORE_0V8_EN: PG_PH1
   not good after 1000 ms`` after holding VCORE up for 1 s, long enough
   to measure. Fix DS2, or replace ``power-good`` on ``vcore_0v8``
   with a ``settle-ms`` in
   ``boards/tenstorrent/common/atlantis_wallabmc.dtsi``, which
   leaves VCORE ungated. PG_PH2 is not read; add it to ``power-good`` if
   PC6 follows VCORE.
#. Check MPM54304_GPIO (PF10) reads low before MPM54304_EN and high
   after it. The MPM54304 datasheet says the GPIO pin in PG mode is
   pulled low while EN is low or in UVLO, so step 3 failing with
   ``MPM54304_EN: MPM54304_GPIO still good after 1000 ms`` means U53 has
   no input or the fitted MTP does not configure the GPIO pin as PG;
   ``not good`` means the rails never came up.
#. Scope SYS_RSTN_3V3 (PG5) across ``power on`` and ``power off``: it must
   stay high until OTP_PWRRDY has risen and go high again before the
   enables drop.
   With J81 fitted and J51 open the x16 slot PERST# must follow it.
#. Measure SYS_RSTN with a USB-C cable on J71 to an idle host (Known
   issues).
#. With the host on, measure the handshakes at the SoC side across
   R866 (PWR1_GD), R867 (PWR2_GD) and R871 (OTP_PWRRDY): about 1.65 V
   by the dividers, not 3.3 V (see Level shifters).
#. SD card slot S2: this item and the four after it. ``docs/sd-slt.md``
   has them as steps, with what the commands need, what they print and
   what to do when one fails; ``<bmc>`` is the BMC's address. Before
   the first job of the SD card writer, ask whether the SoC may be held
   with P5V, VCORE_0V8 and the outputs of the MPM54304 up and in
   reset, and for how long: a probe holds it so for about a second,
   and the longest job of the validation, which writes 64 MiB and reads
   it back, took 118 s on a NUCLEO-F756ZG stand-in, with its card at
   12 MHz, and has not been timed on this board.
   Check in the datasheet of U20, a TS3A27518E, that its signal pins
   may be at 3.3 V while it has no supply: after the first probe or
   write that card detect lets through, the MCU's pull-ups are on CMD,
   CLK and D0 to D3.
#. With the host off and the board validation build on the BMC, run
   ``scripts/bringup/test-sd.py -k --tty <tty> <bmc> hold``, with the
   BMC's console for ``<tty>``:
   the BMC brings up steps 1 to 3 with SYS_RSTN asserted, turns the mux
   and leaves the card alone for a minute, or with ``hold:300`` for
   five. Measure meanwhile: 3.3 V at S2, PE8 low, PG3 and PG4 high, PG5
   high, and PA9 low with a card in the slot and high without, which
   the run reports as the BMC reads it. Nothing has tried a card
   pushed into the slot while it is held: to be careful, run it once
   with a card and once without. If card detect reads the other way
   round, ``sdio1_det`` in ``atlantis_mcu.dtsi`` needs
   ``GPIO_ACTIVE_HIGH``. Before and after: PE8, PG3 and PG4 low, and
   DVDD_3V3 at 0 V.
#. With a card of 64 MiB or more in slot S2 that may be overwritten,
   run ``scripts/bringup/test-sd.py -k --tty <tty> <bmc> probe``: the BMC
   also initialises the card and reads one sector, four times, and the
   run says what to look at when that fails. Nothing is written.
   Afterwards, with the host off, measure DVDD_3V3 again: it must be
   at 0 V. If it is not, the MCU's pull-ups feed the rail through U20.
#. Run ``scripts/bringup/test-sd.py -k --tty <tty> <bmc>``: it overwrites
   the card, with data patterns and a 64 MiB image at the slot's 24
   MHz, and has the card taken out and put back. Then read the card in
   a card reader on a computer with ``scripts/bringup/test-sd.py
   --check-card /dev/sdX``, as root and with the card's device for
   ``/dev/sdX``: data lines swapped between the MCU and the slot show
   only there.
#. Write an image with ``scripts/sd-write.py``, as "Writing an SD card"
   in the README says, and have the SoC read it from slot S2: the only
   proof that the mux gives the slot back. Which J42 setting boots from
   SD, and from which slot, is not documented here.
#. Boot flash U19: this item and the four after it. ``docs/nor-slt.md``
   has them as steps, with what the commands need, what they print and
   what to do when one fails; ``<bmc>`` is the BMC's address. Before
   the first job of the boot flash writer, measure 3.3 V at pin 8 of
   U21, a TS3A27518E, with the host off: its supply is P3V3, as that
   of U19 is, and the writer takes the flash only then. With the board
   unpowered and its USB cables out, check with an ohmmeter that the
   write-protect and reset pins of U19 are not tied straight to a rail,
   at pins 9 and 10 of U21: PF7 and PF6 reach them through U21, and
   from the first probe or write on the QUADSPI drives PF7 low and PF6
   high. Have the SoC's boot images at hand: the validation erases the
   flash, and nothing reads it first.
#. With the host off and the board validation build on the BMC, reset
   the BMC and run ``scripts/bringup/test-nor.py -k --tty <tty> <bmc>
   hold``, with the BMC's console for ``<tty>``: the BMC turns the mux
   and leaves the flash alone for a minute, or with ``hold:300`` for
   five. Measure meanwhile: PE5 low, PE6 and PE7 high, and the chip
   select high at PB6 and at U19, where R212 and R139, one at each,
   hold it with the MCU's pull-up before the first probe. Before and
   after: PE5, PE6 and PE7 low.
#. Reset the BMC again and run ``scripts/bringup/test-nor.py -k --tty
   <tty> <bmc> probe``: the BMC also starts its flash driver and reads
   the ID of U19, four times, and the run says what to look at when
   that fails. The first probe after a boot is the one to watch: do
   this three times. Nothing is written.
#. Run ``scripts/bringup/test-nor.py -k --tty <tty> <bmc>``: it overwrites
   the whole flash, with zeroes, with data that differs in every page
   and with ``ff``, and leaves it blank. Then run it with ``unique``
   behind the address, take the board's power away with B1 and give it
   back, and run it with ``reread``: the flash must have kept the data.
   With ``erase`` it leaves the flash blank again.
#. Write the SoC's boot images with ``scripts/nor-write.py``, as
   "Writing the boot flash" in the README says, and have the SoC boot
   from them: the only proof that the mux gives the flash back. Which
   J42 setting boots from the flash, and where in the flash each image
   goes, is not documented here.
#. Check the identity EEPROM with ``scripts/bringup/board-test.py
   --test "I2C bus i2c2" --test EEPROM`` on the board validation
   build. ``docs/eeprom-slt.md`` is the procedure: a scan of its bus,
   a read at both of the part's addresses and, on a yes, a write of
   its last four bytes, which are left blank.

Feature work
============

#. Monitor the power-good inputs while the host is on and act on a loss
   (power off, or at least report it); today they are read only during
   ``power on``.
#. Timed power-off order if the SoC turns out to need one (none is
   specified); today the enables drop in reverse order with only the
   100 ms P5V off delay.
#. Persist the host power state across BMC reboots so the host can be
   brought back after a BMC reset, which powers it off.
#. TMP117 and EEPROM support on ``i2c2`` (board temperature, identity).
#. PMBus telemetry over ``i2c4`` when J67/J68 give the bus to the MCU.
#. RTC on the LSE crystal once Y13 is verified.
#. Report the fault inputs and the last trip in the shell and Redfish.
