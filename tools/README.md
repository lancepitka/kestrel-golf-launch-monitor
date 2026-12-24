# tools

Command-line tools. Python package `kestrel.tools`.

`kestrel-pi-bundle` and `kestrel-bump-version` (`release.py`) build the capture unit's release bundle and set the version number: see [`packaging/`](../packaging/README.md).

## kestrel-fake-shot

Sends one made-up shot to the golf simulator. Use it to check the connection and to settle the sign conventions.

```
uv run kestrel-fake-shot --speed 70 --vla 12 --hla 5 --spin 2800 --axis 10
```

Angles use kestrel's convention: a positive `--hla` starts the ball **left** of the target line, and a positive `--axis` curves it **left**. For OpenGolfSim both were confirmed by eye on 2026-12-13 (watch on its hitting range; the shot data screen shows no flight). If the simulator shows the opposite, flip `hla_positive` or `spin_axis_positive` under `[sinks.opengolfsim]` in `config/analysis.toml`.

`--mph` gives the speed in mph instead of m/s. `--host` and `--port` override the config.

`--sink gspro` sends the shot to GSPro's Open Connect port (921) instead, using `[sinks.gspro]`. `uv run kestrel-sim gspro-server` is a stand-in for GSPro that prints what it receives.

## kestrel-view

Writes a contact sheet (PNG) of every crop in a shot bundle and opens it.

```
uv run kestrel-view shot.kshot          # crops, with the simulator's true centres as crosses
uv run kestrel-view shot.kshot --fit    # also run the analysis and draw its ball fits in green
```

`--fit` needs the calibration file (`config/calibration.json`, or `--calibration`).

## kestrel-check-ball

Measures balls lying still on the mat, to check a calibration (project notes section 9, step 5). Give it one image per camera, taken at the same moment, full sensor or capture strip.

```
uv run kestrel-check-ball ball_cam0.png ball_cam1.png --mat mat_cam0.png mat_cam1.png
uv run kestrel-check-ball ball_cam0.png ball_cam1.png --mat mat_cam0.png mat_cam1.png --set-origin --out config/calibration.json --overwrite
```

It prints where each ball is and the distance between every pair. A ball resting on the mat should read 21.3 mm above it, and two balls a measured distance apart should read that distance.

`--mat` is the same two views of the empty mat, taken before the balls went down. Without it the mat's texture pulls each measured centre and heights are several millimetres out. With it, heights read within about 1 mm in simulation; that remainder is the ball finder's, not the calibration's.

`--set-origin`, with one ball on the laser cross, writes a calibration whose origin is exactly under that ball. Use it if the board was not centred on the cross for the room view.

The images come from `kestrel-grab strip` (the cameras, real or simulated, through the capture code) or, on the simulated unit, straight from the renderer: `kestrel-sim still --at 0 0 200 50 --out captures/still`.

## kestrel-sweep

Renders simulated shots across a range of speeds, launch angles and directions, each with a random spin, analyses each, and reports the errors against the simulator's truth and the targets in the project notes (0.5 mph, 0.5°, spin within 5 %).

```
uv run kestrel-sweep                                        # 54 shots, a few minutes
uv run kestrel-sweep --speeds 25,70 --vlas 12 --hlas=-5,5   # a quick one
uv run kestrel-sweep --nominal                              # analyse with the design geometry, not the unit's own
uv run kestrel-sweep --pattern dots12                       # try other marks on the ball: dots12, dots24, dots40, lines3, blank
uv run kestrel-sweep --club                                 # a club head in every shot; also reports club speed, path and attack angle
uv run kestrel-sweep --club --club-dots 0                   # ...with no stickers on the head
```

Shots below 36 m/s are rendered with one flash per frame, as the service will choose from the club. A list that starts with a minus sign needs `=`, as in `--hlas=-5,5`.
