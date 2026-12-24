# kestrel control PCB: schematic connections

As drawn in `PCB/Controller/LaunchMonitorController.kicad_sch` on 2026-12-22 (128 symbols). Reference designators are the schematic's on that day. Check this file against the schematic whenever either changes. The netlist was read with `kicad-cli`, and ERC showed only off-grid wire ends.

MCU: STM32G431CBT6 (LQFP-48). Every pin used here also exists on the Nucleo-G491RE with the same alternate function, so prototype firmware carries over. Exceptions: on the Nucleo, PA5 drives the user LED (LD2), and PA2/PA3 are the ST-LINK's virtual COM port.

Board: layout in progress (2026-12-23). It plugs onto the Pi's 40-pin header with a 2 x 20 SMD socket, J2 (FH-00289), and has four M2.5 mounting holes (H1 to H4, 2.7 mm). Outline and placement (2026-12-22): 100.2 x 57.2 mm over the Pi and 35.2 mm past its SD-card end, with a Ø22 hole over the Active Cooler's fan; see section 6 of the project notes. Routed (2026-12-23). The IR LEDs are on separate boards, `PCB/LEDStrips` (see Strobe).

## MCU pin map
| Pin | Signal | Function | Connects to |
|---|---|---|---|
| 1 | VBAT | | +3V3 |
| 5, 6 | PF0 / PF1 | HSE OSC_IN / OSC_OUT | Y1, 8 MHz (X32258MOB4SI), with C1 and C2, 15 pF, to GND. The crystal wants 12 pF; 15 pF each side gives about 12.5 pF with ST's 10 pF estimate for pin and board (checked 2026-12-23) |
| 7 | PG10-NRST | Reset | ~{MCU_RST}: R2 10k pull-up, C21 100 nF to GND, D8 TVS, J5 pin 12, drain of Q1 (driven from Pi GPIO17) |
| 8 | PA0 | TIM2_CH1 (AF1) input capture | CAMERA_1_FB: R35 2.2k pull-up to 3V3; R38 100 ohm to J9 pin 2 |
| 9 | PA1 | TIM2_CH2 (AF1) input capture | CAMERA_2_FB: R36 2.2k pull-up; R40 100 ohm to J10 pin 2 |
| 10 | PA2 | USART2_TX (AF7) | PI_RX_MCU_TX: R17 1k to Pi GPIO15 (J2 pin 10) |
| 11 | PA3 | USART2_RX (AF7) | PI_TX_MCU_RX: R16 1k from Pi GPIO14 (J2 pin 8) |
| 13 | PA5 | GPIO in | 5V_PGOOD: the buck's PGOOD (open drain), R10 10k pull-up to 3V3 |
| 19 | VSSA | | GND |
| 20, 21 | VREF+, VDDA | | +3V3 directly (no ferrite bead) |
| 22 | PB10 | USART3_TX (AF7) | MCU_DBG_TX: R41 0 ohm to J5 pin 14; R43 (0 ohm, not fitted) to J5 pin 13 |
| 25 | PB11 | USART3_RX (AF7) | MCU_DBG_RX: R42 0 ohm to J5 pin 13; R44 (0 ohm, not fitted) to J5 pin 14 |
| 28 | PB14 | GPIO out | MCU_EVENT: R19 1k to Pi GPIO22 (J2 pin 15) |
| 30 | PA8 | TIM1_CH1 (AF6) | CAMERA_1_TRIG: R37 100 ohm to J9 pin 1 |
| 31 | PA9 | TIM1_CH2 (AF6) | CAMERA_2_TRIG: R39 100 ohm to J10 pin 1 |
| 32 | PA10 | (bootloader's USART1 RX) | R9 10k pull-up to 3V3, so the ROM bootloader sees it idle (AN2606) |
| 37 | PA13 | SWDIO | J5 pin 4, D6 TVS |
| 38 | PA14 | SWCLK | J5 pin 6, D7 TVS |
| 39 | PA15 | GPIO out | Status LED D1 (white): +3V3, R8 220 ohm, D1, PA15. Low = on |
| 43 | PB6 | TIM8_CH1 (AF5) | LED_DRIVER: U5 TC4427A IN_A, R30 10k to GND |
| 45 | PB8-BOOT0 | | MCU_BOOT0: R1 10k to GND; R20 1k from Pi GPIO27 (J2 pin 13) |
| 23, 35, 47 | VSS | | GND |
| 24, 36, 48 | VDD | | +3V3 |
| 17 | PB1 | Analog: COMP1_INP and ADC1_IN12 | LED_CURR_MEAS: R46 1k from the top of the shunt R45 (net Q7-S), C40 100 pF to GND at the pin (see Strobe) |
| 2-4, 12, 14-16, 18, 26, 27, 29, 33, 34, 40-42, 44, 46 | PC13-PC15, PA4, PA6, PA7, PB0, PB2, PB12, PB13, PB15, PA11, PA12, PB3-PB5, PB7, PB9 | Spare | No-connect flags. PB3 is SWO, not wired to J5 pin 8 |

Decoupling on +3V3: C3 1 uF, C4, C8, C9 and C12 100 nF, C14 4.7 uF, C16 1 uF, C18 10 nF. Place one at each supply pin, including VDDA and VREF+.

Internal (no pins): TIM1 TRGO -> TIM8 trigger (double flash, one-pulse mode, RCR = 1). TIM2 reset from TIM1 TRGO, so the exposure captures are relative to the trigger edge. COMP1 (PB1 against DAC3 channel 1) -> TIM8 break. TIM8 CH4 -> TRGO2 -> ADC1 injected conversion of IN12 mid-flash.

## Power
- 24 V from a Mean Well GST90A24-P1M (5.5 x 2.5 mm plug, centre positive) into a Switchcraft 712AFMS panel jack on enclosure end panel A, then an 18 AWG pigtail to J1.
- J1 (2-pin 5.08 mm screw terminal, WJ500V-5.08-2P): pin 1 +, pin 2 GND -> F1 0452005.MRL (Littelfuse NANO2, 5 A slow-blow, 125 V, 2410; LCSC C66503) -> D4 SS56 Schottky (reverse polarity) -> +24V.
- +24V: D3 SMBJ26A TVS to GND (after D4). Bulk: C28-C33, 6 x 220 uF 50 V radial (ECR1HBK221MLL100012), 1320 uF in all; 10 uF 50 V X7R 1210 ceramics C5, C13, C34-C39; 100 nF C6, C10.
- 5 V buck, U2 TI LM61460AANRJRR (LCSC C2864505):
  - VIN1, VIN2: +24V.
  - EN/SYNC: R3 133k from +24V, R4 10k to GND. Starts at about 18.1 V (1.263 V rising threshold).
  - RT: R5 33.2k, 400 kHz (TI's table: 0.36-0.44 MHz).
  - FB: R6 100k from +5V, R7 24.3k to GND: 5.12 V with the 1.0 V reference.
  - CBOOT/RBOOT: C7 100 nF to SW. VCC: C11 1 uF. BIAS: +5V.
  - SW: L1 6.8 uH, SMMS1350-6R8M (LCSC C149517). Its footprint is `L_Sunlord_MWSA1206S-8R2`: its pads (3.25 x 5.5 mm, 8.0 mm apart) fit the SMMS1350 land pattern (3.3 x 5.0 mm, 8.0 mm apart; checked 2026-12-23).
  - Output: C15, C17, C19, C20, 4 x 47 uF 10 V X5R 1206.
  - PGOOD: to PA5, R10 10k to 3V3.
- +5V feeds the Pi (J2 pins 2 and 4), the laser (J4 pin 1), the 3.3 V regulator, and, through R27 if fitted, the LED strips. The Pi and both cameras take 3 A or more through the two header pins.
- +3V3: U3 AP2112K-3.3 from +5V, EN tied to VIN; C22 1 uF in, C24 1 uF out.
- +12V (gate driver): U4 AS78L12 (SOT-89) from +24V; C23 330 nF in; C25 100 nF, C26 1 uF, C27 100 nF on +12V.
- There is no voltage monitoring on the ADC on this revision; the buck's PGOOD is the only supply signal the MCU sees.

## Strobe
No pulse limiter. A current shunt was added later on 2026-12-22: COMP1 trips TIM8's break at 7.5 A, and the ADC reads every flash (10.5 in the project notes). With the firmware's limits, R30 and F1, that is what protects the LEDs.

Signal chain:
- PB6 (TIM8_CH1) -> U5 TC4427A (SOIC-8, TC4427AEOA713) pin 2 IN_A. R30 10k from IN_A to GND holds it low while PB6 floats: in reset, in the ROM bootloader, with no firmware, and while the Pi holds the board in reset.
- U5: pin 6 VDD = +12V; pin 3 GND; pin 4 IN_B = GND; pin 5 OUT_B, pins 1 and 8 not connected. Pin 7 OUT_A -> R33 10 ohm -> Q7 gate; R34 10k gate to GND.
- Q7 IRLR2905 (55 V, logic level, DPAK): source to the shunt (net Q7-S); drain to pin 2 of J6, J7 and J8.
- R45 0.05 ohm 2512 (JER2512F2R050, LCSC C49164908; check that it is 50 mOhm): pin 2 Q7's source (net Q7-S), pin 1 GND. About 0.17 V at a 3.4 A flash (estimate); the 7.5 A trip is 0.375 V.
- R46 1k 0603: from R45's top (net Q7-S) to PB1 (net LED_CURR_MEAS). With C40 it filters at about 0.1 us, and it limits the current into PB1 if the shunt's top rings or Q7 fails short to the 24 V side.
- C40 100 pF 0603 C0G (CL10C101JB8NNNC): LED_CURR_MEAS to GND, on PB1's side of R46.
- Layout (2026-12-22): R45 beside Q7's source; R46 and C40 at PB1 (U1 pin 17). Take the trace to R46 from R45's pad, not from the ground pour (Kelvin).
- J6, J7, J8 (JST-XH 2-pin, S2B-XH-A-1, horizontal): pin 1 +24V, pin 2 the LED return (Q7 drain). One per LED board.

LED boards (`PCB/LEDStrips`, three of them):
- Each: J1 (JST-XH 2-pin), two strings of 7 ams OSRAM SFH 4554 (LCSC C2900380; 860 nm peak, 5 mm; TSHG6200 until 2026-12-24), each string +24V -> 7 LEDs (anode toward +24V) -> 8.2 ohm 1 W 2512 (FRC2512F8R20TS) -> pin 2. Two M2.5 mounting holes, 2.7 mm.
- Three boards: 6 strings, 42 LEDs (the notes had 5 strings, 35 LEDs, until 2026-12-22).
- At about 0.56 A per string (estimate from the typical curve), about 3.4 A in all. Each 20 us flash takes about 68 uC: about 0.05 V droop on 1320 uF.
- Held on by a fault, a string would carry the same current continuously: about 2.6 W or more in each 1 W resistor, and far over the LEDs' 100 mA continuous rating. That is why R30 matters, and why the firmware should stop TIM8's output while the debugger halts the core (DBGMCU).

Layout:
- Smallest loop: bulk caps + -> J6-J8 -> LEDs -> resistors -> Q7 drain -> Q7 source -> R45 -> bulk caps -. A solid ground pour under it. R45's ground end goes to the bulk caps' ground, and PB1's trace runs from its other pad, away from the loop.
- Join the strobe's return to logic GND at one point near the bulk caps; keep the MCU and the UART to the Pi on logic GND.

## Camera I/O (Hirose HR25 8-pin, open-ended right-angle cable)
Per camera, a 3-pin 5.08 mm screw terminal (WJ500V-5.08-03P-14-00A): J9 for camera 1, J10 for camera 2.

| Board pin | Signal | Camera Hirose pin |
|---|---|---|
| 1 | CAMERA_x_TRIG (100 ohm from PA8 / PA9) | 5 (Line2, input) |
| 2 | CAMERA_x_FB (100 ohm to PA0 / PA1, 2.2k pull-up to 3V3) | 6 (Line3, open-drain output) |
| 3 | GND | 2 (GPIO GND) |

- The board's pin order changed on 2026-12-22: GND moved from pin 1 to pin 3. Wire the cables to this table.
- GBLC05C TVS diodes at the connectors: D11 (J9 pin 1), D13 (J9 pin 2), D12 (J10 pin 1), D14 (J10 pin 2).
- Hirose pins 1, 3, 4, 7, 8 (Line0, power in, Line1) unused: insulate. Check the wire colours on VA's HR25 cable datasheet.
- Camera settings: Line2 LineMode = Input, TriggerMode = On, TriggerSource = Line2, TriggerActivation = RisingEdge. Line3 LineMode = Output, LineSource = ExposureActive.
- Connect GND before driving Line2 (manual).

## Link to the Pi (40-pin socket J2)
Decided 2026-12-15: a UART on the Pi's 40-pin header, not USB. Changed 2026-12-22: the board plugs onto the whole header with a 2 x 20 socket (it was a 16-pin ribbon on pins 1 to 16 from 2026-12-21), and the Pi itself drives the laser and the red and green LED strips.

| Pi pin | Pi signal | Board net | Connects to |
|---|---|---|---|
| 1, 17 | 3V3 out | not connected | Two regulators must not share a rail |
| 2, 4 | 5V in | +5V | The Pi's supply |
| 6, 9, 14, 20, 25, 30, 34, 39 | GND | GND | |
| 8 | GPIO14, TXD0 | PI_TX_MCU_RX | R16 1k to PA3 |
| 10 | GPIO15, RXD0 | PI_RX_MCU_TX | R17 1k from PA2 |
| 11 | GPIO17 | (gate of Q1) | R18 100 ohm to the gate of Q1, AO3422; R13 10k gate to GND; drain = ~{MCU_RST}, source = GND |
| 13 | GPIO27 | MCU_BOOT0 | R20 1k to PB8-BOOT0 (R1 10k to GND stays) |
| 15 | GPIO22 | MCU_EVENT | R19 1k from PB14 |
| 32 | GPIO12, PWM0 channel 0 | LED_RED | R23 100 ohm to Q4 (R24 10k), the red strip; R11 100 ohm to Q2 (R12 10k), red LED D2 |
| 33 | GPIO13, PWM0 channel 1 | LED_GREEN | R26 100 ohm to Q5 (R28 10k), the green strip; R22 100 ohm to Q3 (R21 10k), green LED D5 |
| 40 | GPIO21 | LASER | R31 100 ohm to Q6 (R32 10k), the laser |

- The other header pins are not connected.
- PA2/PA3 because the chip's built-in bootloader listens there as USART2, so the Pi can reflash the board over the same two wires. Its other UARTs are USART1 on PA9/PA10 (PA9 is CAMERA_2_TRIG; PA10 is pulled up by R9) and USART3 on PC10/PC11 (not on the LQFP-48). Verify in ST's AN2606, current revision.
- MCU_BOOT0 high plus a high pulse on GPIO17 (Q1 on, ~{MCU_RST} low) starts the bootloader whatever the firmware is doing. Q1 only pulls NRST down, so it never fights the STM32's own resets; while the Pi is booting, R13 keeps Q1 off and the board runs.
- Pi side (`tools/pi-setup`, checked on a Pi 5 on 2026-12-22): `dtparam=uart0=on` gives `/dev/ttyAMA0`. `gpio=17=op,dl`, `gpio=27=op,dl`, `gpio=22=ip,pd`, `gpio=12=op,dl`, `gpio=13=op,dl` and `gpio=21=op,dl` set the lines from power-up, and `dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4` gives GPIO12/13 to the hardware PWM.

## Laser and LED strips (driven by the Pi)
- Laser, J4 (2-pin 5.08 mm screw terminal): pin 1 +5V, pin 2 drain of Q6 (AO3422, source to GND). GPIO21 high = on.
- LED strips, J3 (3-pin 5.08 mm screw terminal): pin 1 the strips' supply, pin 2 red (drain of Q4), pin 3 green (drain of Q5). Q4 and Q5 are AO3422 (55 V; about 0.18 W each at 1 A with a 3.3 V gate), low-side.
- The strips' supply: +24V through R29 (0 ohm, fitted). R27 (+5V) and R25 (+3V3) are unfitted 0 ohm alternatives: fit only one of the three.
- D2 (red, 0603) and D5 (green, 0805) on the board follow the strips, from +3V3 through R14 and R15, 220 ohm, switched by Q2 and Q3.

## Debug
- J5: 2 x 7 1.27 mm header (STDC14, for an STLINK-V3). Pin 3 +3V3 (target voltage), 4 SWDIO, 6 SWCLK, 5, 7 and 11 GND, 12 NRST, 13 PB11 (MCU RX) through R42, 14 PB10 (MCU TX) through R41. Pins 1, 2, 8 (SWO), 9 and 10 are not connected.
- R43 and R44 (unfitted) swap pins 13 and 14, if the probe's naming turns out the other way round.
- D6, D7, D8, D10 and D9: GBLC05C TVS diodes on SWDIO, SWCLK, NRST, J5 pin 13 and J5 pin 14.
- J5 has no value or part number in the schematic yet.
- No BOOT0 button and no separate UART header: BOOT0 and the reset come from the Pi (or SWD), and the Pi's link is on PA2/PA3 only.

## Other parts
- H1 to H4: M2.5 mounting holes, 2.7 mm.
- Every part's `MANUFACTURER` field is empty; JLCPCB goes by the LCSC number.
