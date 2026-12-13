<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/kestrel-logo-white.svg">
    <img alt="kestrel" src="assets/brand/kestrel-logo-black.svg" width="360">
  </picture>
</p>

# kestrel: DIY overhead golf launch monitor

kestrel is a ceiling-mounted stereo camera launch monitor for a home golf simulator. It reports ball speed, launch angle, direction, spin rate and spin axis, plus club speed and path, and sends each shot to a golf simulator: OpenGolfSim first, GSPro later. It sits overhead, so it works for right- and left-handed golfers.

**Status:** design and early prototyping. The control PCB is in layout. The capture daemon and the analysis (ball speed, launch angles, spin, and club speed and path without stickers on the club) run end to end against a simulated rig, because no hardware has been built yet. Simulated shots have been sent through it into the real OpenGolfSim app, and a replay page shows each shot's numbers and a slow-motion clip of impact. The calibration tools are tested on rendered views of the board. The code for the real cameras (Daheng gxipy) and a GSPro output are written but have never met the real thing. Nothing has been checked on a real camera frame. Firmware has not started.

## How it works

```
Ceiling unit ("kestrel")                                  Floor
┌──────────────────────────────────────────┐
│ 2 x Daheng MER2-160-227U3M (USB3) ──► Raspberry Pi 5 ──Ethernet──► Golf sim PC
│        ▲ Line2 trigger │ Line3 exposure    ▲ USB 2.0              (analysis service
│        └──── STM32G431 control PCB ────────┘                       + OpenGolfSim / GSPro output)
│              strobe (35 IR LEDs), laser, 24 V → 5 V buck
└──────────────────────────────────────────┘ ◄── 24 V Mean Well brick
```

- **Control PCB (STM32G431):** sets the frame clock, triggers both cameras, fires a double-flash 850 nm IR strobe in each exposure, and switches the LEDs off in hardware on overcurrent.
- **Raspberry Pi 5:** captures both cameras at about 488 fps into a RAM ring buffer, detects impact, and sends cropped frames around the ball and club to the PC.
- **Golf sim PC:** finds the ball and markers, solves the shot in 3D, measures spin from marker rotation, and sends the shot to the golf simulator (OpenGolfSim's Developer API first; a GSPro Open Connect output is written but not yet tried on GSPro).

## Repository layout

| Path | Contents |
|---|---|
| [`docs/project-notes.md`](docs/project-notes.md) | **The design reference.** Decisions, open items, test plan. Start here. |
| [`docs/pcb-schematic-connections.md`](docs/pcb-schematic-connections.md) | Control PCB netlist, pin map and layout rules |
| [`PCB/`](PCB/) | KiCad 10 project for the control PCB, with its custom symbol and footprint libraries |
| [`firmware/`](firmware/) | STM32G431 firmware (not started) |
| [`protocol/`](protocol/) | Message formats shared by all components: Pi ↔ PC, Pi ↔ STM32, calibration file, shot result |
| [`capture/`](capture/) | Raspberry Pi 5 capture daemon. Runs against the simulated rig; the real camera backend is written but has never met a camera |
| [`analysis/`](analysis/) | Analysis service for the golf sim PC, with the simulator outputs |
| [`calibration/`](calibration/) | Camera model and the ChArUco calibration tools (`kestrel-calibrate`) |
| [`sim/`](sim/) | Simulated rig, so the software runs end to end without hardware |
| [`tools/`](tools/) | Command-line tools |
| [`config/`](config/) | Settings for each component (TOML) |
| [`tests/`](tests/) | End-to-end tests that span components |
| [`site/`](site/) | The project website: one static page, published to GitHub Pages |
| [`mechanical/`](mechanical/) | Camera bar, mount plate, enclosure and calibration board drawings |
| [`assets/brand/`](assets/brand/) | Logo files |

## Software setup

The Python code is one [uv](https://docs.astral.sh/uv/) workspace. With uv installed:

```
uv sync                # create .venv and install every package
uv run pytest          # run the tests
uv run kestrel-fake-shot --hla 5 --axis 10   # send a made-up shot to OpenGolfSim
```

To see a simulated shot go through the analysis:

```
uv run kestrel-sim calibration --out config/calibration.json   # the simulated unit's calibration
uv run kestrel-sim shot --mph 150 --vla 13 --out shot.kshot    # render a shot as the cameras would see it
uv run kestrel-analyse shot.kshot                              # measure it
uv run kestrel-view shot.kshot --fit                           # look at the frames and the fits
```

`kestrel-sim calibration` writes the simulated unit's true geometry, which is the quick way. To calibrate it the way the real unit will be, from views of the board:

```
uv run kestrel-sim calibration-session --out captures/calib          # render the board captures
uv run kestrel-calibrate solve captures/calib --overwrite            # solve config/calibration.json from them
uv run kestrel-sim still --at 0 0 200 50 --out captures/still        # two balls lying on the mat
uv run kestrel-check-ball captures/still/ball_cam0.png captures/still/ball_cam1.png --mat captures/still/mat_cam0.png captures/still/mat_cam1.png
```

To run the whole chain on one PC, with simulated cameras and control board at the real frame rate, write the calibration file either way, then start each of these in its own terminal:

```
uv run kestrel-sim ogs-server    # a stand-in for OpenGolfSim; skip it if the real app is running
uv run kestrel-service           # the analysis service; it opens the replay window
uv run kestrel-capture           # the capture daemon on the simulated rig: a shot every 6 s
uv run kestrel-capture --shots 1 --record    # also keep the raw camera frames of each shot, in captures/raw/
uv run kestrel-capture --recording captures/raw/<shot id>   # play a recording back through the daemon
```

The folder READMEs have the details: [`capture/`](capture/README.md), [`analysis/`](analysis/README.md), [`calibration/`](calibration/README.md), [`sim/`](sim/README.md), [`tools/`](tools/README.md).

Nothing here needs the hardware. On the Pi, `uv sync --package kestrel-capture` installs only the capture daemon.

## Website

`site/` holds a one-page site about the project: plain HTML and CSS, no build step. Open `site/index.html` in a browser to see it. Its pictures come from the simulator, not from a camera.

`.github/workflows/pages.yml` publishes it to GitHub Pages when `site/` changes on `main`. It does nothing until Pages is switched on for the repository (Settings > Pages > Source: GitHub Actions). A Pages site is public even while the repository is private.

## Vendor material

Daheng and VA Imaging manuals, datasheets, the MER2 STEP model and the Galaxy SDK are not redistributed here. Get them from VA Imaging's customer downloads page. To keep local copies next to the code, put them in a `vendor/` folder, which git ignores.

## License

Not chosen yet. The proposal is Apache-2.0 for code, CERN-OHL-P-2.0 for hardware, and CC BY 4.0 for docs. See section 13 of [`docs/project-notes.md`](docs/project-notes.md).

The kestrel name and logo are not covered by any of these licenses.
