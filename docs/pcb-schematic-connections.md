# kestrel control PCB: schematic connections (rev A)

MCU: STM32G431CBT6 (LQFP-48). Pin numbers from the ST pin database (embassy stm32-data); confirm against the CubeMX/KiCad footprint. Every pin used here also exists on the Nucleo-G491RE with the same alternate function, so prototype firmware carries over unchanged (LPUART1 on PA2/PA3 is also the Nucleo's ST-LINK virtual COM port).

Board: 200 x 56 mm, hangs under the bar on 8 mm M3 standoffs at bar holes C (45 x 180 mm rectangle). Top side faces the bar: parts and connectors under about 7 mm. Bottom side: LEDs and aiming plate in the centre; other parts up to about 18 mm outside the LED area. Cables to the Pi pass up through bar hole F at the bar centre.

## MCU pin map
| Pin | Signal | Function | Connects to |
|---|---|---|---|
| 1 | VBAT | | 3V3 |
| 5, 6 | PF0 / PF1 | HSE OSC_IN / OSC_OUT | 8 MHz crystal, load caps to GND (per crystal CL) |
| 7 | PG10-NRST | Reset | 100 nF to GND, SWD header, optional reset button. ~{MCU_RST}: 10k pull-up (R11); drain of Q2, driven from Pi GPIO17 (see Link to the Pi) |
| 9 | PA1 | COMP1_INP + ADC1_IN2 | STROBE_ISENSE: shunt top via 100 ohm, 1 nF to GND (Kelvin trace) |
| 10 | PA2 | USART2_TX (AF7) or LPUART1_TX (AF12) | Proposed: STM_TX, 1k series to the Pi's RXD (J2 pin 10); 3-pin bench header |
| 11 | PA3 | USART2_RX (AF7) or LPUART1_RX (AF12) | Proposed: STM_RX, 1k series from the Pi's TXD (J2 pin 8); 3-pin bench header |
| 16 | PB0 | ADC1_IN15 | VIN_SENSE: 24 V via 100k / 10k, 100 nF |
| 19 | VSSA | | GND |
| 20 | VREF+ | | VDDA, 1 uF + 100 nF |
| 21 | VDDA | | 3V3 via ferrite bead, 1 uF + 100 nF |
| 22 | PB10 | TIM2_CH3 (AF1) input capture | CAM1_EXP (camera 1 Line3, ExposureActive) |
| 25 | PB11 | TIM2_CH4 (AF1) input capture | CAM2_EXP (camera 2 Line3) |
| 26 | PB12 | ADC1_IN11 | V5_SENSE: 5 V via 10k / 10k, 100 nF |
| 27 | PB13 | GPIO in | BUCK_PG (LM61460 PG), 100k pull-up to 3V3 |
| 30 | PA8 | TIM1_CH1 (AF6) | CAM1_TRIG, 100 ohm series to camera 1 Line2 |
| 31 | PA9 | TIM1_CH2 (AF6) | CAM2_TRIG, 100 ohm series to camera 2 Line2 |
| 37 | PA13 | SWDIO | SWD header |
| 38 | PA14 | SWCLK | SWD header |
| 40 | PB3 | SWO | SWD header |
| 41 | PB4 | GPIO out | LASER_EN: 100 ohm to N-FET gate, 100k gate pull-down |
| 42 | PB5 | GPIO out | Status LED (green) via 1k |
| 43 | PB6 | TIM8_CH1 (AF5) | STROBE: to pulse limiter, then gate driver |
| 44 | PB7 | TIM8_BKIN (AF5), spare | Optional external fault input (test pad) |
| 45 | PB8-BOOT0 | | 10k to GND + push button to 3V3. MCU_BOOT0: 1k from Pi GPIO27 (see Link to the Pi) |
| 46 | PB9 | GPIO out | Fault LED (red) via 1k |
| 23, 35, 47 | VSS | | GND |
| 24, 36, 48 | VDD | | 3V3, 100 nF each at the pin, plus 4.7 uF bulk |
| 28 | PB14 | GPIO out | MCU_EVENT: 1k series to Pi GPIO22 (see Link to the Pi) |
| 2, 8, 12-15, 17, 18, 29, 32-34, 39 | PC13, PA0, PA4-PA7, PB1, PB2, PB15, PA10, PA11, PA12, PA15 | Spare | Test pads or header. PA11/PA12 were USB until 2026-12-15. Proposed: 10k from PA10 to 3V3 (see Debug) |

Internal (no pins): TIM1 TRGO -> TIM8 trigger (double flash, one-pulse mode, RCR = 1). TIM2 reset from TIM1 so exposure captures are relative to the trigger edge. COMP1 INM = internal DAC3_CH1 threshold (about 0.33 V = 6.5 A on the 0.05 ohm shunt). COMP1 output -> TIM8 break (BKCMP1E): hardware LED shutdown in tens of ns.

## Power
- 24 V comes from a Mean Well GST90A24-P1M (5.5 x 2.5 mm plug, centre positive) into a Switchcraft 712AFMS panel-mount jack on enclosure end panel A, then an 18 AWG pigtail to the board.
- J_24V (2-pin locking, about 7 A, e.g. JST VH) -> 5 A slow-blow SMD fuse -> reverse-polarity protection: P-MOSFET (-40 V or more, low Rds(on); gate via 47k to GND with a 12-15 V zener gate-source clamp) or a 5 A 60 V Schottky in SMC (B560C or SS56) -> +24V rail.
- +24V: SMBJ26A TVS to GND (after the reverse-polarity part); about 1000 uF low-ESR bulk plus 4 x 10 uF 50 V X7R ceramics along the LED anode bus (see Strobe).
- 5 V buck, TI LM61460AANRJRR (confirm pin numbers in the datasheet):
  - VIN (both pins): +24V, 2 x 10 uF 50 V X7R + 100 nF right at the pins.
  - SW: 6.8 uH shielded inductor, at least 8 A saturation (e.g. Bourns SRP1265A-6R8M), to +5V.
  - CBOOT: 100 nF to SW. VCC: 1 uF to AGND. BIAS: +5V.
  - FB: divider +5V - 100k - FB - 24.3k - AGND (5.1 V with the 1.0 V reference).
  - RT: resistor to AGND for about 400 kHz (from the datasheet table). SYNC/MODE: AGND (auto mode).
  - EN: divider from +24V (about 100k over 7.5k) so it starts above about 18 V.
  - PG: to PB13 with 100k pull-up to 3V3.
  - Output: 4 x 22 uF 10 V X7R. AGND joins PGND at one point under the IC.
- +5V out: to the Pi 5 through the 40-pin header J2, pins 2 and 4, as the schematic has it on 2026-12-15 (see Link to the Pi; this was a 2-pin J_5V_PI to a USB-C pigtail or the header pins). The Pi and both cameras take 3 A or more through those two pins. Laser +5V.
- 3V3: AP2112K-3.3 from +5V, 1 uF in and out. Feeds MCU, VDDA (via ferrite), pull-ups.
- 12 V gate supply: 78L12 (SOT-89) from +24V, 330 nF in, 100 nF out; 10 uF + 100 nF at the gate driver VDD.

## Strobe (rev A, detailed)
Operating point: about 0.85-0.9 A per string (TSHG6200 is characterized at 1 A / 100 us: VF 2.3 V typ, 2300 mW/sr typ), 5 strings = about 4.4 A, 20 us pulses, two per frame, about 2% duty (about 18 mA average per LED, well under its 100 mA continuous rating). Brightness is set by pulse width, not current.

Signal chain:
- PB6 (TIM8_CH1) -> C1 10 nF C0G 50 V (series) -> node STROBE_IN -> U2 TC4427A pin 2 (INA).
- STROBE_IN: R1 22k to GND; D1 1N4148W cathode on STROBE_IN, anode to GND. Pulse limiter: a stuck-high pin turns the LEDs off within about 70 us.
- U2 TC4427A (SOIC-8): pin 6 VDD = +12V_GATE with 10 uF + 100 nF at the pin; pin 3 GND = PGND; pin 4 INB = GND; pin 5 OUTB not connected; pin 7 OUTA -> R2 10 ohm -> Q1 gate. R3 10k gate to source.
- +12V_GATE: U3 78L12 (SOT-89) from +24V, 330 nF in, 100 nF out.
- Q1 IRLR2905 (55 V, logic level, DPAK). Drain = DRAIN node; source = SHUNT_TOP.
- R_S 0.05 ohm 2512 (1 W or more) from SHUNT_TOP to PGND. Kelvin traces from both shunt pads: SHUNT_TOP -> 100 ohm -> PA1, 1 nF from PA1 to the shunt's PGND pad.
- COMP1 trip about 0.33 V (6.5 A) from internal DAC3; use the comparator blanking from TIM8 if the turn-on edge false-trips.

LED array (35 x TSHG6200, through-hole, inserted from the underside through the aiming plate):
- 5 strings, each: +24V -> 7 LEDs in series (anode toward +24V) -> 8.2 ohm 1 W 2512 -> DRAIN.
- Group each string within one aim angle: strings 1-2 centre (0 deg), strings 3-4 downrange (7 deg), string 5 uprange (7-8 deg). Optional: 7.5 ohm on string 5 to brighten the dimmer uprange end.

Energy storage on +24V (after the reverse-polarity diode and TVS):
- About 1000 uF low-ESR aluminium or polymer, 50 V preferred (35 V minimum), on the underside close to the LED anodes and Q1 source return.
- 4 x 10 uF 50 V X7R ceramics spread along the LED anode feed.
- Each flash takes about 90 uC: about 0.1 V droop on 1000 uF.

Layout:
- Smallest loop: bulk caps + -> LED anodes -> resistors -> DRAIN -> Q1 -> shunt -> bulk caps -. Use a solid PGND pour on the layer next to the LED layer.
- Join PGND to logic GND at one point near the bulk caps; keep the MCU, comparator RC and the UART to the Pi on logic GND.
- Optional DNP footprint: RC snubber DRAIN to PGND (for example 100 ohm + 1 nF) in case turn-off ringing shows on the scope.
- Test points: STROBE_IN, GATE, DRAIN, SHUNT_TOP, +12V_GATE.

## Camera I/O (Hirose HR25 8-pin, open-ended right-angle cable)
Per camera, a 3-pin JST-PH (or similar under 7 mm) on the board:
| Board pin | Signal | Camera Hirose pin |
|---|---|---|
| 1 | GND | 2 (GPIO GND) |
| 2 | CAMx_TRIG (100 ohm from PA8 / PA9) | 5 (Line2, input) |
| 3 | CAMx_EXP (2.2k pull-up to 3V3, 100 ohm to PB10 / PB11) | 6 (Line3, open-drain output) |
- Pins 1, 3, 4, 7, 8 (Line0, power in, Line1) unused: insulate.
- ESD diode array on TRIG and EXP lines at the connector.
- Camera settings: Line2 LineMode = Input, TriggerMode = On, TriggerSource = Line2, TriggerActivation = RisingEdge. Line3 LineMode = Output, LineSource = ExposureActive.
- Connect GND before driving Line2 (manual).

## Link to the Pi (40-pin header J2)
Decided 2026-12-15: the board talks to the Pi over a UART on the Pi's 40-pin header, not over USB. The USB-C receptacle, its CC resistors and the USBLC6-2SC6 are gone, and PA11/PA12 are spare.

Changed 2026-12-21: a 16-pin ribbon to the Pi's header pins 1 to 16, and an event line added. As drawn in the schematic on 2026-12-21 (net labels `PI_TX_MCU_RX`, `PI_RX_MCU_TX`, `~{MCU_RST}`, `MCU_BOOT0`, `MCU_EVENT`):

| Pi pin | Pi signal | Board net | Connects to |
|---|---|---|---|
| 1 | 3V3 out | not connected | Two regulators must not share a rail |
| 2, 4 | 5V in | +5V | The Pi's supply |
| 6, 9, 14 | GND | GND | |
| 8 | GPIO14, TXD0 | PI_TX_MCU_RX | 1k series to PA3 |
| 10 | GPIO15, RXD0 | PI_RX_MCU_TX | 1k series from PA2 |
| 11 | GPIO17 | (gate of Q2) | 100 ohm (R12) to the gate of Q2, AO3400A; 10k gate to GND (R16); drain = ~{MCU_RST}, source = GND |
| 13 | GPIO27 | MCU_BOOT0 | 1k to PB8-BOOT0 (the 10k to GND stays) |
| 15 | GPIO22 | MCU_EVENT | 1k series from PB14 |

- PA2/PA3 because the chip's built-in bootloader listens there as USART2, so the Pi can reflash the board over the same two wires. Its other UARTs are USART1 on PA9/PA10 (PA9 is CAM2_TRIG) and USART3 on PC10/PC11 (not on the LQFP-48). Verify in ST's AN2606, current revision.
- MCU_BOOT0 high plus a high pulse on GPIO17 (Q2 on, ~{MCU_RST} low) starts the bootloader whatever the firmware is doing. Q2 only pulls NRST down, so it never fights the STM32's own resets; while the Pi is booting and GPIO17 is not driven, R16 keeps Q2 off and the board runs.
- Pi side (checked on a Pi 5, 2026-12-21; `tools/pi-setup`): `dtparam=uart0=on` gives `/dev/ttyAMA0`. `gpio=17=op,dl`, `gpio=27=op,dl` and `gpio=22=ip,pd` in config.txt set the lines from power-up.

## Laser
- J_LASER 2-pin: +5V and LASER_LOW. LASER_LOW = drain of AO3400A; source to GND; gate from PB4 via 100 ohm, 100k to GND.

## Debug
- SWD: 6-pin 2.54 mm header matching the Nucleo CN4 (1 VDD_TARGET, 2 SWCLK, 3 GND, 4 SWDIO, 5 NRST, 6 SWO), so the Nucleo-G491RE's ST-LINK can program it (remove the Nucleo's CN2 jumpers).
- UART: 3-pin header GND, PA2 TX, PA3 RX, on the MCU side of the 1k resistors. These are the nets of the link to the Pi, so the header is for a USB-serial cable on the bench when no Pi is fitted. Debug text goes out on SWO.
- BOOT0 (the button, or PI_BOOT0) with a reset starts the chip's built-in bootloader, and the board is reflashed through it over the same UART (USART2 on PA2/PA3, 8 data bits, even parity; ST AN3155) without the ST-LINK.
- Proposed: 10k from PA10 to 3V3. PA10 is the bootloader's USART1 receive pin, and AN2606 asks that the receive pins of the interfaces not in use be held at a known level when the bootloader starts (check the current revision).
