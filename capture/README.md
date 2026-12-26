# capture

Raspberry Pi 5 capture daemon. Python package `kestrel.capture`, commands `kestrel-capture` and `kestrel-grab`. See sections 2, 10.5, 10.6 and 10.7 of `docs/project-notes.md`.

It reads both cameras into RAM ring buffers, watches for a ball at rest, notices when it is struck, cuts the ball out of the frames around impact and sends the shot to the analysis service on the PC.

**Status:** built and tested against the simulated rig in `sim/`. The backend for the real cameras (`backends/galaxy.py`, Galaxy SDK / gxipy) has run on two real cameras on the Pi 5 (2026-12-23), but not yet with a control board to trigger them.

```
uv run kestrel-capture                          # simulated rig, a shot every 6 s, sent to kestrel-service
uv run kestrel-capture --session idle --duration 600   # soak: one ball left alone; exit code 1 if a frame is lost
uv run kestrel-capture --shots 3 --port 5399    # three shots, then an idle mat
uv run kestrel-capture --backend galaxy         # the real cameras and control board (not yet run with a board)
uv run kestrel-capture --shots 1 --record       # also keep the raw frames around each shot, in captures/raw/
uv run kestrel-capture --recording captures/raw/<shot id>   # play a recording back through the daemon
uv run kestrel-grab strip captures/still --name mat        # a still picture from each camera
uv run kestrel-grab strip captures/still --name ball --ball 20 -15   # simulated rig: with a ball put down first
```

Settings are in `config/capture.toml`. The daemon uses the unit's calibration file; for the simulated rig, write it once with `uv run kestrel-sim calibration --out config/calibration.json`. Without the file it still starts, takes no shots, and waits for the Setup page on the PC to make a calibration and send it (see [`analysis/`](../analysis/README.md)). With `--backend sim` (the default) no hardware is needed: simulated cameras deliver frames at the real rate (2 x 488 a second), a simulated control board answers the real serial protocol, and a scripted session puts balls on the mat and strikes them. `--session` chooses what happens on the mat: `range`, `idle` or `empty`.

## How it works

| File | What it does |
|---|---|
| `interfaces.py` | What the daemon needs from hardware: a `FrameSource` per camera and a `ByteLink` to the control board. The simulated rig and, later, the real one both provide these. |
| `controller.py` | Client for the control board's serial protocol (notes 10.5). `SerialLink` opens a real port or any pyserial URL. |
| `ring.py` | A ring buffer of frames per camera, indexed by trigger number, and the numbering of frames. |
| `detect.py` | Finding a ball at rest, and noticing that it has been disturbed. |
| `monitor.py` | The state machine: no ball, settling, ready, tracking a struck ball. No threads and no I/O, so it is tested on drawn frames. |
| `shot.py` | Cutting the crops for a shot bundle out of the ring buffers: the ball, the background, and the club's approach. |
| `link.py` | The TCP link to the analysis service, with reconnects. |
| `launcher.py` | On the Pi, what systemd starts: it runs the daemon from an installed release, and goes back to the release before if a new one cannot reach the PC. Standard library only. See [`packaging/`](../packaging/README.md). |
| `update.py` | Taking a new release from the PC over the link, checking it and installing it beside the running one for the launcher to start. |
| `daemon.py` | Threads and the main loop that tie the above together. |
| `lights.py` | The laser (GPIO21) and the red and green LED strips (PWM on GPIO12 and GPIO13), which the Pi drives itself: red while no ball is ready, green once one is, the laser on until a ball is ready. `[lights]` in `config/capture.toml`. Off the Pi, nothing is driven. |
| `geometry.py` | Where the rest point and a ball appear in each camera's strip, from the calibration file. NumPy only, so the Pi does not need OpenCV. |
| `backends/galaxy.py` | The Daheng cameras as `FrameSource`s, set up as notes 10.6 say, and the control board's serial port. Run on real cameras without a board. |
| `clip.py` | The impact replay clip: one camera's strip, reduced, sent to the PC after the shot for the replay page. |
| `record.py` | Keeping the raw strips around a shot: the recording's format, and copying it out of the ring buffers. |
| `backends/replay.py` | A recording played back as the hardware: two cameras and a stand-in control board. |
| `grab.py` | `kestrel-grab`: still pictures for calibration (`view`, `room`: the full sensor, into a session folder) and for the ball check (`strip`). |
| `setup.py` | Setup mode, for the Setup page on the PC: full-sensor stills a few times a second, and taking a calibration sent by the PC into use. The daemon only sends pictures; the PC does all the looking. |

**Frame numbering.** The trigger train is always started from stopped with the cameras already waiting, so the first frame from each camera is trigger 0. After that a frame's number advances by the camera timestamp difference in frame periods. That copes with a frame lost on the way to the host and with a trigger the camera ignored. The control board reports which triggers each camera really exposed. If a frame has been given the number of a trigger its camera never exposed, the numbering has slipped, and the daemon restarts the trigger train. This rests on two things that need checking on real cameras: the first frame after a start is always trigger 0, and camera timestamps are good to well under a frame period.

**Ready.** A ball is ready when both cameras see a bright disc of the right size near the rest point and it has not moved for 250 ms. The threshold adapts to the mat: at least 40 counts above the mat's median, and at least 5 times its spread.

**Impact.** Every frame, the square around the resting ball is compared with a reference picture. When enough of it has changed in either camera, the daemon reports "not ready" and follows the bright thing furthest downrange. If the ball is still there afterwards (a practice swing over it, a hand, a club waggle), the daemon goes back to ready. Otherwise, if what it followed got 50 mm from the rest point, it is a shot. If the ball is only gone or has moved, it starts looking again.

**Club in view.** The daemon does not know what a ball looks like once it is moving. It relies on the ball leading and the club following: `leading_box` in `detect.py` boxes what is furthest downrange, keeps to the rows around that leading edge and reaches back only as far as two flash images of the ball can be apart. The club head and shaft stay out of the crops, and the shot is closed when the ball has left the view even if the club is still crossing it. This has only met the simulator's club, whose look is a guess.

**Shot.** A shot is closed when the ball has been out of both views for three frames, or 60 ms after impact, whichever comes first. The bundle holds frames from 30 ms before impact: three crops of the ball at rest, a crop around the ball in every flight frame, and one averaged background crop per camera. A drive is sent about 35 ms after impact.

**Club crops.** The club is kept out of the ball crops, so a full shot carries its approach separately, for club data: the ground from 300 mm behind the ball to 30 mm past it, 110 mm to each side, at half size (`[club]` in the config). The daemon looks at the eight frames before impact, keeps those in which both cameras show something there, and sends at most four, spread from the earliest to the last, plus the same ground as it was 100 ms before impact. A driver head is in view for two frames, a chip for all four. They add a quarter to half a megabyte to a bundle. Nothing is sent unless that earlier ground was still and at least two frames show the club in both cameras.

**Flash mode.** The PC passes on the club selected in the golf simulator. Wedges get one flash per frame, everything else two (`[modes]` in the config). Changing mode restarts the trigger train. A putter switches to **putting mode**: one flash per frame at the usual frame rate, the ball followed for up to 600 ms instead of 60 (or until it has left both views), and only every 8th frame after impact sent to the PC (`[putt]` in the config). Lowering the frame rate for putts, which the notes allow, is not done.

**Faults.** A latched fault on the control board (the strobe's overcurrent trip) stops the daemon reporting ready. It is not cleared automatically, except once at startup. The PC can clear it with a `Config` message containing `clear_fault`.

## The replay clip

After each shot the daemon sends a short film of it for the replay page on the PC (`analysis/README.md`): camera 0's whole strip at half size, from 8 frames before impact to 16 after, 25 frames and about 4 MB. A putt is thinned to every Nth frame to stay within 32. It is cut from the ring after the shot bundle has gone, in the background, so it never delays the ball data. `[clip]` in `config/capture.toml` sets the camera, the reduction and the length, or turns it off. Not yet timed on the Pi.

## Raw recordings and replay

The shot sent to the PC holds only crops. With `--record` (or `[record] enabled = true`) the daemon also keeps the whole strips of both cameras, from 40 ms before impact until just after the shot is closed, in a folder per shot under `captures/raw/`: `recording.json` (frame numbers, camera timestamps, the board's telemetry, the timing and the calibration) and `cam0.raw`, `cam1.raw`. A drive is about 50 MB, a slow shot up to 75 MB. Nothing is deleted: recording stops, with a warning, when the folder reaches `max_total_mb`. The write happens after the shot has been sent and does not hold up the next one.

`kestrel-capture --recording <folder>` plays one back: the same frames at the same rate, with the same frame numbers, through the same daemon code. The first frame is repeated for half a second beforehand so that the daemon sees a ball at rest. A frame that was lost when the shot was captured is lost again. This is how real shots become regression tests once there are any; so far it has only replayed simulated ones.

## Still pictures: kestrel-grab

```
uv run kestrel-grab view captures/calib --serials <cam0> <cam1>   # first view of a new calibration session
uv run kestrel-grab view captures/calib                           # each further view: move the board, run again
uv run kestrel-grab room captures/calib                           # the board flat on the mat
uv run kestrel-grab strip captures/still --name mat               # the empty mat, capture strips
uv run kestrel-grab strip captures/still --name ball              # then with a ball on it
```

Each grab runs the strobe at 50 frames a second with one flash per frame, throws away five frames and averages the next four (`[grab]` in the config). `view` and `room` take the full sensor and build the folder `kestrel-calibrate solve` reads; camera 0 is the one left of the target line. `strip` needs the calibration file, which says where each camera's strip is, and feeds `kestrel-check-ball`.

On the simulated rig only `strip` works (the simulated cameras deliver strips; `kestrel-sim calibration-session` renders the full-sensor captures instead).

## Without a control board

`--no-board` (or `controller_port = "none"`) runs the real cameras with no control board, for focusing and aiming on the Setup page. No shots are taken. Run on the Pi 5 on 2026-12-26.

## Not done yet

- `--backend galaxy` with a control board: Line2 triggers at 488 fps, and the exposure signal back on Line3. What was checked without one is in project notes 10.6. It needs `gxipy` from the Galaxy SDK (`tools/pi-setup/README.md`) and `controller_port` set in `config/capture.toml`.
- Club crops for a putt: the putter stands over the ball from address, so there is no picture of the ground without it.
- Anything that leads the ball (a tee, a piece of mat) or a struck object that is not a ball is followed like a ball; the analysis has to reject it.
- Replay requests from the PC.
- Setup mode on real cameras: the change between the strip and the full sensor works (under 40 ms), and the live view has run on them. Focusing, the board and the ball check have not been tried.
- Putting has only met a simulated ball, alone or with the simulator's putter following it.
- Running on the Pi. The release bundle, the launcher and an update from the PC have been tried on 64-bit ARM Linux in a container, not on a Pi (project notes 10.16). The bundle does not hold the simulated rig, which needs OpenCV; to check that the Pi keeps up before the cameras are connected, use a source tree there.
- A lost reply from the control board is not asked for again. The link is to be a bare UART (`controller_baud`, 921 600 unless changed), which has no error checking of its own.
