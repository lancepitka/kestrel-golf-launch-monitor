# sim

Simulated rig for development without hardware. Python package `kestrel.sim`, command `kestrel-sim`.

Each piece of hardware gets a stand-in that the real code talks to through the same interface. See section 10.12 of `docs/project-notes.md`.

| Stand-in | Replaces | Status |
|---|---|---|
| `ogs_server.py` | OpenGolfSim's Developer API | Built |
| `gspro_server.py` | GSPro's Open Connect listener, as the protocol is described (not GSPro's actual behaviour) | Built |
| `shot.py`, `patterns.py`, `render.py` | Ball in flight, ball markings, lenses, sensor, strobe | Built |
| `club.py` | A club head arriving, striking and following through. A flat plate, a strip for the shaft, two dot stickers | Built as a placeholder: its look is a guess |
| `rig.py` | The ceiling unit's geometry, as designed and as (imperfectly) built | Built |
| `bundles.py` | A shot bundle, rendered directly without running the capture daemon | Built |
| `fake_pi.py` | The capture daemon's link to the PC, for testing the analysis service alone | Built |
| `world.py` | The mat over time: balls put down, struck and taken away, on a clock the cameras and the board share | Built |
| `camera.py` | A Daheng MER2 as the capture daemon sees it: triggered frames, FrameID, timestamps, a buffer that overflows | Built |
| `controller.py` | The STM32 control board, speaking the real serial protocol byte for byte | Built |
| `backend.py` | The above assembled as the capture daemon's hardware, with a scripted practice session | Built |
| `board.py` | The calibration captures: the ChArUco board held up to the cameras and laid on the mat, full sensor | Built |
| `still.py` | Balls lying still on the mat, for checking a calibration | Built |

```
uv run kestrel-sim ogs-server                              # listen on 127.0.0.1:3111 and print what arrives
uv run kestrel-sim shot --mph 150 --vla 13 --out shot.kshot   # render one shot to a bundle file
uv run kestrel-sim shot --mode putt --speed 2.5 --hla 1 --out putt.kshot   # a putt: the ball rolls on the mat
uv run kestrel-sim send --mph 150 --vla 13                 # render a shot; send it once kestrel-service connects
uv run kestrel-sim calibration --out config/calibration.json  # the simulated unit's true calibration, written directly
uv run kestrel-sim calibration-session --out captures/calib   # the board captures, for kestrel-calibrate to solve
uv run kestrel-sim still --at 0 0 200 50 --out captures/still # balls at rest (x y pairs, mm), for kestrel-check-ball
```

To run the real capture daemon on the simulated cameras and control board, use `uv run kestrel-capture` (see [`capture/README.md`](../capture/README.md)). `[session]` in `config/sim.toml` sets what happens on the mat.

`shot` and `send` take `--speed` (m/s) or `--mph`, `--vla`, `--hla` (positive = left), `--spin`, `--axis` (positive = curves left), `--mode double|single|putt`, `--pattern`, `--seed`, and `--club` to draw the club head with the shot.

## What is simulated

- The renderer draws from a rig that is deliberately **off the design geometry** (a few mm and a few tenths of a degree, plus lens distortion; `[rig_errors]` in `config/sim.toml`). `kestrel-sim calibration` writes that true geometry; add `--nominal` for the design geometry. Analysing with the nominal file shows what an uncalibrated unit would do: the shot is rejected.
- `kestrel-sim calibration-session` renders what a calibration needs instead: the board (white paper, black toner, lit by the strobe) tilted and raised in about 20 poses, then flat on the mat, as full-sensor images from both cameras. `kestrel-calibrate` has to recover the true geometry from those images alone. `--room-offset` and `--room-yaw` lay the board down carelessly. `[board_views]` in `config/sim.toml` sets the poses.
- Each frame is the sum of its flashes: the ball is drawn once per flash where it was at that instant, over a textured mat, with matte shading, a gloss highlight, marker dots that turn with the spin, motion blur, lens blur and sensor noise.
- **The club** (`club.py`, `[club]` in `config/sim.toml`) is drawn behind the ball, flash by flash: it comes in at ball speed / 1.4, meets the back of the ball at impact and carries on at 70 % of its speed; a putter stops 250 mm past the ball. Path, attack and face angles can be set, and it has two dot stickers on the top line (`dots = 0` for a bare head, which is what the club measurement has to cope with). Every shot of the real-time session has one (`club = true` under `[session]`). `SimWorld.swing` is a practice swing: the club passes and the ball stays. Nobody has seen a club under the strobe yet, so the plate's size and brightness are placeholders; the club is there so that capture and analysis meet a second moving object.
- A bundle holds what the capture daemon will send: crops around the ball for a few frames before impact and for the flight, one background crop per camera and, with a club, the reduced crops of its approach.
- Every bundle carries the ground truth in its `meta` (true launch, and the true centre of every ball image). Tests and the viewer use it; the analysis does not read it.

## The simulated cameras and control board

`SimWorld` holds the scene and a clock. `SimCamera` and `SimController` read the same clock, so a frame, its trigger and the board's telemetry for it always agree.

- **Stepped clock** (`ManualClock`), for tests. `world.advance(seconds, progress)` moves one frame period at a time and waits for the capture daemon to process each frame, so a test gives the same result on a slow machine as on a fast one. Tests script the mat with `place_ball`, `shoot`, `remove_ball` and `cover`.
- **Real-time clock** (`RealClock`), for `kestrel-capture`. Frames arrive at 2 x 488 a second. Rendering a shot takes a few seconds, so each ball and its flight are rendered first, in a helper process, and only then scheduled (`world.stage`, `world.play`). The simulator never makes a frame late, so any frame the daemon loses is the daemon's doing.
- **Faults to inject:** `drop_frame` (lost between camera and host; the FrameID skips), `miss_trigger` (the camera ignores a trigger; no FrameID skip, and the board reports no exposure), `trip_strobe` (overcurrent: the board latches a fault and the frames go dark), `cover` (something hides the ball).
- **Cameras** have their own clocks (offset and drift from the host), deliver a frame one period after its trigger, and drop frames when their 64-frame buffer is full, as a real camera does when the host falls behind. The buffer depth is a guess.
- **The control board** enforces the safety limits (flash at most 50 µs, period at least 2000 µs) whatever it is asked, and sends telemetry in batches. Where the project notes leave firmware behaviour open, its choices are listed in section 10.5 of the notes as proposals for the firmware.

`serve_tcp` in `controller.py` puts the simulated board on a TCP port. pyserial opens that as `socket://127.0.0.1:<port>`, which exercises the daemon's real serial code.

Not simulated: the golfer (hands, feet, shadow), a tee, USB throughput limits, camera start-up behaviour, and anything about gxipy itself.

The brightness, gloss, mat texture, blur and noise values are guesses until real frames exist. They are settings in `config/sim.toml` so they can be matched to the camera later.

The carry distance the stand-in OpenGolfSim reports is a drag-free estimate, not a ball-flight model.
