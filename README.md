<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/kestrel-logo-white.svg">
    <img alt="kestrel" src="assets/brand/kestrel-logo-black.svg" width="360">
  </picture>
</p>

# kestrel: DIY overhead golf launch monitor

kestrel is a ceiling-mounted stereo camera launch monitor for a home golf simulator. It reports ball speed, launch angle, direction, spin rate and spin axis, plus club speed and path, and sends each shot to GSPro. It sits overhead, so it works for right- and left-handed golfers.

**Status:** design and early prototyping. The control PCB is in layout; firmware and software have not started.

## How it works

```
Ceiling unit ("kestrel")                                  Floor
┌──────────────────────────────────────────┐
│ 2 x Daheng MER2-160-227U3M (USB3) ──► Raspberry Pi 5 ──Ethernet──► GSPro PC
│        ▲ Line2 trigger │ Line3 exposure    ▲ USB 2.0              (analysis service
│        └──── STM32G431 control PCB ────────┘                       + GSPro Open Connect)
│              strobe (35 IR LEDs), laser, 24 V → 5 V buck
└──────────────────────────────────────────┘ ◄── 24 V Mean Well brick
```

- **Control PCB (STM32G431):** sets the frame clock, triggers both cameras, fires a double-flash 850 nm IR strobe in each exposure, and switches the LEDs off in hardware on overcurrent.
- **Raspberry Pi 5:** captures both cameras at about 488 fps into a RAM ring buffer, detects impact, and sends cropped frames around the ball and club to the PC.
- **GSPro PC:** finds the ball and markers, solves the shot in 3D, measures spin from marker rotation, and sends the shot to GSPro through the Open Connect API.

## Repository layout

| Path | Contents |
|---|---|
| [`docs/project-notes.md`](docs/project-notes.md) | **The design reference.** Decisions, open items, test plan. Start here. |
| [`docs/pcb-schematic-connections.md`](docs/pcb-schematic-connections.md) | Control PCB netlist, pin map and layout rules |
| [`PCB/`](PCB/) | KiCad 10 project for the control PCB, with its custom symbol and footprint libraries |
| [`firmware/`](firmware/) | STM32G431 firmware (not started) |
| [`pi/`](pi/) | Raspberry Pi 5 capture service (not started) |
| [`pc/`](pc/) | GSPro PC analysis service (not started) |
| [`mechanical/`](mechanical/) | Camera bar, mount plate, enclosure and calibration board drawings |
| [`assets/brand/`](assets/brand/) | Logo files |

## Vendor material

Daheng and VA Imaging manuals, datasheets, the MER2 STEP model and the Galaxy SDK are not redistributed here. Get them from VA Imaging's customer downloads page. To keep local copies next to the code, put them in a `vendor/` folder, which git ignores.

## License

Not chosen yet. The proposal is Apache-2.0 for code, CERN-OHL-P-2.0 for hardware, and CC BY 4.0 for docs. See section 13 of [`docs/project-notes.md`](docs/project-notes.md).

The kestrel name and logo are not covered by any of these licenses.
