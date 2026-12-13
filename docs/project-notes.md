# kestrel — DIY overhead golf launch monitor: project notes

Last updated: 2026-12-12.
Purpose of this file: a single, current summary of the design so a person or an AI agent can pick up the work. It states what is **decided**, what is **open**, and what still needs **verifying**. Where this file and an older note disagree, this file wins.

Companion sources (claude.ai project "Golf Sim Launch Monitor"):
- BOM: spreadsheet "Launch Monitor BOM", tab **BOM V2** (https://claude.ai/artifact/3grcrot2rBXmdEHugwGrqh). Core total about $2,460 CAD; optional extras $1,265.
- Project docs: `pcb-schematic-connections.md`, `daheng-camera-findings.md`, `camera-mounting-plate-v2.md`, `enclosure-v1.md` (describes Enclosure V2), `calibration-board.md`, `brand-perch.md` (now kestrel).
- Vendor docs (not to be redistributed): Daheng MERCURY2 USB3 Vision manual V2.0.21, MER2-160-227U3M datasheet, Mercury2 frame rate calculator V2.06, VA Imaging Docker guide. Kept in Lance's `H:\My Drive\GolfSimBuild`; VA customer downloads page also has the MER2 STEP model and HR25 cable datasheets.

---

## 1. Goals and requirements
- Ball data (speed, launch angle, direction, spin rate and axis) and club data (speed, path, face where possible) for a golf simulator: **OpenGolfSim first** (decided 2026-12-12), GSPro later as a second output.
- Works for right- and left-handed golfers, so the unit is overhead on the ceiling, not beside the ball.
- Impact replay from the strobed frames (a dedicated slow-motion camera is a possible later add-on, e.g. a Pi camera on a second Pi).
- Room depth is limited. Lance is building everything himself, with the STM32 on a custom JLCPCB board.
- Plans to open source it on GitHub (see section 13).

## 2. System architecture (V2, decided)
```
Ceiling unit ("kestrel")                                  Floor
┌──────────────────────────────────────────┐
│ 2 x Daheng MER2-160-227U3M (USB3) ──► Raspberry Pi 5 ──Ethernet──► Golf sim PC
│        ▲ Line2 trigger │ Line3 exposure    ▲ USB 2.0              (analysis service
│        └──── STM32G431 control PCB ────────┘                       + OpenGolfSim / GSPro output)
│              strobe (35 IR LEDs), laser, 24 V → 5 V buck
└──────────────────────────────────────────┘ ◄── 24 V Mean Well brick
```
- **Pi 5 (overhead):** captures both cameras continuously into a RAM ring buffer, detects impact, picks about 20–40 frames per camera around impact, crops 128 x 128 px patches around ball and club, and sends about 1.3 MB per shot over gigabit Ethernet (about 10 ms).
- **Golf sim PC:** runs a small analysis service: sub-pixel ball and marker centroids, stereo 3D solve, speed and launch angles, spin from marker rotation, club path. Sends the shot to the golf simulator on the same machine over TCP: OpenGolfSim's Developer API first (10.15), GSPro Open Connect later (10.10). Target: impact-to-ball-in-the-simulator well under 0.5 s.
- Define a versioned message format between Pi and PC so either side can be updated independently.
- **STM32:** frame clock and camera triggers, double-flash strobe, hardware LED protection, laser, voltage monitoring, USB link to the Pi.
- Superseded ideas: three-camera V1; running capture on the desktop PC over 10 m fibre USB3; Minisforum MS-01 SE overhead; separate PCIe USB card.

## 3. Cameras and optics (decided)
- **Camera:** Daheng MER2-160-227U3M x2 (Sony IMX273 mono, 1440 x 1080, 3.45 µm pixels, global shutter, USB3 Micro-B with M2 screw locks; locking cable required). $372 CAD each from VA Imaging (quoted). Powered over USB, 1.70 W each.
- **Frame rate:** frame period = (rows + 42) x 3.925 µs. At a 1440 x 480 strip: about **488 fps**, about 337 MB/s per camera; the limit is sensor readout, not USB. Width doesn't change fps. The 249U3M-HS is only about 10% faster and needs about 370 MB/s, so stay with the 227.
- **Exposure:** standard mode, minimum 20 µs. Trigger-to-exposure delay 12.85 µs plus up to 3.9 µs jitter (one row).
- **Lens:** VA-LCM-5MP-16MM-F1.4-015 (16 mm, 2/3", 5 MP, C-mount, M30.5 filter thread, under 0.1% distortion), $162 CAD each. Run at f/2 (sharp from about 2.35 to 3.15 m). Focus under the 850 nm strobe with the filter on, then lock the screws. Low ceiling (lens-to-ball under about 2.6 m): use VA-LCM-5MP-12MM-F1.4-015 instead.
- **Filter (decided 2026-12-12):** VA Imaging **BP830** bandpass (VA-LFT-BP830), 780–880 nm, about 80% transmission across the band, **M30.5 x 0.5 front thread**, $53 CAD each. Passes the 850 nm LED light and blocks visible light and IR above 880 nm (daylight, halogen). Rejected: VA's dual-bandpass DB850 (also passes 400–651 nm visible light); MidOpt BP850 and Edmund 760 nm longpass were earlier candidates. Test: room lights on, strobe off, filtered frame should be near black.
- **Cables:** right-angle locking USB3 (VA-CABLE-USB3-xxm-90D, 0.5 m) and right-angle Hirose HR25 8-pin I/O, open end (VA-CABLE-IO-HR25-8p-OE-xm-90D, 0.5 m). **Verify** with VA: the 90° exit direction (cables should head to the bar centre) and plug height (assumed 15–20 mm above the camera back).
- **SDK:** Galaxy Linux ARM SDK 2.4.2507 (ARMv8, includes Python gxipy). Fallbacks: VA's Docker/Ubuntu container, or Aravis. Not yet confirmed on a Pi 5 by VA; a third party measured about 190 fps single / 130 fps each dual on a weaker ARM board.

## 4. Geometry and mounting (decided)
- Cameras **300 mm apart** across the target line, parallel (strip offset about ±258 rows per camera). Height precision about 0.5 mm per 0.1 px of disparity.
- Lens about 2.7 m above the ball (adjust lens choice for the real ceiling).
- Camera line **450 mm downrange** of the ball spot; unit pitched **6°** (downrange edge up) so the cameras look back toward the golfer. View on the mat about −265 to +583 mm relative to the ball, centred about +166 mm.
- **Camera bar:** 6061-T6 flat bar 3 x 3/8 in, 400 mm long. Holes per "Camera Bar V3.pdf" (A camera spigots Ø28.6 at Y ±150; B camera brackets; C PCB standoffs at X −15/+30, Y ±90; D laser clamp; F Ø12 cable hole at centre; G M8 slots; H Pi M2.5 holes; E M4 tapped edge holes for the enclosure; V alignment notches).
- **Camera brackets:** unequal angle 40 x 25 x 3, into the camera's side M3 holes about 26 mm up. **Verify** hole positions on the MER2 STEP model before drilling.
- **Mount:** PrimeCables MT-803-BK projector ceiling mount ($36.95; yaw 360°, tilt and swivel ±25°, 15 kg). Mount plate 6 x 1/4 in 6061, 180 mm long, on 4 x 60 mm M8 spacers with M8 x 80 bolts. Tilt hinge across the target line, shortest drop, blue threadlocker on every joint, steel safety cable to a joist. Check driver follow-through clearance.
- **Laser:** green 520 nm cross-line, Class 2, under the bar at X −30, about 9° from vertical (3° more than the bar) so the cross lands on the ball spot.

## 5. Strobe and lighting (decided)
- **LEDs:** 35 x Vishay TSHG6200 (850 nm, 5 mm, ±10°), 5 strings of 7, through-hole, clustered at the centre of the PCB.
- **Aiming plate:** 3D-printed PETG, about 8 mm thick, 5 mm below the PCB; angled holes set the aim relative to the PCB. Strings 1–2 straight down (0°), strings 3–4 bent 7° downrange, string 5 bent 7–8° uprange. The 6° mount tilt is already accounted for. LED legs aligned across the target line. Decided 2026-12-09: **PCB stays 200 x 56 mm**; spreading LEDs across the line would not widen coverage. If the ends of the view are dim on the first camera test, reprint the plate with the end groups at 9–10°.
- **IR window:** 3 mm IR-pass acrylic, colour 3143 (passes above about 750 nm), 54 x 74 mm, glued inside the bottom panel. Lenses look through open holes, not the window.
- **Double flash:** two 20 µs flashes per frame, 1.2 ms apart, inside a 1.3 ms exposure. Gaps alternate 1.2 / 0.85 ms (effective sampling about 1 ms, unambiguous spin). About 2% LED duty. TIM1 sets the frame period and triggers; TIM8 one-pulse mode with RCR = 1 makes the two flashes. Slow shots (chips, putts) can fall back to one flash per frame.
- **Current:** about 0.85–0.9 A per string, about 4.4 A total. TSHG6200 is characterized at 1 A / 100 µs; don't exceed about 1 A without checking the datasheet's pulse-current graph (Fig. 3) at 20 µs, 2% duty. Brightness is set by pulse width.
- Eye safety: don't look into the array up close; check it with a camera.

## 6. Control PCB (in layout now)
Full netlist and layout rules: project doc `pcb-schematic-connections.md`. Summary:
- **Board:** 200 x 56 mm, 8 mm M3 standoffs under the bar (holes C). Top side faces the bar: parts and connectors under about 7 mm. Underside: LEDs and aiming plate in the centre; tall parts (inductor, bulk caps) up to about 18 mm outside the LED area.
- **MCU:** STM32G431CBT6 (LQFP-48). Chosen over F-series for its on-chip comparators, DACs and op-amps wired to the timer break input (hardware LED shutdown), low cost, single 3.3 V supply and LCSC/JLCPCB stock. Prototype firmware on the Nucleo-G491RE uses the same pins.
- **Key pins:** PA8/PA9 camera triggers (TIM1 CH1/CH2, 100 Ω series); PB10/PB11 exposure feedback (TIM2 CH3/CH4 input capture, 2.2k pull-ups); PB6 strobe (TIM8 CH1); PA1 LED current sense (COMP1 + ADC); PA11/PA12 USB; PB4 laser; PB0/PB12 24 V and 5 V sense; PB13 buck power-good; PA2/PA3 debug UART; PB5/PB9 status/fault LEDs; PB8 BOOT0 button; SWD on PA13/PA14/PB3.
- **Strobe driver:** PB6 → 10 nF C0G series cap → TC4427A (12 V from a 78L12); 22k + 1N4148W at the input form a pulse limiter (stuck-high pin still shuts off within about 70 µs). TC4427A → 10 Ω → IRLR2905 (55 V DPAK) gate, 10k gate-source. Each string: +24 V → 7 LEDs → 8.2 Ω 1 W 2512 → drain. Source → 0.05 Ω 2512 shunt → power ground, Kelvin-sensed to PA1. COMP1 vs internal DAC3 at about 0.33 V (6.5 A) trips TIM8 break.
- **Energy storage:** about 1000 µF low-ESR (50 V preferred) on the underside near the LEDs, plus 4 x 10 µF 50 V X7R (1210) on the top side along the LED anode bus, each with vias straight to the power-ground pour (one per string group, one near Q1/shunt).
- **Power input:** 2-pin JST VH → 5 A slow-blow fuse → reverse-polarity protection → SMBJ26A TVS → bulk caps → 24 V rail. Reverse protection is **either** a P-MOSFET (−40 V+, 12–15 V gate zener clamp; lowest loss) **or** a 5 A 60 V Schottky in SMC (B560C or SS56; about 0.5 V drop, 0.6 W). TVS goes after the reverse-protection part. No zener on the rail.
- **5 V buck:** TI LM61460AANRJRR (LCSC C2864505), 6.8 µH ≥8 A shielded inductor, about 400 kHz, FB 100k/24.3k (5.1 V), EN divider so it starts above about 18 V, PG to PB13. Feeds the Pi 5, cameras (via the Pi's USB), STM32 and laser: about 3–3.5 A typical, 4.5 A worst case. Replaced the Pololu D42V55F5 module.
- **3.3 V:** AP2112K-3.3 from 5 V. **12 V gate supply:** 78L12 from 24 V.
- **Camera I/O connectors:** one 3-pin JST-PH per camera: pin 1 GND → Hirose 2; pin 2 trigger → Hirose 5 (Line2); pin 3 exposure feedback → Hirose 6 (Line3, open drain). Insulate Hirose pins 1, 3, 4, 7, 8. ESD array (e.g. TPD2E2U06) at each connector. Check wire colours on VA's HR25 cable datasheet.
- **USB to the Pi:** USB-C receptacle, USB 2.0 only, CC1/CC2 5.1k to GND, USBLC6-2SC6. VBUS not connected to the 5 V rail. Plugs into a Pi USB 2.0 port.
- **Laser:** AO3400A low-side switch from PB4.
- **Debug:** 6-pin SWD header in Nucleo CN4 pinout (program with the Nucleo's ST-LINK), 3-pin UART header, BOOT0 button for USB DFU from the Pi.
- **Layout:** smallest possible strobe loop; power ground and logic ground joined at one point near the bulk caps; optional DNP RC snubber on the drain; test points STROBE_IN, GATE, DRAIN, SHUNT_TOP, +12V.

## 7. Power (decided)
- **Supply:** Mean Well **GST90A24-P1M** (24 V, 3.75 A, 90 W, fanless, certified). Plug 5.5 x 2.5 mm, centre positive. (The -P1J has a 2.1 mm pin and would need a different jack.) The HOUHUI 200 W unit was rejected (fan, no certification).
- **Jack:** Switchcraft **712AFMS** (2.5 mm pin, 5 A, 48 V), panel-mounted in enclosure end panel A (Ø11.1 hole, M11 x 1 nut), 18 AWG pigtail to the PCB's JST VH. Check polarity with a meter before first power-up.
- Average load about 25–30 W; strobe peaks come from the board's bulk caps.
- **Pi 5 settings:** `usb_max_current_enable=1` in `/boot/firmware/config.txt`; `PSU_MAX_CURRENT=5000` via `sudo rpi-eeprom-config --edit`. Feed the Pi with short 18–20 AWG wires. Check `vcgencmd get_throttled` and `dmesg` if a camera ever disconnects.

## 8. Enclosure (Enclosure V2, slim; decided)
- 440 x 82.6 x 101 mm box of **3 mm black acrylic**, laser-cut and engraved by a local shop; black-oxide button-head screws. Side panels screw into the bar's long edges (M4); all other joints use 1/2 x 1/2 x 1/8 in 6061 angle tapped M3.
- Top: two halves with open slots that slide past the mount spacers. Bottom: removable (8 screws), Ø46 lens holes, 46 x 66 mm IR opening at X +4 with the window glued inside, Ø14 laser hole. Lenses and hoods protrude about 19 mm below.
- End panel A: 24 V jack (Ø11.1 at 38.3, 63) and Ethernet grommet (Ø16 at 38.3, 84); top vent row removed. End panel B: 4 vent rows.
- Logo engraved on the golfer-facing side panel, 120 x 45 mm, centred at (220, 66.5), ENGRAVE layer; fill-engrave the outside face (frosted grey on black).
- Files: "Enclosure V2 drawing.pdf", "Enclosure V2 panels.dxf".

## 9. Calibration (decided)
- **Board:** OpenCV ChArUco, 16 x 8 squares of 40 mm, 30 mm markers, DICT_5X5_100, 640 x 320 mm. Print as a toner engineering print (36 x 24 in) at 100%, glue to 6 mm MDF, measure 10 squares (should be 400.0 mm) and record the real value. Files: "ChArUco Calibration Board 640x320.pdf", "Print Shop Spec - Calibration Board.pdf".
- **Steps:** (1) lens calibration full-frame, about 20 captures per camera, board tilted 20–40° and raised 20–40 cm, target reprojection error under 0.3 px; (2) stereo calibration, about 15 simultaneous captures; (3) room frame: board flat on the mat on the laser line, subtract board thickness; (4) shift the principal point by each camera's strip offset in strip mode; (5) static check: ball centre reads 21.35 mm above the mat. Redo step 3 if the unit is bumped; redo 1–2 only if a lens or camera is touched.
- **Dynamic checks:** spin rig (brushless motor + laser tachometer), launch ramp with angle gauge, marked balls.

## 10. Software specification (for agents building the software)

Status as of 2026-12-12: no software written yet and no hardware reported built; the first hardware milestone is the single-camera test (section 11). Until hardware exists, build against synthetic data and recorded sessions. Numbers marked **(verify)** are calculated or assumed and must be confirmed on hardware.

### 10.1 Agent working rules
- This file is the source of truth. If code needs a hardware fact that isn't here, mark it as an assumption in code and in the PR, don't invent it.
- Never commit Daheng/VA material (SDK, manuals, datasheets, STEP model). Install the Galaxy SDK from VA's downloads; reference it, don't vendor it.
- Keep every tunable (timings, thresholds, ROIs, offsets) in config files, not constants.
- Language split: Python + OpenCV/NumPy/SciPy for vision and calibration; C (STM32 HAL/LL) for firmware; Go and/or Next.js are a good fit for a later settings/replay UI.
- Every component must run against recorded or synthetic data without hardware, so tests run in CI.

### 10.2 Repository layout (adopted 2026-12-12)
```
kestrel/
  firmware/        STM32G431CB (dev: NUCLEO-G491RE), STM32CubeIDE/CMake, HAL+LL, C
  capture/         Raspberry Pi 5 capture daemon (Python 3 + gxipy first; C/C++ or Rust only if Python can't hold 2 x 488 fps)
  analysis/        Golf-sim-PC service (Windows): shot analysis + simulator outputs (OpenGolfSim, GSPro) (Python)
  calibration/     Camera model, ChArUco capture and solve tools
  protocol/        Versioned message schemas shared by all components (Pi<->STM32, Pi<->PC, calibration file, shot result)
  sim/             Simulated rig: shot model, renderer, cameras, controller, stand-in golf simulator
  tools/           Fake-shot sender, shot-bundle viewer, accuracy sweeps
  config/          TOML settings for each component
  tests/           End-to-end tests that span components
  PCB/  mechanical/  docs/   KiCad project, drawings, these notes
```
- Python: one **uv** workspace at the repo root (`pyproject.toml`, `uv.lock`), one package per folder, imported as `kestrel.protocol`, `kestrel.capture`, and so on. Python 3.11 or newer. `uv sync` installs everything for development; on the Pi, `uv sync --package kestrel-capture` installs only the capture daemon.
- Libraries: NumPy, OpenCV (headless build), SciPy, msgspec (message types, JSON, TOML config, JSON Schema), pyserial; pytest and ruff for development.
- Every hardware boundary has an interface with a real backend and a simulated one, selected in config, so the capture daemon and analysis service run unchanged against the simulated rig in `sim/`.

### 10.3 Coordinate frames and units
- **Room frame:** origin at the ball's rest point on the mat (the laser cross). +X downrange along the target line, +Y to the left when facing the target, +Z up. Right-handed. Millimetres, seconds, degrees internally.
- **Unit frame:** origin midway between the cameras on the bar; +X downrange, +Y across (along the bar). Bar pitched about 6° (downrange edge up). The calibration solves the real transform; don't hard-code the nominal geometry except as an initial guess.
- **Image frame:** each camera's full sensor is 1440 x 1080. The capture strip is 1440 x 480. Image columns (u) run along the target line; rows (v) run across it. The 300 mm stereo baseline is along the rows, so after rectification the epipolar lines are along v (vertical), not horizontal. Store all pixel coordinates in **full-sensor coordinates** (add the strip OffsetY) so the calibration applies directly.
- **Nominal scale (verify):** 16 mm lens at about 2.7 m: about 0.58 mm/px. Strip covers about 838 mm along the line x 280 mm across. A ball (42.67 mm) is about 73 px across. Nominal strip OffsetY: about 42 for one camera and about 558 for the other (strip centres at sensor rows about 282 and 798, i.e. ±258 rows from centre); which camera gets which depends on mounting, so it comes from calibration. OffsetY must respect the camera's increment step (check the node's Inc).

### 10.4 Timing model (STM32 is the master clock)
- Frame period: **2.050 ms (about 488 fps)** at 480 rows. Must never be shorter than the camera's minimum for the strip height: (rows + 42) x 3.925 µs = 2.049 ms at 480 rows.
- Camera exposure: **1300 µs** (ExposureTime), triggered on the rising edge of Line2. Exposure starts 12.85 µs after the edge plus up to 3.9 µs jitter.
- Flashes, relative to the trigger edge: flash 1 at **+20 µs**, flash 2 at **+1220 µs**, each **20 µs** wide (both inside the 16.75–1312 µs exposure window). Gaps alternate 1.200 / 0.850 ms.
- Modes (tunable; verify with real shots):
  - **Double flash** (driver, woods, irons): as above.
  - **Single flash** (wedges, chips): one 20 µs flash per frame. Below about 36 m/s (80 mph) ball speed the two images in one frame overlap (43 mm in 1.2 ms), so single flash is cleaner; frame-to-frame motion is still more than a ball diameter above about 21 m/s.
  - **Putting:** single flash, optionally 120–200 fps, process every 5th–10th frame.
    - *As built (2026-12-12), simulated putts only:* one flash at the full frame rate (the lower rate is not used, so impact detection is the same code in every mode); the ball is followed for up to 600 ms or until it has left both views; every 8th frame after impact goes into the bundle (16.4 ms apart; `[putt]` in `config/capture.toml`). The capture unit switches to it when the simulator reports a putter (PT, PUTTER, PUTT).
  - The mode is chosen from the club the golf simulator reports (OpenGolfSim `player` event, `club`; GSPro message 201, `Club`), with a manual override.
- Firmware safety limits (never exceed, whatever the Pi asks): flash width ≤ 50 µs, ≤ 2 flashes per frame, frame period ≥ 2.0 ms at 480 rows, flashes only inside the exposure window. Hardware also limits (RC pulse limiter about 70 µs; COMP1 at 6.5 A trips TIM8 break).
- Frame matching: frame N on both cameras = trigger N. The STM32 counts triggers; each camera reports FrameID and a nanosecond timestamp. Start the trigger train only after both cameras are armed in trigger mode; detect drops from FrameID gaps and from the STM32's exposure-feedback captures.

### 10.5 STM32 firmware (firmware/)
- Target STM32G431CBT6 (LQFP-48); develop on NUCLEO-G491RE with the same pin functions (Nucleo-64 Arduino header: PA8 = D7, PA9 = D8, PB10 = D6, PB6 = D10, PA1 = A1 — verify against the Nucleo user manual). Clock: 8 MHz HSE → PLL → 170 MHz SYSCLK; USB 48 MHz from PLLQ (or HSI48 + CRS).
- **TIM1** (frame clock): 10 MHz tick (PSC = 16), ARR = 20 500 − 1 for 2.050 ms. CH1 → PA8 (camera 1 trigger), CH2 → PA9 (camera 2 trigger), PWM pulse about 10 µs, rising edge at the period start. TRGO = update event.
- **TIM8** (strobe): slave reset/trigger mode from TIM1 TRGO (ITR), one-pulse mode, RCR = 1 for two pulses (or a single pulse in single-flash mode). CH1 → PB6. Break input from COMP1 (BKCMP1E); output goes low on break; latch a fault and report it.
- **COMP1 + DAC3:** INP = PA1 (shunt via RC), INM = DAC3_CH1 at about 0.33 V (6.5 A on 0.05 Ω). Optional blanking from TIM8 if the turn-on edge false-trips.
- **TIM2** (32-bit, 170 MHz): reset by TIM1 TRGO; input capture CH3 = PB10 (camera 1 Line3 ExposureActive), CH4 = PB11 (camera 2). Gives each camera's trigger-to-exposure delay every frame.
- **ADC1:** PA1 strobe current (sample during the flash, triggered from TIM8), PB0 24 V (100k/10k divider), PB12 5 V (10k/10k). PB13 = buck power-good input.
- **GPIO:** PB4 laser enable, PB5 status LED, PB9 fault LED.
- **Host link:** USB CDC-ACM on PA11/PA12 (native USB; DFU bootloader via BOOT0 for updates). OPEN: BOM row 8 lists a CH340C UART bridge instead; if that is chosen, use a USART on free pins (not PA9, which is a trigger). Build the command layer so the transport is swappable.
- **Protocol (Pi ↔ STM32):** binary frames, COBS-encoded, 0x00 delimiter, CRC-16 per frame, 1-byte message type, little-endian fields, protocol version in PING reply. Commands: PING, GET_STATUS, SET_TIMING {period_us, flash1_us, flash2_us, width_us, mode}, ARM/START/STOP triggers (with start frame counter = 0), LASER {on/off}, CLEAR_FAULT. Telemetry: per-frame or batched records {frame_counter, cam1_exposure_delay_ticks, cam2_exposure_delay_ticks, strobe_peak_adc}, periodic STATUS {vin_mV, v5_mV, pg, fault_flags, temperature}. Faults: COMP trip, undervoltage, exposure feedback missing, timing request rejected.
- **Byte layout (decided 2026-12-12):** packet = COBS(type | payload | CRC) + 0x00; the CRC is **CRC-16/CCITT-FALSE** (poly 0x1021, init 0xFFFF), little-endian, over type and payload. Message type codes and field layouts are in `protocol/README.md`; the Python reference codec is `protocol/src/kestrel/protocol/controller.py`. `protocol/vectors/controller-v1.json` holds golden packets that the firmware's tests must decode and re-encode identically.
- **Behaviour the Pi software relies on (2026-12-12; proposed, carry into the firmware or change both).** The simulated board (`sim/src/kestrel/sim/controller.py`) behaves this way and the capture daemon is tested against it:
  - States: IDLE → ARMED → RUNNING, plus FAULT. SET_TIMING and ARM are accepted only in IDLE, START only when ARMED; anything else is answered ACK BAD_STATE. STOP is always accepted and returns to IDLE.
  - START zeroes the frame counter. The first trigger fires one frame period later. Both cameras must already be waiting in trigger mode, because the Pi numbers the first frame it receives after START as frame 0 (10.7).
  - A SET_TIMING outside the safety limits is answered ACK INVALID, sets the "timing request rejected" flag and leaves the previous timing in force. The flag is reported in STATUS but does not put the board in FAULT.
  - Telemetry records are sent in batches of 8 frames, and whatever is left over when the triggers stop. A camera that gave no exposure feedback for a frame is reported with delay 0xFFFF and sets the "exposure feedback missing" flag (also not latched).
  - A COMP1 trip latches FAULT: the strobe stays dark, the camera triggers keep running, and every command except PING, GET_STATUS, LASER, STOP and CLEAR_FAULT is answered ACK FAULT. CLEAR_FAULT stops the triggers and returns to IDLE, so the Pi must arm and start again deliberately.
  - Unknown command types are answered ACK UNKNOWN; a known command with the wrong payload length, ACK INVALID. A packet with a bad CRC or bad COBS framing gets no reply.
  - **Gap:** SET_TIMING carries no exposure time, so the firmware cannot enforce "flashes only inside the exposure window" as 10.4 asks. Section 15 has the open item.

### 10.6 Camera configuration (Daheng gxipy / GenICam node names — verify exact names in the SDK)
- PixelFormat Mono8; Width 1440; Height 480; OffsetX 0; OffsetY per camera (from calibration); ExposureAuto Off; ExposureTime 1300; GainAuto Off, Gain tuned once; BlackLevel fixed; AcquisitionFrameRateMode Off (frame rate comes from the triggers).
- TriggerMode On; TriggerSource Line2; TriggerActivation RisingEdge; LineSelector Line2 → LineMode Input; LineSelector Line3 → LineMode Output, LineSource ExposureActive.
- DeviceLinkThroughputLimit: leave at max unless both cameras drop frames on the Pi (range 35–400 MB/s).
- Calibration capture uses full frame 1440 x 1080 at low rate (free-run or slow triggers).
- **As built (2026-12-12), never run against a camera** (`capture/backends/galaxy.py`, `--backend galaxy`): written from Daheng's "Python Interface Development User Manual" V1.0.12 (2025-09-02) and tested against a stand-in for gxipy.
  - That manual says the attribute style (`cam.Width.set(...)`) is no longer extended and recommends access by name: `cam.get_remote_device_feature_control().get_int_feature("Width").set(...)`, `get_enum_feature("PixelFormat").set("Mono8")`. The backend uses the by-name style throughout.
  - Features set, in this order: PixelFormat Mono8; OffsetX 0; OffsetY 0; Width; Height; OffsetY (from the calibration file; the offset is cleared first because a camera refuses a size that does not fit below its offset); ExposureAuto Off; ExposureTime; GainAuto Off; Gain; AcquisitionFrameRateMode Off; then TriggerSelector FrameStart, TriggerMode On, TriggerSource Line2, TriggerActivation RisingEdge, Line2 as Input, Line3 as Output with LineSource ExposureActive. The value strings are the GenICam names; the manual lists the features but not every value string, so **these are the names to verify first**.
  - Stream: 64 acquisition buffers, StreamBufferHandlingMode OldestFirst, frames read with `data_stream[0].get_image(timeout)` (milliseconds; None on timeout). A frame whose status is not SUCCESS is thrown away and counted. StreamLostFrameCount is logged when the camera is closed.
  - The timestamp's unit is not in the manual. The backend scales by TimestampTickFrequency if the camera has it and otherwise assumes nanoseconds. The daemon's frame numbering depends on it (10.7).
  - Slow triggers for stills are 50 fps with one flash (`[grab]` in `config/capture.toml`): `kestrel-grab` takes the calibration captures (full sensor) and the stills for the ball check (strips), averaging 4 frames.

### 10.7 Pi capture daemon (capture/)
- OS: 64-bit Raspberry Pi OS. Boot settings: `usb_max_current_enable=1` (config.txt), `PSU_MAX_CURRENT=5000` (EEPROM), `usbcore.usbfs_memory_mb=1000` (cmdline.txt), CPU governor performance. Cameras on the two USB 3.0 ports (separate controllers); STM32 on a USB 2.0 port.
- One acquisition thread per camera; zero-copy into a preallocated RAM ring buffer per camera: about 1–2 s (each frame 1440 x 480 = 691 kB; 2 s at 488 fps ≈ 675 MB per camera). Record FrameID, camera timestamp, host receive time.
- **Ready state:** a ball sits at rest in the ball ROI (around the laser cross, position from calibration). Report LaunchMonitorBallDetected/IsReady to the PC.
- **Impact detection:** watch a small ROI around the resting ball on one camera at full rate (cheap differencing against a reference). On departure, keep frames from about 30 ms before to about 60 ms after (tunable), both cameras.
- **Shot bundle:** for each kept frame and camera, crop patches around the ball and club (start with 128 x 128 px; ball about 73 px). Track the ball roughly to place crops. Also send a short downsampled clip for the impact replay. About 1.3 MB per shot for patches.
- **Background crop (decided 2026-12-12):** each bundle also carries, per camera, one crop of the region the ball crops cover as it looked just before the shot (average of a few pre-shot frames from the ring buffer, same flash mode). The analysis subtracts it. Without it the mat's texture pulls the ball fits off (10.9). About 0.2 MB per camera.
- Send to the PC over TCP; keep a copy of the last N raw shots on the Pi only in RAM (SD card wear).
- Putting: lower rate, larger time window, every 5th–10th frame.
- Performance gate: zero dropped frames on both cameras at 488 fps for 10 minutes while idle-detecting; fall back to C/C++ or Rust for the acquisition loop if Python can't hold it.
- **As built (2026-12-12), against the simulated cameras and control board only.** Module list and commands are in `capture/README.md`; every threshold is in `config/capture.toml`.
  - *Hardware behind interfaces.* The daemon talks to a `FrameSource` per camera and a byte link to the control board. `sim/` provides both today (`--backend sim`); the gxipy backend is written but has not met a camera (10.6). The control board client is the real one: it is tested over pyserial against the simulated board on a TCP port.
  - *Frame numbering.* The triggers are always started from stopped (STOP, wait for frames to stop arriving, clear the buffers, SET_TIMING, ARM, START), so each camera's first frame is trigger 0. After that the frame number advances by the camera timestamp difference in frame periods, which handles both a frame lost on the way to the host (FrameID gap) and a trigger the camera ignored (no gap). The board's exposure feedback is the cross-check: if a frame carries the number of a trigger the board says that camera never exposed, the numbering has slipped and the daemon restarts the triggers. **To verify on hardware:** the first frame after START is always trigger 0, and camera timestamps are steady to well under one frame period.
  - *Ring buffers.* One per camera, indexed by trigger number, 1 s deep by default (about 340 MB per camera). One copy per frame from the camera's buffer into the ring; whether gxipy allows true zero-copy is not known yet.
  - *Ready.* Both cameras must see a bright disc of ball size within 60 mm of the calibrated rest point, unmoved for 250 ms. The brightness threshold adapts to the mat (at least 40 counts above its median and 5 times its spread); a fixed threshold failed on the simulated mat's texture in double-flash mode.
  - *Impact.* The square around the resting ball is compared with a reference picture on **both** cameras every frame (the note above says one camera; two costs little and either can be blocked by the club). The daemon then follows the bright object furthest downrange on frames reduced 4x (see *Club in view* below). If the ball is still in place when the following ends, whatever moved was not the ball (a practice swing over it, a hand, a waggle): a false alarm, and the daemon is ready again at once. Otherwise, past 50 mm from the rest point it is a shot; if the ball has only moved or gone, the daemon starts looking again.
  - *Shot.* Closed when the ball has been out of both views for 3 frames, or 60 ms after impact, whichever is first. A drive is on its way to the PC about 35 ms after impact, in a bundle of about 0.9 MB including the background crops.
  - *Flash mode.* SET_MODE from the PC carries the club; wedges and chips get one flash, a putter putting mode (10.4), everything else two. A mode change restarts the triggers, a pause of a little over `drain_quiet_s` (50 ms).
  - *Faults.* A latched board fault stops "ready" being reported. It is not cleared automatically (config `auto_clear_faults`), except once at daemon start; the PC can ask for it with a CONFIG message containing `clear_fault`.
  - *Soak, development PC, simulated cameras (2026-12-12):* 10 minutes at 2 x 488 fps with a shot every 6 s: 292 678 frames per camera, none lost, 100 shots captured, the processing thread never more than 12 frames (25 ms) behind. A second run with the ball left alone for 30 s was also clean. This shows the Python daemon's own work fits in the frame period on a PC. It says nothing yet about the Pi 5, USB transfer or gxipy, so the performance gate above is still open.
  - *Raw recordings (built 2026-12-12).* With `[record] enabled` (or `--record`) the daemon keeps the whole strips of both cameras from 40 ms before impact to just after the shot is closed, with frame numbers, camera timestamps, telemetry, timing and the calibration, in a folder per shot (`recording.json`, `cam0.raw`, `cam1.raw`; 50 to 75 MB). Written after the shot is sent. Nothing is deleted; recording stops at `max_total_mb`. `kestrel-capture --recording <folder>` plays one back through the daemon at the recorded rate (`backends/replay.py`): a simulated shot recorded and replayed gives the same impact frame, crops and launch. This is the regression path for real shots (10.12).
  - *Club in view (built 2026-12-12, simulated club only).* The daemon does not recognise a ball by its look. It relies on the ball leading: once the ball has left its rest position, the tracker boxes the bright thing furthest downrange, keeps to the rows within a ball width of the middle of that leading edge, and reaches back only as far as the two flash images of the ball can be apart at the speed seen so far (`leading_box` in `capture/detect.py`). The club head and shaft behind the ball stay out of the crops. When the leader is suddenly more than a ball width further back, the ball has left the view and what is left is the club: the shot is closed without waiting for the club to cross. On a simulated driver shot with a club, the bundle is 0.9 MB; boxing everything bright, as before, gave 2.6 MB with crops of 420 x 400 px. The measurements were the same either way, and are within targets with a club in view (10.12). Two minutes in real time on the development PC, simulated cameras, a club in every shot: 58 538 frames per camera, none lost, 14 shots, no false alarms, bundles of 0.8 to 1.2 MB. To check on real frames: 15.
  - *Not built:* club crops (the club is deliberately left out of the ball crops; club data needs its own), the downsampled replay clip, REPLAY requests. Something that overtakes the ball, or a struck object that is not a ball, is followed and left to the analysis to reject.

### 10.8 Pi ↔ PC protocol (protocol/)
- TCP, Pi is the client (connects to the PC service; discover by hostname/mDNS or configured IP). Each message: 4-byte little-endian length, then a header (JSON or MessagePack) with `type` and `version`, then optional binary payloads referenced by offset/length.
- Messages: HELLO {versions, camera serials, calibration id}, STATUS {ready, ball_detected, fps, drops, stm32 faults}, SHOT {shot_id, mode, timing (period, flash offsets, widths), per-camera list of frames {frame_index, FrameID, timestamp_ns, exposure_delay_us, crops [{kind: ball|club, x, y, w, h in full-sensor coords}]}} + patch payloads (Mono8), REPLAY clip, and PC → Pi SET_MODE {club, mode} and CONFIG.
- Schema files live in protocol/ with a version number; both ends reject unknown major versions.
- **As built (2026-12-12):** frame = total length (u32 LE), header length (u32 LE), JSON header, raw Mono8 payload. A crop refers to its pixels by offset and length into the payload. Crop kinds are `ball`, `club` and `background` (10.7). A saved shot (`.kshot`) is exactly one SHOT frame, so any shot can be re-analysed from disk. Details in `protocol/README.md`; JSON Schema in `protocol/schemas/`.

### 10.8a Shot result conventions (decided 2026-12-12)
- Inside kestrel a shot result is two room-frame vectors: ball velocity (m/s) and spin (rpm, right-hand rule). Angles are derived: VLA = elevation; **HLA positive = left of the target line** (+Y); **spin axis positive = ball curves left** (draw for a right-hander). Backspin is measured about the horizontal axis square to the launch direction; spin about the direction of travel is left out of the total.
- Each simulator output converts to its own units and signs in one place (`analysis/src/kestrel/analysis/sinks/`). The signs each simulator expects are config values, not code.

### 10.9 Analysis service on the golf sim PC (analysis/)
1. Undistort patch coordinates with each camera's intrinsics; work in full-sensor pixel coordinates.
2. **Ball detection:** in each patch find the ball image(s) (two per frame in double-flash mode, ordered by X since the ball always moves downrange); sub-pixel circle fit (edge-based least squares). Overlapping double images: fit two circles jointly or use single-flash mode.
3. Assign a time to each ball image: trigger time of its frame + its flash offset (plus the measured exposure delay only matters for validating that the flash was inside the exposure).
4. **Stereo:** match ball images between cameras by frame and flash order; triangulate with the stereo calibration; transform to the room frame. Add the ball-size cue (apparent diameter vs. distance) as a consistency check on height.
5. **Ball launch:** fit position vs. time (quadratic for drag-free short span, or a ballistic model) over the first N images; speed, VLA (elevation), HLA (azimuth from +X). Use only images clear of the club.
6. **Spin:** detect the drawn ball markers in each image, lift to 3D points on the sphere (known ball radius and 3D centre), estimate the rotation between consecutive images (the alternating 1.2/0.85 ms gaps resolve aliasing), fit a constant angular velocity → TotalSpin (rpm) and SpinAxis (degrees, tilt). Rotation is about 72° per ms at 12 000 rpm (about 86° over a 1.2 ms gap).
7. **Club:** track club fiducial stickers on the crown/top line in frames before impact: club speed, path (direction of head travel in the XY plane), attack angle (from Z), face angle from the sticker line orientation at impact (approximate from overhead; mark as lower confidence).
8. Quality checks: residuals, ball count, stereo consistency; reject or flag shots that fail.
9. Save every shot bundle + results to disk for regression tests and replay.

**As built (2026-12-12): steps 1 to 6, 8 and 9, and putts, tested on simulated shots only.** Club (7) and the ball-size cue are not built.
- **Ball detection is two stages.** A quick edge fit (steepest brightness drop along 180 radial lines, robust circle), then a fit of a shaded-disc model to the pixels of (frame − background), which gives the centre. Dots, the gloss highlight and clipped pixels are left out of the fit as outliers.
- **Why not the edge fit alone (simulation findings, to re-check on real frames):**
  - The strobe sits midway between the lenses, so it is 150 mm to one side of each. That shades the ball unevenly and moves an edge-based centre about 0.45 px, in opposite directions in the two cameras: roughly 5 mm of false height. Constant, so it does not change speed or angles, but it would fail the 21.35 mm static check (10.11). The model fit removes it.
  - Mat texture just outside the ball, and seen through it in double-flash mode (the other flash lights the mat there), moved centres by 0.6 to 1 px. Subtracting the background crop brings this down to about 0.15 px. Three 70 m/s shots analysed without the background were off by +0.5 to +1.1 mph and +0.5 to +1.6° VLA; with it, well inside the targets (10.12).
  - Still uncorrected: where the strobe's beam is brighter on one side of the ball, the centre is pulled toward that side, up to about 0.5 px at the ends of the view. It varies smoothly along the flight, so it changes speed by under 0.1 %. A flat-field image of the beam would remove it (section 11 step 4 provides one).
- **Height is the weak direction:** with a 300 mm baseline at 2.7 m, 1 px of disparity is 5.2 mm of height. Launch angle accuracy therefore rests on sub-pixel centres across the flight line.
- **Stereo matching is by ray gap,** not by image column: the pairing whose two rays pass closest wins, and a pair that misses by more than 3 mm is dropped. Mounting tolerances (the simulated unit is off by 3 mm and 0.4°) shift columns by about 30 px between cameras, so a column test does not work. The same check catches a wrong calibration: with the design geometry instead of the unit's own, rays miss by about 17 mm and the shot is rejected. Forced through, it would read 11 mph and 4.6° low.
- **Flash assignment:** in a frame showing both images, the one further uprange is the first flash. A frame showing one image is settled from the speed the complete frames give.
- **Launch fit:** straight line per axis after taking out gravity and an assumed drag (Cd 0.25, worth about 0.1 % of speed), outliers dropped one at a time, velocity taken back to the moment the ball left its rest position. Images within 50 mm of the rest position are not used. At most 8 frames are analysed, evenly spaced, so a putt does not cost more than a drive.
- **Putts (built 2026-12-12):** a bundle in putt mode is fitted as a ball rolling in a straight line on the mat and slowing at a steady rate, measured when there are five or more positions and otherwise assumed (0.6 m/s²). Speed is taken back to the rest position; launch angle is reported as 0; spin is not looked for and the simulator outputs send 0, not the fallback spin. A ball that rises more than 10 mm is flagged `putt_left_the_mat`. Simulated putts of 0.6 to 8 m/s: speed within 0.005 m/s, direction within 0.02°, bundles 0.7 to 1.7 MB.
- **Overlapping double images are not fitted jointly.** They are flagged and skipped; shots slow enough to overlap must use single-flash mode (10.4).
- **Spin, as built (`analysis/src/kestrel/analysis/spin.py`).** It does not detect individual markers as step 6 describes. It matches the whole inked texture, so it needs no knowledge of the pattern:
  - Each ball image becomes an ink map: how much darker each pixel is than a clean ball would be there. The clean ball is a smooth shading model fitted to the image itself; the gloss highlight is masked. The ball's position comes from the launch fit, so frames the launch analysis skipped can be used and nothing is detected twice.
  - A candidate spin vector is scored on pairs of images from one camera: the inked points of one are turned by the rotation that spin gives over the time between them and looked up in the other's ink map. The score is the share that land on ink.
  - Search: a coarse grid over backspin, sidespin and rifle spin (limits in `config/analysis.toml`), scored on the images closest in time, then refined on pairs further apart, which sharpens the answer in proportion to the time spanned. Each camera is searched separately and the two answers must agree.
  - Spin is reported only if the match is clear (score, lead over other answers, agreement between cameras). Otherwise the shot goes out without spin, flagged `spin_unclear` or `spin_not_measured`, and the simulator output uses its fallback spin.
  - Aliasing is not a practical problem: the nearest alias of a rotation is a full turn per time gap away, tens of thousands of rpm, outside the search limits. The alternating gaps are not needed for that.
  - Where the frame's two flash images overlap (slow shots in double-flash mode), the overlapped part is ignored and the rest of each image is used.
- **Spin limits found in simulation (2026-12-12):**
  - **Single-flash mode cannot measure spin above about 10 000 rpm.** Images are 2.05 ms apart; at 10 000 rpm the ball turns 123° between them, and two images then show almost none of the same surface. The search reports "unclear" rather than a wrong value (tested at 12 000 rpm). Full wedge shots reach this. Double flash has images 0.85 ms apart and no such limit. Section 15 has an open item with a proposed timing change.
  - Spin accuracy on fast shots is set by the ball-centre bias described above (about 0.5 px at the ends of the view), which reads as 1 to 2° of false rotation over the flight: +1 to +2.5 % on a drive. With the true centres the error is under 1 %. A flat-field correction of the strobe beam would improve both launch and spin.
  - Sidespin is about the camera's viewing axis, the direction in which rotation moves the visible marks least, so the spin axis is less well determined than the rate: about 0.5° typical, 1.6° worst in the sweep.
  - **Great-circle line markings break ball detection.** With three 2.5 mm lines round the ball every shot was rejected: the lines cut the ball image into pieces that are not round. Dots do not. Real balls carry printed logos and alignment lines, so this needs checking on real frames (section 15).
- **The resting ball gets both flashes in the same place,** so in double-flash mode it is twice as bright as a ball in flight and clips if the flight images are well exposed. Its position is still found from its edge (about 1 mm along and across the mat, about 5 mm in height), which is enough for what it is used for.
- The service (`kestrel-service`) fits the crops of one shot in worker processes, holds the simulator at "busy" from the moment a shot arrives until its result has been sent, and saves each bundle with its result as JSON. `kestrel-analyse shot.kshot` measures a saved bundle; `kestrel-view shot.kshot --fit` draws the fits.

### 10.10 GSPro Open Connect client (second output; built 2026-12-12, not yet tried on GSPro)
- OpenGolfSim is the first output (10.15). OpenGolfSim also has a community plugin that accepts Open Connect v1 on port 921 (github.com/OpenGolfSim/ogs-plugin-openconnect), so this client can later be tested without a GSPro licence.
- Connect to **127.0.0.1:921** (GSPro Connect running on the same PC). Send one JSON object per shot.
- Shot fields: `DeviceID` (e.g. "kestrel"), `Units` ("Yards"), `ShotNumber` (increments), `APIversion` ("1"), `BallData` {`Speed`, `SpinAxis`, `TotalSpin`, `HLA`, `VLA`, optional `BackSpin`, `SideSpin`, `CarryDistance`}, `ClubData` {`Speed`, `AngleOfAttack`, `FaceToTarget`, `Lie`, `Loft`, `Path`, `SpeedAtImpact`, `VerticalFaceImpact`, `HorizontalFaceImpact`, `ClosureRate`}, `ShotDataOptions` {`ContainsBallData`, `ContainsClubData`, `LaunchMonitorIsReady`, `LaunchMonitorBallDetected`, `IsHeartBeat`}.
- Required: `BallData` Speed, SpinAxis, TotalSpin, HLA, VLA (or BackSpin/SideSpin instead of TotalSpin); `ContainsBallData`, `ContainsClubData`.
- Units and signs are not stated in GSPro's page: community convention is speed in mph, spin in rpm, angles in degrees, HLA positive = right of target, SpinAxis positive = tilted right (fade/slice for a right-hander). **Verify** with test shots in GSPro before trusting.
- Send heartbeat messages (`IsHeartBeat` true, ready/ball-detected flags) periodically when idle.
- Responses: `Code` 200 = shot received; 201 = player information {`Player`: {`Handed`, `Club`}} → switch putting/full-swing mode and left/right-handed handling (club "PT" = putter, "DR" = driver; confirm codes); 5xx = error, log and surface.
- Milestone that can be done now: a fake-shot sender to confirm the connection, units and signs with GSPro.
- **As built (2026-12-12), tested only against a stand-in written from the description above** (`analysis/sinks/gspro.py`, `kestrel-sim gspro-server`): off by default (`[sinks.gspro] enabled` in `config/analysis.toml`); can run alongside the OpenGolfSim output. Sends Speed in mph, VLA, HLA and SpinAxis with positive = right (settings, to be confirmed), TotalSpin, BackSpin and SideSpin (total x cos and sin of the axis), no ClubData. A heartbeat goes out every 5 s and whenever the ready state changes; LaunchMonitorIsReady and LaunchMonitorBallDetected are both the capture daemon's ready state. Code 201 sets the club, which picks the flash mode as with OpenGolfSim; `Handed` is recorded and not used yet. GSPro's messages have no separator, so replies are split by parsing. `kestrel-fake-shot --sink gspro` is the fake-shot sender.

### 10.11 Calibration software (calibration/)
- Board: OpenCV CharucoBoard 16 x 8, square 40 mm (use the measured value), marker 30 mm, DICT_5X5_100, OpenCV default layout.
- Steps: per-camera intrinsics at full frame (about 20 views, tilted and raised; target RMS < 0.3 px); stereo extrinsics (about 15 synchronized views); room frame from the board flat on the mat aligned to the laser line (subtract backer + board thickness); ball-on-laser-cross origin; strip offsets.
- Output a versioned calibration file (JSON/YAML): image size, K, distortion, R/T camera-to-camera, unit-to-room transform, per-camera strip OffsetY, measured square size, date, camera serials, calibration id.
- **As built (2026-12-12):** JSON, schema in `protocol/schemas/calibration-v1.schema.json`. Camera 0 stands in for the unit frame: the file stores room → camera 0 (`room_R`, `room_t`) and camera 0 → camera 1 (`stereo_R`, `stereo_T`), in mm. A bumped unit needs only the room transform solved again.
- Static check tool: ball centre should read 21.35 mm above the mat; distance between two placed balls.
- **Tools as built (2026-12-12), tested on rendered images of the simulated unit only** (`calibration/README.md` has the procedure):
  - `kestrel-calibrate solve <session>`: finds the board in every image (OpenCV `CharucoDetector`), solves each lens (`calibrateCamera`, starting from the nominal 16 mm lens, square pixels, one distortion term k1), then the camera pair (`stereoCalibrate` with the lenses held), then the room frame. Views that fit badly are dropped and named. Settings in `config/calibrate.toml`.
  - **Capture session format:** a folder of full-sensor 8-bit PNGs, `view_NNN_cam0.png` / `view_NNN_cam1.png` for the tilted views (the same views serve the lens and the stereo solves), `room_cam0.png` / `room_cam1.png` for the board on the mat, and a `session.json` naming the cameras. The simulator writes it; for the real cameras `kestrel-grab view` and `kestrel-grab room` build it one capture at a time (10.6; not yet run against a camera).
  - **Room frame rule:** the board lies flat on the mat with its centre (a corner where four squares meet, since the board is 16 x 8) on the laser cross and its long centre line on the laser line. +Z is the board's normal toward the cameras, less the board's thickness. +X is along the board's long axis, in the direction of the unit, because the unit hangs downrange of the ball; so the board may be laid either way round. The tool refuses if the unit is within 100 mm of overhead, and `downrange = "away_from_unit"` reverses the rule.
  - **Origin from a ball:** `kestrel-check-ball --set-origin` moves the origin to lie under a ball placed on the laser cross, for when the board was not centred on it.
  - **Strip offsets:** the solve sets each camera's OffsetY so that the target line at mat level runs along the middle of its 480-row strip (cameras 150 mm either side of the line put it about 255 rows off the sensor's centre: OffsetY about 556 and 42 at the design geometry). The capture daemon refuses to start if a camera's strip is not the one in the calibration file; the real camera backend must therefore set OffsetY from the file.
  - `kestrel-calibrate room` solves the room frame alone and keeps the lenses and the pair. `kestrel-calibrate compare` reports how differently two calibration files measure over the hitting area.
  - `kestrel-check-ball` is the static check. It needs a second pair of images of the empty mat to read height properly (10.9: mat texture pulls the ball's centre). With them, simulated balls read within 1 mm of 21.3 mm in height and within 0.5 mm in position and spacing. That remainder is the ball finder's error, not the calibration's.
- **Result in simulation (2026-12-12):** the simulated unit is mounted 3 mm and 0.4° off design with lenses 0.5 % and 6 px off nominal. From 20 rendered views: reprojection error 0.05 px; focal length within 0.01 %; cameras located within 0.2 mm; against the true geometry over the hitting area, positions within 0.1 mm, lengths within 0.02 %, angles within 0.01°. A shot analysed with the solved calibration differs from the same shot analysed with the true geometry by under 0.1 mph and 0.05°. With corner positions given 0.1 px of noise instead of rendered images: positions within 0.3 mm, lengths within 0.05 %, angles within 0.04°. Real captures will be worse than rendered ones (defocus on the raised board, print flatness, lighting), so the 0.3 px target stands.

### 10.12 Synthetic data and testing (sim/)
- Generator: render Mono8 strips for both cameras from the calibration geometry: ball (sphere with drawn markers) on a ballistic path with known spin, club head with fiducials, double- or single-flash composites, noise and blur; output exactly the shot-bundle format.
- Unit tests compare recovered speed, VLA, HLA, spin and axis against ground truth; regression tests replay saved real shots.
- Target accuracy to aim for (to be validated with the spin rig, launch ramp and tachometer): ball speed ±0.5 mph, VLA/HLA ±0.5°, spin ±5% (initial targets, not commitments).
- **As built (2026-12-12):** `sim/` renders shot bundles directly, and also provides simulated cameras and a simulated control board on a shared clock (`sim/README.md`), so the real capture daemon runs against them. The clock is either stepped by tests, which makes whole sessions repeatable frame for frame, or runs in real time at 2 x 488 fps. Faults can be injected: a lost frame, an ignored trigger, a strobe overcurrent trip, something covering the ball. The renderer draws from a rig that is deliberately off the design geometry. `uv run kestrel-sweep` renders shots across speed, launch angle and direction and reports errors against truth.
- **Simulated club (2026-12-12):** a flat plate for the head, a strip for the shaft and two dot stickers on the top line (`sim/club.py`, `[club]` in `config/sim.toml`). It arrives at a steady speed, strikes the ball and follows through more slowly; a putter stops 250 mm past the ball. It is drawn behind the ball with every shot of the real-time session, with `kestrel-sim shot --club` and `kestrel-sweep --club`; `SimWorld.swing` is a practice swing that leaves the ball alone. **Its shape and brightness are guesses.** It shows that capture and analysis are not thrown by a second bright object that follows the ball; it says nothing about how a real club head looks under the strobe. Sweep with the club, 20 shots as below: all within the launch targets (worst 0.34 mph, 0.17°, 0.02°), spin reported for 19, all 19 within 5 %; the same shots without it give the same counts.
- **Spin sweep, simulation only (2026-12-12):** 24 shots, 10 to 80 m/s, 2000 to 7700 rpm, axis −14° to +20°, 24 dots of 4 mm: spin reported for all, all within the 5 % target; rate error mean +0.8 %, worst 2.2 %; axis error std 0.6°, worst 1.6°. Launch errors unchanged (worst 0.33 mph, 0.18°, 0.02°).
- **Marker patterns compared, simulation only, 20 shots each:** 12 dots of 5 mm: 20 of 20 within 5 %, worst 1.9 %. 24 dots of 4 mm: 20 of 20, worst 2.3 %. 40 dots of 3 mm: spin reported for 19 of 20, worst 2.0 %. No pattern is clearly better; fewer, larger dots are easier to draw and were never unclear. Three lines round the ball: no shot measured at all (ball detection fails, 10.9). This says nothing yet about ink contrast at 850 nm.
- **Sweep result, simulation only (2026-12-12):** 20 shots, 10 to 80 m/s, VLA 8° and 28°, HLA ±6°, single flash below 36 m/s: all within the targets; worst errors 0.16 mph, 0.16° VLA, 0.02° HLA. An earlier run of 108 shots, before one detection threshold was loosened, was also all within the targets (worst 0.38 mph, 0.31°, 0.02°). Read these as "the method works when the images look like the simulator's": the analysis was given the simulated unit's exact geometry (no calibration error), and the ball gloss, mat texture, lens blur and noise are guesses. Real frames will decide.

### 10.13 Latency budget (targets)
- Impact detection on the Pi: ≤ 100 ms after the ball leaves the view; transfer about 10 ms; analysis ≤ 100 ms; send to the simulator ≤ 10 ms. Impact to ball flying in the simulator: under 0.5 s.
- **Measured 2026-12-12 on the development PC, simulated shots:** analysis 115 to 185 ms per shot with 8 worker processes, 300 to 450 ms with none. That is **over the 100 ms target**, though the 0.5 s total still looks reachable. From a shot bundle leaving the (stand-in) Pi to the shot arriving at the (stand-in) simulator over localhost: 125 to 190 ms. The time goes on fitting 12 to 24 ball images at roughly 15 to 25 ms each in NumPy; a compiled inner loop is the obvious next step if it matters (section 15).
- **Measured 2026-12-12, whole chain on the development PC in real time** (simulated cameras at 2 x 488 fps, capture daemon, analysis service and a stand-in OpenGolfSim as separate processes, 90 to 100 mph shots): the bundle left the capture daemon 33 to 39 ms after impact, and the shot reached the simulator 205 to 240 ms after impact. Analysis took 165 to 240 ms here because the simulated cameras and the daemon were using the same CPU; on the real system the Pi does that work. The Pi's share on a Pi 5 is not measured yet.
- **With spin (2026-12-12), same setup:** analysis 300 to 365 ms, the shot at the simulator 340 to 400 ms after impact. Spin adds about 130 ms for a double-flash shot and more in single-flash mode, where the coarse search is larger because the images are further apart in time. The total is inside 0.5 s, but the analysis is over three times its 100 ms share. The spin search and the ball fit are both NumPy; compiled inner loops are the next step if this matters.

### 10.14 Suggested milestones
Status 2026-12-12: built and tested in simulation: the repo skeleton, protocol schemas, the synthetic generator (1), the OpenGolfSim client with fake shots (2), ball detection, stereo and launch into a stand-in OpenGolfSim (6), the capture daemon against simulated cameras and a simulated control board (the software half of 4; the gxipy backend waits for a camera), and spin from markers (7, in simulation; the spin rig check waits for hardware). Calibration tools (5) are built and tested on rendered board views; calibrating the real unit waits for hardware. Not yet checked against the real OpenGolfSim app or any real frame. The hardware seams are written but unproven: the gxipy camera backend and the still-capture tool (10.6), the serial link to the board (tested over a socket), and the GSPro output (10.10, tested against a stand-in). Next in software, once parts arrive: bring those up on the real camera, board and GSPro. Raw-frame recording and replay through the daemon are built (10.7). Putting mode is built and measured on simulated putts (10.4, 10.9). Simulated shots now have a club head in view, and the daemon keeps it out of the ball crops (10.7, 10.12). Left to do without hardware: measuring the club, and the replay viewer; both wait on decisions (15).
1. Repo skeleton, protocol schemas, synthetic generator.
2. Simulator client with fake shots: OpenGolfSim first (needs only the free app), GSPro later.
3. STM32 timing firmware on the NUCLEO-G491RE (TIM1/TIM8/TIM2, COMP break, USB CDC), verified with a scope.
4. Single-camera capture on the PC, then the Pi (trigger mode, strip, fps and drop counters).
5. Calibration tools; calibrate with the ChArUco board.
6. Ball detection, stereo and launch (speed, VLA, HLA) end to end into GSPro.
7. Spin from markers; validate on the spin rig.
8. Club data; putting mode; impact replay viewer.

### 10.15 OpenGolfSim client (first output, decided 2026-12-12)
- OpenGolfSim (opengolfsim.com) is a free golf simulator for Windows and macOS. Its **Developer API** is documented at help.opengolfsim.com/desktop/apis/ and described there as early-stage. No API key or approval is documented.
- kestrel is the TCP **client**; the app listens on **127.0.0.1:3111**. One JSON object per line.
- We send `{"type":"device","status":"ready"|"busy"}` and `{"type":"shot","unit":"metric","shot":{ballSpeed, verticalLaunchAngle, horizontalLaunchAngle, spinSpeed, spinAxis}}`: m/s, degrees, rpm. Documented ranges: launch angle 0 to 45°, direction and spin axis −45 to 45°; the client clamps to these and logs a warning.
- The app sends `player` (selected club: `name`, `id`, `distance` in metres) and `result` (carry, height, roll, total, lateral, in metres). The club drives mode selection (10.4).
- Limits: the API takes **ball data only**, so club data has nowhere to go yet, and it does not report handedness.
- **Verify** with `uv run kestrel-fake-shot --hla 5 --axis 10` (the ball should start left and curve left): the docs don't state the sign of `horizontalLaunchAngle`, and give `spinAxis` only in an example comment ("positive = hook/left"), which is the opposite of the GSPro community convention. Both signs are settings in `config/analysis.toml`.
- For tests and for work without the app: `uv run kestrel-sim ogs-server` runs a stand-in that speaks the same protocol.

## 11. Test and build sequence
1. Single camera on the HP Z4 G4 (rear USB 3.0 port, short cable): Galaxy Viewer, disable USB selective suspend, confirm 488 fps at 1440 x 480 without drops.
2. Same camera on the Pi 5 at the strip size (gxipy and Aravis); then load the second Pi USB3 port with a fast SSD copy and confirm no drops before buying camera 2.
3. Protoboard strobe on the Nucleo-G491RE: one string first on a current-limited bench supply, scope the 0.1 Ω (proto) shunt, then wire Line2 and judge brightness at 20 µs before building all five strings. Keep the RC pulse limiter fitted.
4. Lighting uniformity check: frame of a plain white/grey sheet across the full view, strobe on. Adjust aiming plate angles if the ends are dim.
5. Custom PCB, bar, enclosure, mount; calibration (section 9); dynamic checks; golf simulator integration.

## 12. Brand
- Product name **kestrel** (lowercase). Dropped: "perch" (reads as a fish), "nadir", surname-based names.
- Logo: Poppins Medium wordmark (SIL OFL), a small bird standing on the final "l", dotted ball-flight arc under the word rising to a dimpled golf ball. Files: "Kestrel logo black.svg", "Kestrel logo white.svg", "Kestrel logo preview.png"; renders "Kestrel render 1/2/3".
- Before selling: trademark search for "kestrel" in golf and sports equipment (CIPO, USPTO); Kestrel Instruments uses the name for weather and wind meters.

## 13. Open-source plan (proposed, not final)
- Code (firmware, Pi, PC): Apache-2.0. Hardware (PCB, drawings, DXFs): CERN-OHL-P-2.0 (or -S-2.0 if improvements must stay open; then GPL-3.0 with a Daheng SDK exception for code). Docs and renders: CC BY 4.0 (or BY-SA). Name and logo excluded (trademark note in the README).
- Don't commit Daheng/VA manuals, datasheets, the STEP model or the SDK; link to VA's downloads page.

## 14. CAD tools
- Lance is doing the 3D modelling himself (knows AutoCAD; wants free software). Candidates: Fusion for Personal Use (+ Claude's Autodesk Fusion connector; confirm it works on the personal licence; non-commercial only), FreeCAD 26.3 (free, commercial OK; KiCad StepUp for the PCB), SolidCraft (open source, AI-native, early, no 2D drawings yet), Zoo Design Studio (free, AI-native). Claude can also generate STEP models in Python (build123d/CadQuery).

## 15. Open items and decisions to make
- [ ] **USB link on the PCB:** the schematic uses the STM32's native USB (DFU reflash from the Pi), but BOM row 8 still lists a CH340C USB-serial bridge with DTR/RTS auto-reset (stm32flash). Pick one and update the other.
- [x] Filter: VA BP830 in M30.5 (decided 2026-12-12; BOM row 12 updated).
- [ ] Reverse polarity: P-MOSFET or 5 A 60 V Schottky (section 6).
- [ ] VA Imaging: quote for 2 cameras, lenses, 2 x BP830 filters (M30.5) and both right-angle cables; 90° exit direction and plug heights; whether the 227 has been tested on a Pi 5.
- [ ] Verify the MER2 side M3 hole positions on the STEP model before drilling the brackets.
- [ ] Measure the actual lens-to-ball height; choose 16 mm or 12 mm lens.
- [ ] Laser cutting/engraving quote for the acrylic panels.
- [ ] Confirm LM61460 pin numbers and FB reference on the exact part number; RT value for 400 kHz from the datasheet.
- [ ] Check TSHG6200 Fig. 3 pulse rating before raising LED current above about 1 A.
- [ ] Trademark search for "kestrel".
- [ ] Software: confirm OpenGolfSim's sign conventions (horizontalLaunchAngle, spinAxis) and its club ids with `kestrel-fake-shot` against the real app (10.15).
- [ ] Software: OpenGolfSim's API accepts no club data and reports no handedness; ask on their Discord whether either is planned.
- [ ] Ball marker pattern for spin, and a pen whose ink is dark at 850 nm. In simulation 12 to 40 scattered dots all work and lines round the ball do not (10.12), so the open part is now the ink. Many black inks are transparent in infrared, so test candidates under the strobe with the BP830 filter. The simulator can compare candidate patterns first.
- [ ] Software: confirm GSPro Open Connect units and sign conventions (HLA, SpinAxis, club codes) with fake shots.
- [ ] Software: analysis takes 300 to 365 ms per shot with spin against a 100 ms target (10.13); the total is still under 0.5 s. Decide whether that matters; if so, move the ball fit's and the spin search's inner loops to compiled code.
- [ ] Software: re-check the ball detection findings in 10.9 on the first real frames (centre bias from the off-axis strobe, mat texture, gloss, resting ball clipping in double-flash mode), and set the simulator's optical guesses in `config/sim.toml` to match what the camera sees.
- [ ] Software: take a flat-field image of the strobe during the lighting check (section 11 step 4) and decide whether the analysis should correct for the beam's falloff.
- [ ] Firmware/protocol: SET_TIMING carries no exposure time, so the firmware cannot enforce "flashes only inside the exposure window" (10.4). Either add the exposure time to SET_TIMING or drop that limit and rely on the others (width, period, COMP1).
- [ ] Firmware: accept or change the behaviours the Pi software assumes (10.5): state rules, START zeroing the frame counter, what a COMP1 trip does to the triggers, what CLEAR_FAULT returns to, which fault flags latch.
- [ ] Software: on the first camera, check the two things frame numbering rests on (10.7): the first frame after START is always trigger 0, and the camera timestamp is steady to well under a frame period. Also find out how many frames the camera buffers when the host falls behind (the simulator assumes 64).
- [ ] Software: the daemon separates club from ball only by the ball leading (10.7), tested on a simulated club whose look is a guess. To check on the first real swings: a chrome or glossy head that saturates, or a matte black one that hardly shows; the shaft, hands, feet and the golfer's shadow in view; a tee or a piece of mat thrown ahead of the ball (it would lead); and that a practice swing over the ball is reported as a false alarm and not sent.
- [ ] Software: club data (milestone 8) needs decisions first: what the fiducial stickers are (how many, how big, where on each club, retroreflective or white), and how each club's face direction is related to its sticker line. The simulator draws two 10 mm dots 50 mm apart as a placeholder. Club crops are not sent yet, and only the GSPro output has anywhere to put club data.
- [ ] Software: the impact replay viewer (10.7, 10.11) needs a decision on where it is shown before the clip and the REPLAY message are built.
- [ ] Software: decide who may clear a latched strobe fault (now: only the PC, or a daemon restart) and how the golfer is told.
- [ ] Software: putting mode (10.4, 10.9) has only measured a simulated ball rolling at a steady deceleration, alone or with a simulated putter following it. To check with real putts: the putter head follows the ball through the view (the same club/ball separation as above, and a slow putt stays close to the putter for longer); a real putt skids before it rolls, so the slowing is not steady; the mat's rolling deceleration (0.6 m/s² assumed when it cannot be measured); and that the Pi keeps up while it follows a ball for 600 ms.
- [ ] Software: confirm how OpenGolfSim and GSPro take a putt. Now sent as an ordinary shot with launch angle 0 and spin 0, relying on the putter being selected in the simulator.
- [ ] Software: on the first session with real shots, turn on raw recording (`--record`) and keep a set of shots as replay regression tests (10.7). Check on the Pi that writing 50 to 75 MB per shot (SD card or SSD) does not cost frames while the cameras run.
- [ ] **Timing: spin on wedge shots.** Single-flash mode cannot measure spin above about 10 000 rpm because its images are 2.05 ms apart (10.9). Options: (a) a third mode, one flash per frame but alternating between the +20 µs and +1220 µs positions on odd and even frames, which gives image pairs 0.85 ms apart with no two images in one frame (needs firmware support and a mode value in SET_TIMING; not simulated yet); (b) use double flash for full wedge shots and accept overlapping images, which the spin search tolerates but the ball detection does not below about 36 m/s; (c) accept the fallback spin on those shots.
- [ ] Software: try the GSPro output on GSPro, or on OpenGolfSim's Open Connect plugin: connection, units, the signs of HLA and SpinAxis, whether heartbeats are answered, and the club codes in code 201 (the capture daemon matches PW, GW, AW, SW, LW and PT by name).
- [ ] Software: check ball detection against printed logos and alignment lines on real balls. Thick lines round the ball defeat it in simulation (10.9).
- [ ] Software: first run of the camera backend on a real camera (10.6): feature names and value strings, the unit of the frame timestamp, that FrameID counts every exposed frame, the OffsetY increment (logged when the camera opens), and which gxipy version the Linux ARM SDK ships (the backend needs the by-name feature access of the 2025 manual). Then confirm 2 x 488 fps with zero drops on the Pi 5.
- [ ] **Calibration board layout.** The board has 8 rows, and OpenCV changed how it lays out boards with an even number of rows in version 4.6. Check the printed board (or its PDF) against `kestrel-calibrate board`; if the markers are placed differently, set `legacy_pattern = true` in `config/calibrate.toml`. A wrong setting finds no corners, so it cannot go unnoticed.
- [ ] Calibration: measure the printed square size and the board's thickness on the mat, and enter them in `config/calibrate.toml`.
- [ ] Calibration: `kestrel-grab` (10.6) takes the captures but has only run on the simulated strips. On the real unit, check the exposure of the board at 20 to 40 cm above the mat (it is nearer the strobe and brighter than the mat) and how soft the image is there, since the lenses are focused at mat distance.
- [ ] Calibration: the mat is turf and the board rests on top of the fibres while a ball sinks in a little. The static ball check (10.11) will show the difference; decide then whether to fold it into `thickness_mm`.
- [ ] Choose CAD tool; model the assembly and check clearances (cables, 8 mm top-side gap, lenses through the bottom panel) before ordering acrylic.
- [ ] Optional later: OPS243-A radar for cross-checks; second Pi with a Pi camera for slow-motion replay.

## 16. File inventory (latest versions)
| File | What it is |
|---|---|
| Camera Bar V3.pdf / .dxf / cut only.dxf | Bar drawing, 1:1 drilling template, edge holes, mount plate, mounting stack |
| Mount Plate V1.dxf | Mount plate cut file |
| Enclosure V2 drawing.pdf / panels.dxf | Slim acrylic enclosure, kestrel logo on ENGRAVE layer, jack hole in end A |
| ChArUco Calibration Board 640x320.pdf + Print Shop Spec | Calibration board |
| Kestrel logo black/white.svg, preview.png | Brand |
| Kestrel render 1/2/3 .png | Enclosure renders |
| pcb-schematic-connections.md (project doc) | Full PCB netlist |
| Superseded | Camera Mounting Plate V2, Enclosure V1, all Perch logo/render files, Camera Bar V3 page-3 fixed-spacer mounting |
