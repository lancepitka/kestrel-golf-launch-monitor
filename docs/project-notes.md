# kestrel — DIY overhead golf launch monitor: project notes

Last updated: 2026-12-11.
Purpose of this file: a single, current summary of the design so a person or an AI agent can pick up the work. It states what is **decided**, what is **open**, and what still needs **verifying**. Where this file and an older note disagree, this file wins.

Companion sources (claude.ai project "Golf Sim Launch Monitor"):
- BOM: spreadsheet "Launch Monitor BOM", tab **BOM V2** (https://claude.ai/artifact/3grcrot2rBXmdEHugwGrqh). Core total about $2,460 CAD; optional extras $1,265.
- Project docs: `pcb-schematic-connections.md`, `daheng-camera-findings.md`, `camera-mounting-plate-v2.md`, `enclosure-v1.md` (describes Enclosure V2), `calibration-board.md`, `brand-perch.md` (now kestrel).
- Vendor docs (not to be redistributed): Daheng MERCURY2 USB3 Vision manual V2.0.21, MER2-160-227U3M datasheet, Mercury2 frame rate calculator V2.06, VA Imaging Docker guide. Kept in Lance's `H:\My Drive\GolfSimBuild`; VA customer downloads page also has the MER2 STEP model and HR25 cable datasheets.

---

## 1. Goals and requirements
- Ball data (speed, launch angle, direction, spin rate and axis) and club data (speed, path, face where possible) for GSPro.
- Works for right- and left-handed golfers, so the unit is overhead on the ceiling, not beside the ball.
- Impact replay from the strobed frames (a dedicated slow-motion camera is a possible later add-on, e.g. a Pi camera on a second Pi).
- Room depth is limited. Lance is building everything himself, with the STM32 on a custom JLCPCB board.
- Plans to open source it on GitHub (see section 13).

## 2. System architecture (V2, decided)
```
Ceiling unit ("kestrel")                                  Floor
┌──────────────────────────────────────────┐
│ 2 x Daheng MER2-160-227U3M (USB3) ──► Raspberry Pi 5 ──Ethernet──► GSPro PC
│        ▲ Line2 trigger │ Line3 exposure    ▲ USB 2.0              (analysis service
│        └──── STM32G431 control PCB ────────┘                       + GSPro Open Connect)
│              strobe (35 IR LEDs), laser, 24 V → 5 V buck
└──────────────────────────────────────────┘ ◄── 24 V Mean Well brick
```
- **Pi 5 (overhead):** captures both cameras continuously into a RAM ring buffer, detects impact, picks about 20–40 frames per camera around impact, crops 128 x 128 px patches around ball and club, and sends about 1.3 MB per shot over gigabit Ethernet (about 10 ms).
- **GSPro PC:** runs a small analysis service: sub-pixel ball and marker centroids, stereo 3D solve, speed and launch angles, spin from marker rotation, club path. Sends the shot to GSPro on the same machine through the Open Connect API (TCP). Target: impact-to-ball-in-GSPro well under 0.5 s.
- Define a versioned message format between Pi and PC so either side can be updated independently.
- **STM32:** frame clock and camera triggers, double-flash strobe, hardware LED protection, laser, voltage monitoring, USB link to the Pi.
- Superseded ideas: three-camera V1; running capture on the desktop PC over 10 m fibre USB3; Minisforum MS-01 SE overhead; separate PCIe USB card.

## 3. Cameras and optics (decided)
- **Camera:** Daheng MER2-160-227U3M x2 (Sony IMX273 mono, 1440 x 1080, 3.45 µm pixels, global shutter, USB3 Micro-B with M2 screw locks; locking cable required). $372 CAD each from VA Imaging (quoted). Powered over USB, 1.70 W each.
- **Frame rate:** frame period = (rows + 42) x 3.925 µs. At a 1440 x 480 strip: about **488 fps**, about 337 MB/s per camera; the limit is sensor readout, not USB. Width doesn't change fps. The 249U3M-HS is only about 10% faster and needs about 370 MB/s, so stay with the 227.
- **Exposure:** standard mode, minimum 20 µs. Trigger-to-exposure delay 12.85 µs plus up to 3.9 µs jitter (one row).
- **Lens:** VA-LCM-5MP-16MM-F1.4-015 (16 mm, 2/3", 5 MP, C-mount, M30.5 filter thread, under 0.1% distortion), $162 CAD each. Run at f/2 (sharp from about 2.35 to 3.15 m). Focus under the 850 nm strobe with the filter on, then lock the screws. Low ceiling (lens-to-ball under about 2.6 m): use VA-LCM-5MP-12MM-F1.4-015 instead.
- **Filter (OPEN):** BOM still lists an 850 nm bandpass (MidOpt BP850, M30.5). Cheaper option discussed: Edmund Optics acrylic **760 nm longpass**, M30.5 (not their 850 nm version, which cuts into the LED light). Use the longpass in a room with LED lighting and no daylight; the bandpass if there's a window or halogen light. Test: room lights on, strobe off, filtered frame should be near black.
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

## 10. Software and firmware plan
- **STM32 firmware:** TIM1 frame clock + triggers (PA8/PA9); TIM1 TRGO starts TIM8 double flash (PB6); TIM2 slaved to TIM1 captures each camera's exposure start (PB10/PB11) to prove flashes land inside the exposure; COMP1 + DAC3 → TIM8 break; ADC logging of strobe current and rails; USB command link to the Pi (start/stop, frame rate, flash width and spacing, laser, status).
- **Camera settings:** Line2 input, TriggerMode On, TriggerSource Line2, RisingEdge; Line3 output, LineSource ExposureActive; Mono8, 1440 x 480 strip (offset per camera); exposure about 1.3 ms for the double flash.
- **Pi:** Galaxy SDK (gxipy) capture of both cameras into a 1–2 s RAM ring buffer; impact detection; crop and send to the PC. Raise `usbfs_memory_mb` (e.g. 1000) to avoid false frame drops. Frames stay in RAM; replays are stored on the PC.
- **GSPro PC service:** analysis (section 2) + GSPro Open Connect. GSPro sends the selected club (player information message), which switches modes.
- **Putting mode:** no hardware change. Require more than about 10–20 mm of sustained ball movement to count a shot (address nudges just reset the rest position); measure speed over the first 5–10 cm; spin ignored; optionally drop to 120–200 fps and process every 5th–10th frame. Re-check the floor reference if a putting turf strip changes ball height.

## 11. Test and build sequence
1. Single camera on the HP Z4 G4 (rear USB 3.0 port, short cable): Galaxy Viewer, disable USB selective suspend, confirm 488 fps at 1440 x 480 without drops.
2. Same camera on the Pi 5 at the strip size (gxipy and Aravis); then load the second Pi USB3 port with a fast SSD copy and confirm no drops before buying camera 2.
3. Protoboard strobe on the Nucleo-G491RE: one string first on a current-limited bench supply, scope the 0.1 Ω (proto) shunt, then wire Line2 and judge brightness at 20 µs before building all five strings. Keep the RC pulse limiter fitted.
4. Lighting uniformity check: frame of a plain white/grey sheet across the full view, strobe on. Adjust aiming plate angles if the ends are dim.
5. Custom PCB, bar, enclosure, mount; calibration (section 9); dynamic checks; GSPro integration.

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
- [ ] Filter: 760 nm acrylic longpass vs 850 nm bandpass (section 3); update BOM row 12.
- [ ] Reverse polarity: P-MOSFET or 5 A 60 V Schottky (section 6).
- [ ] VA Imaging: quote for 2 cameras, lenses, filters and both right-angle cables; 90° exit direction and plug heights; whether the 227 has been tested on a Pi 5.
- [ ] Verify the MER2 side M3 hole positions on the STEP model before drilling the brackets.
- [ ] Measure the actual lens-to-ball height; choose 16 mm or 12 mm lens.
- [ ] Laser cutting/engraving quote for the acrylic panels.
- [ ] Confirm LM61460 pin numbers and FB reference on the exact part number; RT value for 400 kHz from the datasheet.
- [ ] Check TSHG6200 Fig. 3 pulse rating before raising LED current above about 1 A.
- [ ] Trademark search for "kestrel".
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
