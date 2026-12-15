# calibration

Camera model and calibration tools. Python package `kestrel.calibration`.

**Status:** built and tested on rendered images of the simulated unit. No real image has been through it. See sections 9 and 10.11 of `docs/project-notes.md`.

| Module | What it does |
|---|---|
| `model.py` | The camera maths shared by the simulator and the analysis: projection, undistortion, rays, triangulation, the capture strip |
| `board.py` | The ChArUco board: its geometry, a drawing of it, and finding its corners in an image |
| `solve.py` | The three solves (lens, stereo, room), strip placement, and a comparison of two calibrations |
| `session.py` | The folder of images a calibration is solved from |
| `calibrate.py` | Session in, calibration file out, with a report |
| `config.py` | Tool settings, `config/calibrate.toml` |
| `cli.py` | `kestrel-calibrate` |

The calibration file format is defined in `protocol/` (`calibfile.py`, `schemas/calibration-v1.schema.json`).

## What the solve does

1. **Lens**, per camera: focal length, principal point and one distortion term (`k1`), from about 20 views of the board tilted 20 to 40° and raised 20 to 40 cm. A view that fits badly is dropped and named.
2. **Stereo**: where camera 1 is relative to camera 0, from the views both cameras saw.
3. **Room**: the mat plane, the ball's rest point and the target line, from one view of the board lying flat on the mat. This is the only step to repeat if the unit is bumped.
4. **Capture strips**: each camera's OffsetY is set so that the target line runs along the middle of its 480-row strip, unless the session already names the strips.

## Before the first real calibration

- Measure the printed board across 10 squares and set `square_mm` in `config/calibrate.toml` to a tenth of that.
- Measure `thickness_mm`: the printed surface above the mat when the board lies on it.
- Run `uv run kestrel-calibrate board --out board.png` and hold it against the print. The markers must be in the same places. If they are not, the board was drawn with OpenCV's older layout: set `legacy_pattern = true`.

## The quick way: the Setup page

The analysis service serves a Setup page (`http://127.0.0.1:5379/setup`, see [`analysis/`](../analysis/README.md)) that does all of this with a live view from both cameras: it takes the views as you hold the board up, runs the solve below, shows the errors and installs the result on the PC and the Pi. It writes the same session folders, so everything here still applies and any session can be solved again with `kestrel-calibrate`.

## The capture session

A folder of 8-bit greyscale PNGs of the **full sensor** (1440 x 1080), with a `session.json` naming the cameras:

```
session.json           {"cameras": [{"serial": "...", "image_size": [1440, 1080]}, {...}]}
view_000_cam0.png      the board tilted and raised, camera 0
view_000_cam1.png      the same moment, camera 1
...
room_cam0.png          the board flat on the mat
room_cam1.png
```

Camera 0 is the one left of the target line when facing the target. For the room view, put the board's centre (a corner where four squares meet) on the laser cross and its long centre line on the laser line. Which way round does not matter: downrange is taken to be toward the unit.

The simulator writes this layout (`kestrel-sim calibration-session`), and so does the Setup page. For the real cameras without the page, `kestrel-grab view` and `kestrel-grab room` build it one capture at a time (see [`capture/`](../capture/README.md)); that path has not been run against a camera yet.

## Commands

```
uv run kestrel-sim calibration-session --out captures/calib    # simulated unit: render the captures
uv run kestrel-calibrate solve captures/calib                  # writes config/calibration.json
uv run kestrel-calibrate solve captures/calib --out other.json -v
uv run kestrel-calibrate room captures/after-bump --out config/calibration.json --overwrite
uv run kestrel-calibrate compare old.json new.json             # how differently two files measure
uv run kestrel-calibrate board --out board.png                 # the board the tool expects
```

`solve` and `room` refuse to replace an existing file without `--overwrite`. Every solve gets a new calibration id, which the capture daemon and the analysis service compare when they connect.

Then check it with balls on the mat: `kestrel-check-ball` in [`tools/`](../tools/).

## Results in simulation

The simulated unit is mounted 3 mm and 0.4° off its design, with lenses 0.5 % off nominal focal length and 6 px off centre. From 20 rendered views:

- reprojection error 0.05 px (lens, stereo and room);
- focal length within 0.01 %, principal point within 1 px, cameras located within 0.2 mm;
- against the true geometry over the hitting area: positions within 0.1 mm, lengths within 0.02 %, angles within 0.01°.

Rendered images are cleaner than real ones will be, so treat these as the floor. The target for real captures is under 0.3 px.
