# analysis

Analysis service that runs on the golf simulator PC. Python package `kestrel.analysis`.

It receives each shot bundle the Pi sends, finds the ball in both cameras, works out speed, launch angle, direction and spin, and passes the shot to the golf simulator. See sections 10.9, 10.13 and 10.15 of `docs/project-notes.md`.

| Part | Status |
|---|---|
| `ball.py`: ball images in a crop, sub-pixel centres | Built; tested on simulated frames only |
| `stereo.py`: pair images between cameras, 3D positions | Built |
| `launch.py`: speed, launch angle, direction; a putt's speed, direction and slowing | Built |
| `spin.py`: spin rate and axis from the marks on the ball | Built; any asymmetric markings, no pattern knowledge needed |
| `pipeline.py`: shot bundle to shot result | Built for ball launch and spin |
| `service.py`: receives bundles from the Pi, saves them, sends results on | Built; tested with the capture daemon on the simulated rig |
| `sinks/opengolfsim.py`: OpenGolfSim output (Developer API, TCP port 3111) | Built; tested against the stand-in server, not yet against the real app |
| `sinks/gspro.py`: GSPro Open Connect v1 | Built against a stand-in; off by default; not tried on GSPro |
| Club data | Not started |

Nothing here has seen a real camera frame yet. Accuracy figures in the project notes are from the simulator.

## Commands

```
uv run kestrel-service                    # listen for the Pi on port 5378 until Ctrl+C
uv run kestrel-analyse shot.kshot         # measure one saved shot bundle
uv run kestrel-analyse shot.kshot --send  # ...and send the result to OpenGolfSim
```

Both need the unit's calibration file, by default `config/calibration.json` (`--calibration` overrides). For the simulated rig, write one with `uv run kestrel-sim calibration --out config/calibration.json`.

The service keeps every bundle it receives in `captures/shots/` as `<shot id>.kshot`, with the result beside it as `<shot id>.result.json`, so any shot can be measured again later.

## Trying the whole PC side without hardware

In three terminals:

```
uv run kestrel-sim ogs-server                         # stand-in for OpenGolfSim (skip if the real app is running)
uv run kestrel-service
uv run kestrel-sim send --mph 150 --vla 13 --hla -2   # stand-in for the Pi: renders a shot and sends it
# or: uv run kestrel-capture                          # the real capture daemon on simulated cameras, a shot every 6 s
```

The service logs the measured shot and how long the analysis took.

## Settings

`config/analysis.toml`. The ball-detection settings are listed with their defaults in `src/kestrel/analysis/config.py`.

## Speed

The analysis takes about 0.4 s per shot in one process, and 115 to 185 ms with the service's worker processes, measured on the development PC. The target in the project notes is 100 ms.

## Putts

A bundle whose mode is `putt` (the capture unit sets it from the club selected in the simulator) is measured as a ball rolling along the mat: a straight line in plan, slowing at a steady rate. With five or more positions the rate is measured; with fewer it is assumed (`[putt] decel_mps2`). The speed is taken back to the moment the ball left its rest position. The launch angle is reported as zero and the spin is not looked for; both simulator outputs send a putt with zero spin instead of the fallback spin. A "putt" that rises more than 10 mm off the mat is flagged `putt_left_the_mat`.

On simulated putts from 0.6 to 8 m/s the speed comes out within 0.005 m/s and the direction within 0.02 degrees. A real putt skids before it rolls and has a putter head behind it; neither is in the simulator.

