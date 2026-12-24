# kestrel: guidance for Claude

Overhead stereo-camera golf launch monitor: STM32G431 control PCB, Raspberry Pi 5 capture, and an analysis service on the GSPro PC. See README.md for the overview.

## Sources of truth
- `docs/project-notes.md` is the design reference. It records what is decided, what is open (section 15) and what needs verifying. When it disagrees with anything else, it wins. When a decision changes, update it and its "Last updated" date in the same change.
- `docs/pcb-schematic-connections.md` is the PCB netlist and pin map. Keep it and the KiCad schematic in step, and say so if they disagree.
- The BOM lives outside the repo in a claude.ai spreadsheet, "Launch Monitor BOM", tab BOM V2. The link is in the project notes.

## Hardware
- KiCad 10 projects: the control board, `PCB/Controller/LaunchMonitorController.kicad_pro`, and the IR LED boards, `PCB/LEDStrips/KestrelLEDStrips/KestrelLEDStrips.kicad_pro`. Shared project libraries: `PCB/libs/launchMonitor.kicad_sym`, `PCB/libs/launchMonitor.pretty/`, and 3D models in `PCB/libs/3dModels/`, referenced through `PCB/Controller/sym-lib-table` and `fp-lib-table` as `${KIPRJMOD}/../libs/...`. Keep library paths project-relative (`${KIPRJMOD}`).
- The MCU is an STM32G431CBT6. Prototype firmware runs on a Nucleo-G491RE with the same pins and alternate functions, so pin choices must work on both.
- Units are mm and SI throughout. Prices are in CAD.

## Rules
- Never commit Daheng or VA Imaging manuals, datasheets, the MER2 STEP model or the Galaxy SDK. Link to VA's downloads page instead. Local copies go in `vendor/`, which git ignores.
- The product name is "kestrel", in lowercase. The repository was first named "kestral" by mistake and was renamed `kestrel-golf-launch-monitor` on 2026-12-13. Old links and local folder names may still carry the misspelling. Don't copy it into code or docs.
- The repo is public, under AGPL-3.0. Don't add personal details, credentials or employer information to any file, and commit with a GitHub no-reply address, not a real one.
