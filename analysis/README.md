# analysis

Analysis service that runs on the golf simulator PC. Python package `kestrel.analysis`.

It receives each shot bundle the Pi sends, finds the ball in both cameras, works out speed, launch angle, direction and spin, and passes the shot to the golf simulator. See sections 10.9, 10.13 and 10.15 of `docs/project-notes.md`.

| Part | Status |
|---|---|
| `ball.py`: ball images in a crop, sub-pixel centres | Built; tested on simulated frames only |
| `stereo.py`: pair images between cameras, 3D positions | Built |
| `launch.py`: speed, launch angle, direction; a putt's speed, direction and slowing | Built |
| `spin.py`: spin rate and axis from the marks on the ball | Built; any asymmetric markings, no pattern knowledge needed |
| `club.py`: club speed, path and attack angle from the head's outline; the face angle estimated | Built without stickers; measured on the simulator's plain club head only |
| `pipeline.py`: shot bundle to shot result | Built for ball launch, spin and club |
| `service.py`: receives bundles from the Pi, saves them, sends results on | Built; tested with the capture daemon on the simulated rig |
| `sinks/opengolfsim.py`: OpenGolfSim output (Developer API, TCP port 3111) | Built. The real app takes its shots and both signs are confirmed by eye (2026-12-13) |
| `sinks/gspro.py`: GSPro Open Connect v1 | Built against a stand-in; off by default; not tried on GSPro |
| `viewer.py`, `web/index.html`: the replay page | Built: numbers and a slow-motion impact clip in a window of its own |
| `setup.py`, `web/setup.html`: the Setup page | Built: live view, guided calibration, ball check and health. Has only seen the simulator's pictures |
| `ballcheck.py`: balls lying still on the mat | Built; used by the Setup page and `kestrel-check-ball` |

Nothing here has seen a real camera frame yet. Accuracy figures in the project notes are from the simulator.

## Commands

```
uv run kestrel-service                    # connect to the Pi ([unit] in the config) until Ctrl+C; opens the replay window
uv run kestrel-analyse shot.kshot         # measure one saved shot bundle
uv run kestrel-analyse shot.kshot --send  # ...and send the result to OpenGolfSim
uv run --group package kestrel-app --data captures/appdata   # the installed app, from a source tree
```

To connect to a real unit without typing its key each time, copy `.env.example` to `.env` in the repo root (git ignores it) and fill it in. `kestrel-service` reads it from the folder it is started in. Options on the command line win over `KESTREL_*` environment variables, which win over `.env`, which wins over `config/analysis.toml`. With a `.env` in place, use `kestrel-service --no-env` for the simulated rig.

`kestrel-app` (`app.py`) is what the Windows installer installs: the same service with an icon by the clock, keeping its settings, calibration, captures and log in `%LOCALAPPDATA%\kestrel` and not beside the program. See [`packaging/`](../packaging/README.md).

Both use the unit's calibration file, by default `config/calibration.json` (`--calibration` overrides). For the simulated rig, write one with `uv run kestrel-sim calibration --out config/calibration.json`. `kestrel-service` also starts without one: no shot can be measured until the Setup page has made a calibration and installed it, or a file has been put in place. A service with no calibration looks for the file again when a capture unit connects and when a shot arrives, so that needs no restart. A calibration that is in use is replaced only through the Setup page.

The service keeps every bundle it receives in `captures/shots/` as `<shot id>.kshot`, with the result beside it as `<shot id>.result.json`, so any shot can be measured again later.

## The replay page

`kestrel-service` also serves a page at `http://127.0.0.1:5379/` and opens it in a bare Edge or Chrome window, at the position and size set under `[viewer]` in `config/analysis.toml`. It is one window that stays open; it changes when a shot arrives.

- Top line: ready or not, the club selected in the simulator, the time of the shot.
- The numbers: ball speed, launch angle, direction, spin and spin axis as measured, and the carry the simulator reports once the ball has landed.
- Under them, when the club was measured: club speed, smash factor, path, face and attack angle. The face is marked "est.": it is worked out, not seen.
- The film: the impact clip the capture unit sends after each shot, looping about 49 times slower than life. Click it to pause, use the arrow keys to step a frame, and pick an earlier shot from the row along the bottom.
- A shot that could not be measured, or was too doubtful to send to the simulator, says why.

The window closes itself when the service stops. If the service dies, the window stays, says so, and carries on by itself when the service is back. Set `open_window = false` to open the address in a browser of your own choosing instead. The page has no login and changes nothing; it listens on this PC only unless `host` is changed.

The films need the capture daemon (`kestrel-capture`, on the Pi or on simulated cameras); a shot sent with `kestrel-sim send` has numbers but no film.

## The Setup page

`http://127.0.0.1:5379/setup`, linked from the replay page. It is for setting the unit up and calibrating it (project notes sections 9 and 10.11a), and needs the capture daemon connected.

**Start setup mode** switches the cameras to the full sensor and shows both a few times a second. No shots are taken while it is on; **Back to golf** ends it, and so does leaving no Setup page open for 10 minutes.

| Step | What you do | What the page does |
|---|---|---|
| Live view | Aim, focus, check the lighting | Draws the capture strip, target line, rest point and ready zone; shows sharpness in the blue box at the ball's spot (turn the focus ring until it peaks), brightness, clipping and evenness. Click a picture to move the box there and see it full size. With no calibration it draws guides from the design and, with the board on the laser cross, says how far off the aim is |
| 1 · Board views | Hold the board up, tilted and raised, somewhere new each time | Finds the board, takes each view by itself once it is still, marks where it has not been seen yet |
| 2 · Board on the mat | Lay the board on the laser cross and line; take the room view; solve | Solves, shows the errors against 0.3 px, and installs on this PC and the Pi when you say so |
| 3 · Ball check | Take the empty mat, put a ball on the cross, measure | Height against 21.3 mm, position, and the distance between two balls. A map of how much ball flight each spot on the mat would give, and the best spot |

The aiming guides use the design's geometry: set `height_mm` under `[placement]` in `config/analysis.toml` to the real height of the lenses. The geometry is in `placement.py`.

After a bump, only step 2 is needed: take the room view and choose **Solve the room only**. The calibration that was in use is kept in `config/calibration-history/`. The pictures go to `captures/calibration/<date-time>/`, in the format `kestrel-calibrate` reads, so a session can be solved again from the command line.

Changes are taken only from the PC that runs the service, unless `remote = true` under `[setup]` in `config/analysis.toml`; there is no login. Other devices that can reach the page can watch.

To try it without hardware, move `config/calibration.json` out of the way (or point both programs at files that do not exist yet), then:

```
uv run kestrel-service
uv run kestrel-capture --session empty    # simulated unit with no calibration
```

Open the Setup page and start setup mode. The simulated rig holds up the board, lays it on the mat and puts a ball down as each step asks for it.

### Software updates

The health panel's Software tile shows this PC's release and the capture unit's (`update.py`; project notes 10.16). When they differ, a button sends the unit the release bundle this PC holds: the installed app's `pi` folder, or `dist/` in a source tree after `uv run kestrel-pi-bundle`. The unit installs it, restarts, and goes back by itself if the new release cannot reach this PC. It works only for a unit whose daemon was started by the kestrel launcher. "Look for a newer release" asks GitHub for a newer release of this app and, in the installed app, runs its installer. Settings are under `[update]` in `config/analysis.toml`. Nothing is signed.

## Club data

There are no stickers on the club. With a full shot the capture unit sends reduced pictures of the ground behind the ball for the last frames before impact, and of the same ground before the swing. `club.py` subtracts the one from the other, keeps the head (the shaft is thin and is dropped), and follows it from frame to frame in both cameras.

- **Measured:** club speed and path, and with them the smash factor.
- **Measured roughly, when the head is seen in three or more frames:** attack angle, to a few degrees on a bare head (the page shows it as "≈"). A head faster than about 40 m/s (90 mph) is in view for two frames only, and the height change between two frames is too uncertain to report (`attack_min_steps` under `[club]` in `config/analysis.toml`).
- **Estimated:** the face angle, from the path and the direction the ball started in (`face_share`: the ball is taken to start 80 % of the way from the path to the face). The result says so (`face_estimated`).
- **Not measured:** anything for a putt; loft, lie, where on the face the ball was struck.

A club that cannot be followed, or whose speed does not go with the ball's, is left out of the result with a flag (`club_not_measured`, `club_unclear`); the ball's numbers are sent as usual. Club data is shown on the replay page and goes to GSPro (`club_data`, `estimated_face` under `[sinks.gspro]`). OpenGolfSim's API has no place for it.

On the simulator's bare head, speed is within about 1 % and path within half a degree (project notes 10.9). That head is a plain bright slab. How a real one looks under the strobe is not known yet, so expect this to need work on the first recorded swings.

## Trying the whole PC side without hardware

In three terminals:

```
uv run kestrel-sim ogs-server                         # stand-in for OpenGolfSim (skip if the real app is running)
uv run kestrel-service
uv run kestrel-sim send --mph 150 --vla 13 --hla -2   # stand-in for the Pi: waits for the service, then sends a shot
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

