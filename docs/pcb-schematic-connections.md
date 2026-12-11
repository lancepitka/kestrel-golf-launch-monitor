# kestrel control PCB: schematic connections (rev A)

MCU: STM32G431CBT6 (LQFP-48). Pin numbers from the ST pin database (embassy stm32-data); confirm against the CubeMX/KiCad footprint. Every pin used here also exists on the Nucleo-G491RE with the same alternate function, so prototype firmware carries over unchanged (LPUART1 on PA2/PA3 is also the Nucleo's ST-LINK virtual COM port).

Board: 200 x 56 mm, hangs under the bar on 8 mm M3 standoffs at bar holes C (45 x 180 mm rectangle). Top side faces the bar: parts and connectors under about 7 mm. Bottom side: LEDs and aiming plate in the centre; other parts up to about 18 mm outside the LED area. Cables to the Pi pass up through bar hole F at the bar centre.

## MCU pin map
| Pin | Signal | Function | Connects to |
|---|---|---|---|
| 1 | VBAT | | 3V3 |
| 5, 6 | PF0 / PF1 | HSE OSC_IN / OSC_OUT | 8 MHz crystal, load caps to GND (per crystal CL) |
| 7 | PG10-NRST | Reset | 100 nF to GND, SWD header, optional reset button |
| 9 | PA1 | COMP1_INP + ADC1_IN2 | STROBE_ISENSE: shunt top via 100 ohm, 1 nF to GND (Kelvin trace) |
| 10 | PA2 | LPUART1_TX (AF12) | Debug UART header |
| 11 | PA3 | LPUART1_RX (AF12) | Debug UART header |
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
| 33 | PA11 | USB_DM | USB-C D- (A7/B7) via USBLC6-2SC6 |
| 34 | PA12 | USB_DP | USB-C D+ (A6/B6) via USBLC6-2SC6 (internal pull-up, no external 1.5k) |
| 37 | PA13 | SWDIO | SWD header |
| 38 | PA14 | SWCLK | SWD header |
| 40 | PB3 | SWO | SWD header |
| 41 | PB4 | GPIO out | LASER_EN: 100 ohm to N-FET gate, 100k gate pull-down |
| 42 | PB5 | GPIO out | Status LED (green) via 1k |
| 43 | PB6 | TIM8_CH1 (AF5) | STROBE: to pulse limiter, then gate driver |
| 44 | PB7 | TIM8_BKIN (AF5), spare | Optional external fault input (test pad) |
| 45 | PB8-BOOT0 | | 10k to GND + push button to 3V3 (USB DFU from the Pi) |
| 46 | PB9 | GPIO out | Fault LED (red) via 1k |
| 23, 35, 47 | VSS | | GND |
| 24, 36, 48 | VDD | | 3V3, 100 nF each at the pin, plus 4.7 uF bulk |
| 2, 8, 12-15, 17, 18, 28, 29, 32, 39 | PC13, PA0, PA4-PA7, PB1, PB2, PB14, PB15, PA10, PA15 | Spare | Test pads or header |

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
- +5V out: J_5V_PI (2-pin, 5 A, e.g. JST VH or Micro-Fit) to the Pi 5 USB-C pigtail or 5 V header pins. Laser +5V.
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
- Join PGND to logic GND at one point near the bulk caps; keep the MCU, comparator RC and USB on logic GND.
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

## USB to the Pi (USB 2.0 device)
- USB-C receptacle, USB 2.0 only (16-pin). CC1 and CC2 each 5.1k to GND. A6+B6 to D+, A7+B7 to D-. USBLC6-2SC6 at the connector.
- VBUS from the Pi is NOT connected to the +5V rail (the board is self-powered). Leave it on a 1 uF cap or a divider to a spare pin.
- Plug into one of the Pi's USB 2.0 ports (both USB 3.0 ports are for the cameras).

## Laser
- J_LASER 2-pin: +5V and LASER_LOW. LASER_LOW = drain of AO3400A; source to GND; gate from PB4 via 100 ohm, 100k to GND.

## Debug
- SWD: 6-pin 2.54 mm header matching the Nucleo CN4 (1 VDD_TARGET, 2 SWCLK, 3 GND, 4 SWDIO, 5 NRST, 6 SWO), so the Nucleo-G491RE's ST-LINK can program it (remove the Nucleo's CN2 jumpers).
- UART: 3-pin header GND, PA2 TX, PA3 RX.
- BOOT0 button lets the Pi reflash over USB DFU (dfu-util) without the ST-LINK.
