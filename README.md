<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/kestrel-logo-white.svg">
    <img alt="kestrel" src="assets/brand/kestrel-logo-black.svg" width="360">
  </picture>
</p>

# kestrel: DIY overhead golf launch monitor

kestrel is a ceiling-mounted stereo camera launch monitor for a home golf simulator, aimed at the high-end overhead units at a fraction of their price. It reports ball speed, launch angle, direction, spin rate and spin axis, plus club speed and path, and sends each shot to a golf simulator: OpenGolfSim first, GSPro later. It sits overhead, so it works for right- and left-handed golfers.

<p align="center">
  <a href="mechanical/"><img alt="Render of the kestrel unit from below: two cameras on a metal plate, with the Raspberry Pi, control board and infrared LED boards between them" src="mechanical/assembly.png" width="800"></a>
  <br>
  <em>The ceiling unit, seen from below. A design render: the unit has not been built yet.</em>
</p>

**Status:** design and early prototyping. The control PCB and the IR LED board are designed and ready to order, but none have been built and tested. The capture daemon and the analysis (ball speed, launch angles, spin, and club speed and path without stickers on the club) run end to end against a simulated rig, because the unit itself has not been built yet. Simulated shots have been sent through it into the real OpenGolfSim app, and a replay page shows each shot's numbers and a slow-motion clip of impact. The calibration tools, and a Setup page that walks through calibration with a live view from both cameras, are tested on rendered views of the board. Both real cameras (Daheng, through gxipy) have run on the Raspberry Pi 5 for 10 minutes at 487 fps with no frame lost, but without the control board's triggers or strobe, and no real shot has been measured. The firmware is written and its portable code is tested on a PC, but it has not run on the control board. A GSPro output is written but not yet tried on GSPro.

## Why kestrel

The launch monitors that suit a permanent home simulator best hang from the ceiling, and they cost US$6,500 to US$17,000. kestrel is an attempt at the same class of numbers for about $1,900 CAD in parts.

It is not meant to be the cheapest launch monitor you can build. The money goes where the measurement comes from: two industrial global-shutter cameras, good lenses and filters, and a strobe timed in hardware. The aim is ball data that stands beside the high-end overhead units, at a fraction of their price.

It is also a build, not a product. You buy the parts, have the board made, assemble the unit and calibrate it. In return everything is open: the hardware, the firmware, the software and the working behind each figure.

### Why overhead

Where a launch monitor sits decides how much room it needs and how much there is to do before each session.

- **Right- and left-handed golfers hit from the same spot.** A camera unit on the floor beside the ball faces the golfer, so a left-hander needs it moved to the other side of the mat and lined up again.
- **Nothing to set up, aim or put away.** The unit is mounted and calibrated once. A floor unit that comes out for each session is set down and aimed each time.
- **No extra room in front or behind.** A radar unit behind the ball follows the ball in flight, so it typically needs about 8 ft behind the ball and 8 ft or more of flight in front. An overhead unit needs no room behind the golfer, and none in front beyond what the screen or net already takes.
- **Nothing on the floor** to stand on or hit.

The trade is that it is permanent: it needs a ceiling to hang from, and it stays in one room. Floor units are portable, and radar is at its best outdoors.

### How it compares with the commercial overhead units

kestrel's figures below are design targets and simulated results, and stay that way until the hardware is built. The others are their makers' own, from their pages in December 2026.

| | kestrel | [Uneekor EYE XO2](https://www.uneekor.com/golf-launch-monitors/eye-xo2) | [ProTee VX](https://proteegroup.com/the-power-of-vx/) | [Foresight Falcon](https://www.foresightsports.com/products/foresight-falcon-launch-monitor) |
|---|---|---|---|---|
| Price | About $1,900 CAD in parts, roughly US$1,400. You build it. | US$10,999 | US$6,500 | US$16,999 |
| Cameras | 2, with an infrared strobe | 3 | 2 | 4 |
| Where the ball goes | One spot, marked by a laser | Anywhere in 28 × 21 in | Anywhere in 25 × 21 in | Anywhere in 59 × 28 in |
| Ball, for spin | Dots drawn on the ball | Any ball | No special ball | An ordinary ball, read from its dimples |
| Club data | Speed and path; face angle estimated. Stickers optional. | Speed, path, face, attack, loft, lie and impact point. Club stickers recommended. | The same set, with no stickers | The same set and closure rate, with markers on the club |
| Subscription | None | A free tier comes with the unit. Paid tiers are US$199 to US$699 a year, and another maker's simulator needs one. | None: "no recurring software fees" | There is a free tier. Membership is US$199 or US$599 a year, and another maker's simulator needs the US$599 one. Its own courses are US$295 or US$595 a year more. |
| Published accuracy | Targets of ±0.5 mph, ±0.5° and ±5 % spin, met in simulation only | None published | None published | None published |
| Design | Open source, hardware and software | Closed | Closed | Closed |
| Status | In development. No complete unit built yet. | On sale | On sale | On sale |

Prices are regular US prices. ProTee's is its dealers' price, and two of the three were on sale for less when this was written. Subscription prices are from [Uneekor's](https://uneekor.com/golf-simulator-software) and [Foresight's](https://plus.foresightsports.com/) membership pages; both give a trial with a new unit. None of this counts the simulator you play on, which kestrel does not include either: [GSPro's](https://gsprogolf.com/) licence is US$250 a year. kestrel's US figure is at about 1.40 Canadian dollars to the US dollar, and it buys parts: the assembly, the calibration and the support are yours.

What you give up for the price:

- **One ball spot.** The commercial units take a ball anywhere in a zone two feet or more across. kestrel wants it on the laser cross, give or take 60 mm.
- **Marks on the ball.** kestrel reads spin from dots drawn on the ball, and an ink that shows up in infrared is still to be found. The commercial units read an ordinary ball.
- **Less club data.** Club speed and path with nothing stuck to the club, and a face angle worked out from where the ball starts. The commercial units also measure face angle, loft, lie and where on the face the ball was struck.

None of the three makers publishes an accuracy tolerance, so the fair test is a side-by-side once kestrel is built.

### Other open source launch monitors

kestrel is not the first open launch monitor, and for many people it is not the right one. Two established projects take different routes to the same shot:

- **[PiTrac](https://docs.pitrac.org/)** uses cameras on the floor near the ball: a Raspberry Pi 5, two Raspberry Pi global-shutter cameras and infrared strobes. It measures ball speed, launch angles and spin in three axes, and plays into GSPro and E6. Its aim is a working launch monitor without expensive high-speed cameras, for a few hundred US dollars in parts. An overhead version is on its roadmap.
- **[OpenFlight](https://openflight.dev/)** uses radar behind the ball: a Raspberry Pi 5 and a Doppler radar a few feet behind the tee measure ball and club speed, and a second, optional radar adds launch angle and direction. About US$540 in parts, with outputs for GSPro, OpenGolfSim and others.

kestrel is overhead from the start, and built on industrial machine-vision cameras, a double flash timed in hardware and stereo measurement. That costs several times more in parts, on purpose: the target is the high-end overhead units, not the lowest price.

Both of those projects are ahead of kestrel where it counts most: people have built them and hit real shots. If you want the least expensive way in, or something you can hit balls with now, start there.

## How it works

```
Ceiling unit ("kestrel")                                  Floor
┌──────────────────────────────────────────┐
│ 2 x Daheng MER2-160-227U3M (USB3) ──► Raspberry Pi 5 ──Ethernet──► Golf sim PC
│        ▲ Line2 trigger │ Line3 exposure    ▲ UART                 (analysis service
│        └──── STM32G431 control PCB ────────┘                       + OpenGolfSim / GSPro output)
│              strobe (42 IR LEDs), laser, 24 V → 5 V buck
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
| [`docs/ordering-boards.md`](docs/ordering-boards.md) | How to order both boards, assembled, from JLCPCB |
| [`PCB/`](PCB/) | KiCad 10 projects for the control PCB and the IR LED boards, with their production files and the custom symbol and footprint libraries |
| [`firmware/`](firmware/) | STM32G431 firmware. Written and tested on a PC; not yet run on the control board |
| [`protocol/`](protocol/) | Message formats shared by all components: Pi ↔ PC, Pi ↔ STM32, calibration file, shot result |
| [`capture/`](capture/) | Raspberry Pi 5 capture daemon. Runs against the simulated rig, and has run both real cameras without a control board |
| [`analysis/`](analysis/) | Analysis service for the golf sim PC, with the simulator outputs |
| [`calibration/`](calibration/) | Camera model and the ChArUco calibration tools (`kestrel-calibrate`) |
| [`sim/`](sim/) | Simulated rig, so the software runs end to end without hardware |
| [`tools/`](tools/) | Command-line tools |
| [`config/`](config/) | Settings for each component (TOML) |
| [`tests/`](tests/) | End-to-end tests that span components |
| [`packaging/`](packaging/) | Building a release: the Pi's bundle and setup script, the Windows app and its installer |
| [`site/`](site/) | The project website: one static page, published to GitHub Pages |
| [`mechanical/`](mechanical/) | Camera plate, camera bracket and LED mount: STEP and Fusion files, flat patterns and renders |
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

If you have a `.env` file for a real unit ([`analysis/`](analysis/README.md)), start the service with `kestrel-service --no-env` here, or it connects to that unit instead.

With both running, `http://127.0.0.1:5379/setup` is the Setup page: a live view from both cameras, guided calibration with the board, a ball check and a health panel. Start `kestrel-service` and `kestrel-capture --session empty` with no calibration file to calibrate the simulated unit from scratch there.

The folder READMEs have the details: [`capture/`](capture/README.md), [`analysis/`](analysis/README.md), [`calibration/`](calibration/README.md), [`sim/`](sim/README.md), [`tools/`](tools/README.md).

Nothing here needs the hardware.

A unit in use does not run from a source tree. The PC gets an installed app and the Pi gets a release bundle, and the PC app updates both when asked: see [`packaging/`](packaging/README.md). The installer has not been tried yet. For work on the Pi itself, `uv sync --package kestrel-capture` installs only the capture daemon.

## Website

`site/` holds a one-page site about the project: plain HTML and CSS, no build step. Open `site/index.html` in a browser to see it. Its pictures come from the simulator, not from a camera.

`.github/workflows/pages.yml` publishes it to GitHub Pages when `site/` changes on `main`: <https://lancepitka.github.io/kestrel-golf-launch-monitor/>.

## Vendor material

Daheng and VA Imaging manuals, datasheets, the MER2 STEP model and the Galaxy SDK are not redistributed here. Get them from VA Imaging's customer downloads page. To keep local copies next to the code, put them in a `vendor/` folder, which git ignores.

## License

Everything in this repository (code, hardware design files and docs) is licensed under the [GNU Affero General Public License v3.0](LICENSE).

The kestrel name and logo are not covered by that license.
