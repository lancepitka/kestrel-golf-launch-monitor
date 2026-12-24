"""The simulated mat and trigger train: what the simulated cameras and control board share.

The world has a clock, a scene (balls put down, struck, taken away) and the state of
the trigger train. The simulated control board starts and stops the triggers; the
simulated cameras ask what each triggered frame looks like.

Two clocks:
    RealClock    runs with the wall clock, so frames arrive at the real rate. For
                 trying the capture daemon live and for soak tests.
    ManualClock  only moves when told to. Tests step it one frame period at a time
                 and wait for the daemon in between, so a test does not depend on how
                 fast the machine is.

Frames are assembled from pieces rendered ahead of time: a small pool of noisy
pictures of the empty mat, the same with the ball at rest pasted in, and one frame
for each instant a struck ball is in view. Serving a frame is then a lookup.

Rendering a ball takes tens of milliseconds a frame, seconds for a shot. A world on
a stepped clock renders when a frame is first asked for, and the clock waits. A
world on a real-time clock cannot wait, so there a ball and its shot are rendered
first (`stage`, in a helper process so the camera threads keep their pace) and put
on the mat afterwards (`play`), which costs nothing.

Not modelled: the golfer, a ball bouncing on the mat. A club is drawn only for a shot
that is given one (kestrel.sim.club). A putt rolls (see ShotTruth); a ball or a club
that stops in view is shown for a few more frames and then is gone.
"""

import bisect
import math
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field

import numpy as np

from kestrel.protocol.messages import Timing
from kestrel.protocol.result import BallLaunch
from kestrel.protocol.workers import quiet_worker, stop_now

from .bundles import SimRig
from .config import SimConfig
from .render import Rect, intersect
from .shot import BALL_RADIUS_MM, ShotTruth, random_orientation

POOL = 8  # noisy copies of each still picture, served in turn
MAX_FLASHES = 2  # per frame
_MAX_FLIGHT_FRAMES = 600
_STOPPED_FRAMES = 12  # a putt at rest again is shown this long
_MAX_LEAD_FRAMES = 150  # an approaching club is drawn from at most this long before impact
_NO_LAUNCH = BallLaunch(velocity_mps=(0.0, 0.0, 0.0))


def ball_rect(sim: SimRig, camera: int, positions: list[np.ndarray]) -> Rect | None:
    """Box around the ball's images at `positions`, if any of it is in the strip."""
    cam = sim.truth.cameras[camera]
    boxes = []
    for position in positions:
        depth = float(cam.to_camera(position)[0, 2])
        if depth <= BALL_RADIUS_MM:
            continue
        u, v = cam.project(position[None])[0]
        reach = cam.K[0, 0] * BALL_RADIUS_MM / depth * 1.05 + 6
        boxes.append((u - reach, v - reach, u + reach, v + reach))
    if not boxes:
        return None
    x0 = math.floor(min(b[0] for b in boxes))
    y0 = math.floor(min(b[1] for b in boxes))
    x1 = math.ceil(max(b[2] for b in boxes))
    y1 = math.ceil(max(b[3] for b in boxes))
    return intersect((x0, y0, x1 - x0, y1 - y0), cam.strip_rect)


def render_rest(sim: SimRig, timing: Timing, rest_mm, orientation, seed) -> dict:
    """The ball at rest as each camera sees it: {camera: (rect, POOL noisy patches)}."""
    at_rest = ShotTruth(
        launch=_NO_LAUNCH, impact_time_s=math.inf, rest_mm=rest_mm, orientation=orientation
    )
    out = {}
    for camera in (0, 1):
        rect = ball_rect(sim, camera, [np.array(rest_mm)])
        if rect is None:
            continue
        rng = np.random.default_rng((*seed, camera))
        light, rect = sim.renderer.expose(camera, at_rest, 0, timing, rect)
        out[camera] = (rect, [sim.renderer.digitise(light, rng) for _ in range(POOL)])
    return out


def club_rect(sim: SimRig, camera: int, club, times) -> Rect | None:
    """Box around the club at `times`, if any of it is in the strip."""
    cam = sim.truth.cameras[camera]
    pixels = np.vstack([cam.project(corners) for t in times for corners, _ in club.polygons(t)])
    x0, y0 = np.floor(pixels.min(axis=0)).astype(int) - 6
    x1, y1 = np.ceil(pixels.max(axis=0)).astype(int) + 6
    return intersect((int(x0), int(y0), int(x1 - x0), int(y1 - y0)), cam.strip_rect)


def _join(a: Rect | None, b: Rect | None) -> Rect | None:
    if a is None or b is None:
        return a or b
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    return x0, y0, x1 - x0, y1 - y0


def club_lead_frames(sim: SimRig, timing: Timing, truth: ShotTruth, first: int) -> int:
    """How many frames before `first` the approaching club is already in view."""
    if truth.club is None:
        return 0
    lead = 0
    while lead < _MAX_LEAD_FRAMES:
        times = timing.flash_times_s(first - lead - 1)
        if all(club_rect(sim, camera, truth.club, times) is None for camera in (0, 1)):
            break
        lead += 1
    return lead


def render_flight(sim: SimRig, timing: Timing, truth: ShotTruth, first: int, seed) -> dict:
    """Every frame from `first` in which the struck ball, or its club, is in view:
    {(camera, frame index): (rect, patch)}."""
    out = {}
    for camera in (0, 1):
        rng = np.random.default_rng((*seed, camera))
        seen = False
        stopped = 0
        for index in range(first, first + _MAX_FLIGHT_FRAMES):
            times = timing.flash_times_s(index)
            positions = [truth.position(t) for t in times]
            ball = ball_rect(sim, camera, positions)
            rect = ball
            idle = truth.stopped(times[0])  # a putt that has come to rest, or a ball not struck
            if truth.club is not None:
                club = club_rect(sim, camera, truth.club, times)
                rect = _join(ball, club)
                passed = club is None and times[0] > truth.impact_time_s
                idle = (passed or truth.club.stopped(times[0])) and (idle or ball is None)
            if idle:
                stopped += 1
                if stopped > _STOPPED_FRAMES:
                    break  # nothing is moving any more: shown a little longer, then gone
            if rect is None:
                if seen or positions[0][0] > 3000.0 or positions[0][2] < -500.0:
                    break  # out of view for good
                continue
            seen = True
            light, rect = sim.renderer.expose(camera, truth, index, timing, rect)
            out[camera, index] = (rect, sim.renderer.digitise(light, rng))
    return out


_RENDERERS = {"rest": render_rest, "flight": render_flight}
_worker_sim: SimRig | None = None  # the helper process's own copy of the rig


def _worker_start(cfg: SimConfig) -> None:
    global _worker_sim
    # A daemon stopped the hard way must not leave this process behind, and a Ctrl+C
    # in the daemon's terminal must not end a render with a traceback.
    quiet_worker()
    _worker_sim = SimRig.build(cfg)
    for camera in (0, 1):
        _worker_sim.renderer.background(camera)


def _worker_ready() -> bool:
    return _worker_sim is not None


def _worker_render(kind: str, args: tuple) -> dict:
    return _RENDERERS[kind](_worker_sim, *args)


class ManualClock:
    real_time = False

    def __init__(self) -> None:
        self._now = 0
        self._moved = threading.Condition()

    def now_ns(self) -> int:
        return self._now

    def advance(self, ns: int) -> None:
        with self._moved:
            self._now += ns
            self._moved.notify_all()

    def wait_until(self, t_ns: int, timeout_s: float) -> bool:
        """Block until the clock reaches `t_ns`, for at most `timeout_s` real seconds."""
        with self._moved:
            return self._moved.wait_for(lambda: self._now >= t_ns, timeout_s)


class RealClock:
    real_time = True

    def __init__(self, speed: float = 1.0) -> None:
        self.speed = speed
        self._origin = time.monotonic_ns()

    def now_ns(self) -> int:
        return int((time.monotonic_ns() - self._origin) * self.speed)

    def wait_until(self, t_ns: int, timeout_s: float) -> bool:
        remaining = (t_ns - self.now_ns()) / self.speed / 1e9
        if remaining > 0:
            time.sleep(min(remaining, max(timeout_s, 0.0)))
        return self.now_ns() >= t_ns


@dataclass(frozen=True)
class Run:
    """One stretch of the trigger train, from START to STOP. Frame 0 fires at `t0_ns`."""

    id: int
    t0_ns: int
    period_ns: int
    timing: Timing | None  # None before the first start
    stopped_ns: int | None = None

    @property
    def running(self) -> bool:
        return self.timing is not None and self.stopped_ns is None

    def trigger_ns(self, index: int) -> int:
        return self.t0_ns + index * self.period_ns


@dataclass
class SimShot:
    """Ground truth for one simulated shot."""

    launch: BallLaunch
    impact_ns: int  # world time
    rest_mm: tuple[float, float, float]
    drag_cd: float
    orientation: np.ndarray  # body -> room while the ball lay at rest
    called_off: bool = False  # it was never struck: see SimWorld.start_triggers
    roll_decel_mps2: float | None = None  # set for a putt: see ShotTruth
    club: object = None  # a ClubTruth, if the shot is drawn with its club
    missed: bool = False  # a practice swing: the ball was not touched


@dataclass
class Staged:
    """A ball, and perhaps its shot, rendered before it is put on the mat."""

    offset_mm: tuple[float, float]
    orientation: np.ndarray
    rest: dict  # (camera, flashes) -> frames of the ball lying still
    launch: BallLaunch | None = None
    drag_cd: float = 0.25
    roll_decel_mps2: float | None = None
    club: object = None
    timing: Timing | None = None  # the trigger timing the flight was rendered for
    phase_ns: int = 0  # the impact comes this long after a trigger
    first: int = 0  # the first frame, counted from that trigger, to show the ball moving
    flight: dict = field(default_factory=dict)  # (camera, frames after that trigger) -> frame


@dataclass
class _Epoch:
    """What lies on the mat from `start_ns` until the next epoch begins."""

    number: int
    start_ns: int
    rest_mm: tuple[float, float, float] | None  # None: no ball
    orientation: np.ndarray | None = None
    shot: SimShot | None = None
    rest_pools: dict = field(default_factory=dict)  # (camera, flashes) -> frames
    flight_run: int | None = None  # the run `flight` was rendered for
    flight: dict = field(default_factory=dict)  # (camera, frame index) -> frame
    first_flight: int = 0
    staged: Staged | None = None  # where the shot's pictures came from, if rendered ahead
    lock: threading.Lock = field(default_factory=threading.Lock)  # one render of it at a time


class SimWorld:
    def __init__(self, sim: SimRig, clock=None, *, seed: int = 0) -> None:
        self.sim = sim
        self.clock = clock if clock is not None else ManualClock()
        self.shots: list[SimShot] = []
        self._seed = seed
        self._rng = np.random.default_rng(seed)
        self._lock = threading.RLock()  # the scene and the run
        self._bake_lock = threading.Lock()  # one picture is put together at a time
        self._rendering = 0  # renders in progress, here or in the helper process
        self._stagings = 0
        self._workers: ProcessPoolExecutor | None = None
        self._epochs = [_Epoch(number=0, start_ns=-1, rest_mm=None)]
        self._covers: list[tuple[int, int, float]] = []  # start, end, brightness
        self._faults: list[tuple[int, int, str]] = []  # time, camera, kind
        self._trip_ns: int | None = None
        self._run = Run(
            id=0, t0_ns=0, period_ns=round(sim.cfg.timing.period_us * 1000), timing=None
        )
        self._pools: dict[tuple[int, int], list[np.ndarray]] = {}
        self._scene = None

    @property
    def scene(self):
        """What the cameras see in setup mode (scene.py). Built when first asked for."""
        with self._lock:  # camera threads and the daemon may ask at the same moment
            if self._scene is None:
                from .scene import SetupScene

                self._scene = SetupScene(self.sim, seed=self._seed)
            return self._scene

    # ------------------------------------------------------------------ clock and scene

    @property
    def time_s(self) -> float:
        return self.clock.now_ns() / 1e9

    def _at(self, at_s: float) -> int:
        at_ns = round(at_s * 1e9)
        if at_ns < self.clock.now_ns():
            raise ValueError(f"{at_s:.3f} s is already in the past (now {self.time_s:.3f} s)")
        return at_ns

    def _add_epoch(self, epoch: _Epoch) -> None:
        starts = [e.start_ns for e in self._epochs]
        self._epochs.insert(bisect.bisect_right(starts, epoch.start_ns), epoch)
        # Forget scenes that ended a while ago; their frames take memory.
        horizon = self.clock.now_ns() - 5_000_000_000
        while len(self._epochs) > 2 and self._epochs[1].start_ns < horizon:
            self._epochs.pop(0)

    def place_ball(
        self,
        at_s: float,
        offset_mm: tuple[float, float] = (0.0, 0.0),
        *,
        staged: Staged | None = None,
    ) -> None:
        """Put a ball on the mat, `offset_mm` (x, y) from the rest point, in place of any there.

        With `staged`, it is the ball rendered ahead by `stage`, where that put it.
        """
        with self._lock:
            if staged is not None:
                offset_mm = staged.offset_mm
            epoch = _Epoch(
                number=self._epochs[-1].number + 1,
                start_ns=self._at(at_s),
                rest_mm=(offset_mm[0], offset_mm[1], BALL_RADIUS_MM),
                orientation=random_orientation(self._rng) if staged is None else staged.orientation,
            )
            if staged is not None:
                epoch.rest_pools.update(staged.rest)
            self._add_epoch(epoch)

    def remove_ball(self, at_s: float) -> None:
        with self._lock:
            self._add_epoch(
                _Epoch(number=self._epochs[-1].number + 1, start_ns=self._at(at_s), rest_mm=None)
            )

    def shoot(
        self,
        at_s: float,
        launch: BallLaunch,
        *,
        drag_cd: float = 0.25,
        roll_decel_mps2: float | None = None,
        club=None,
        missed: bool = False,
    ) -> SimShot:
        """Strike the ball that is on the mat at `at_s`. With `roll_decel_mps2` it is a putt.

        `club`, a ClubTruth, is drawn arriving and following through; its own impact
        time and ball position are replaced by this shot's.
        """
        with self._lock:
            impact_ns = self._at(at_s)
            epoch = self._epoch_at(impact_ns)
            if epoch.rest_mm is None or epoch.shot is not None:
                raise ValueError(f"there is no ball at rest to strike at {at_s:.3f} s")
            shot = SimShot(
                launch=launch,
                impact_ns=impact_ns,
                rest_mm=epoch.rest_mm,
                drag_cd=drag_cd,
                orientation=epoch.orientation,
                roll_decel_mps2=roll_decel_mps2,
                club=club,
                missed=missed,
            )
            epoch.shot = shot
            epoch.flight_run = None
            self.shots.append(shot)
            return shot

    def stage(
        self,
        offset_mm: tuple[float, float] = (0.0, 0.0),
        launch: BallLaunch | None = None,
        *,
        drag_cd: float = 0.25,
        orientation: np.ndarray | None = None,
        roll_decel_mps2: float | None = None,
        club=None,
    ) -> Staged:
        """Render a ball lying at `offset_mm`, and its flight if `launch` is given.

        Nothing on the mat changes. This takes seconds; `place_ball(staged=)`,
        `shoot_staged` and `play` then take none. The flight is rendered for the
        trigger timing in use now, with the impact at a random point in the frame
        period. When the shot is scheduled, the impact moves to the nearest such
        point, which is less than one frame period away.
        """
        run = self._run
        if run.timing is None:
            raise RuntimeError("stage() needs the triggers to have been started once")
        timing = run.timing
        with self._lock:
            self._stagings += 1
            number = 500_000 + self._stagings
            if orientation is None:
                orientation = random_orientation(self._rng)
            phase_ns = int(self._rng.integers(0, run.period_ns))
        rest_mm = (offset_mm[0], offset_mm[1], BALL_RADIUS_MM)
        staged = Staged(offset_mm=(offset_mm[0], offset_mm[1]), orientation=orientation, rest={})
        for flashes in range(1, MAX_FLASHES + 1):  # so a change of flash mode costs nothing
            patches = self._render(
                "rest",
                self._still_timing(run, flashes),
                rest_mm,
                orientation,
                (self._seed, number, flashes),
            )
            for camera in (0, 1):
                empties = self._empty_pool(camera, run, flashes)
                if camera in patches:
                    rect, noisy = patches[camera]
                    staged.rest[camera, flashes] = [
                        self._paste(camera, base, rect, pixels)
                        for base, pixels in zip(empties, noisy, strict=True)
                    ]
                else:
                    staged.rest[camera, flashes] = empties
        if launch is not None:
            last_flash_ns = round((timing.flash_offsets_us[-1] + timing.flash_width_us) * 1000)
            staged.launch, staged.drag_cd, staged.timing = launch, drag_cd, timing
            staged.roll_decel_mps2, staged.club = roll_decel_mps2, club
            staged.phase_ns = phase_ns
            staged.first = (phase_ns - last_flash_ns) // run.period_ns + 1
            truth = ShotTruth(
                launch=launch,
                impact_time_s=phase_ns / 1e9,
                rest_mm=rest_mm,
                orientation=orientation,
                drag_cd=drag_cd,
                roll_decel_mps2=roll_decel_mps2,
            ).with_club(club)
            staged.first -= club_lead_frames(self.sim, timing, truth, staged.first)
            patches = self._render("flight", timing, truth, staged.first, (self._seed, number, 7))
            empties = [
                self._empty_pool(camera, run, len(timing.flash_offsets_us)) for camera in (0, 1)
            ]
            staged.flight = {
                (camera, k): self._paste(camera, empties[camera][k % POOL], rect, pixels)
                for (camera, k), (rect, pixels) in patches.items()
            }
        return staged

    def shoot_staged(self, at_s: float, staged: Staged) -> SimShot | None:
        """Strike the ball on the mat at about `at_s`, with the flight `stage` rendered for it.

        Returns None, and does nothing, if the triggers are not running with the
        timing the flight was rendered for.
        """
        if staged.launch is None:
            raise ValueError("this ball was staged without a shot")
        with self._lock:
            run = self._run
            if not run.running or run.timing != staged.timing:
                return None
            impact_ns = self._at(at_s)
            epoch = self._epoch_at(impact_ns)
            if epoch.rest_mm is None or epoch.shot is not None:
                raise ValueError(f"there is no ball at rest to strike at {at_s:.3f} s")
            if epoch.rest_mm[:2] != staged.offset_mm or epoch.orientation is not staged.orientation:
                raise ValueError("the ball on the mat is not the one this shot was staged for")
            shot = SimShot(
                launch=staged.launch,
                impact_ns=impact_ns,
                rest_mm=epoch.rest_mm,
                drag_cd=staged.drag_cd,
                orientation=epoch.orientation,
                roll_decel_mps2=staged.roll_decel_mps2,
                club=staged.club,
            )
            epoch.shot, epoch.staged = shot, staged
            self._fit_flight(epoch, run)
            self.shots.append(shot)
            return shot

    def play(self, staged: Staged, at_s: float, address_s: float) -> SimShot | None:
        """Put a staged ball down at `at_s` and strike it `address_s` later.

        Returns None, and does nothing, if the triggers have changed since it was staged.
        """
        with self._lock:
            run = self._run
            if not run.running or run.timing != staged.timing:
                return None
            self.place_ball(at_s, staged=staged)
            return self.shoot_staged(at_s + address_s, staged)

    def _fit_flight(self, epoch: _Epoch, run: Run) -> None:
        """Give a staged flight's frames this run's frame numbers, moving the impact to suit."""
        staged, shot = epoch.staged, epoch.shot
        # The first trigger that puts the impact, at the staged phase, no earlier than asked.
        n = max(0, -((run.t0_ns + staged.phase_ns - shot.impact_ns) // run.period_ns))
        shot.impact_ns = run.t0_ns + n * run.period_ns + staged.phase_ns
        epoch.flight = {(camera, n + k): frame for (camera, k), frame in staged.flight.items()}
        epoch.first_flight = n + staged.first
        epoch.flight_run = run.id

    def cover(self, at_s: float, duration_s: float, level_dn: float = 120.0) -> None:
        """Something flat and grey hides the rest area for a while: a crude hand or club head."""
        with self._lock:
            start = self._at(at_s)
            self._covers.append((start, start + round(duration_s * 1e9), level_dn))

    def swing(self, at_s: float, club) -> SimShot:
        """A practice swing: `club` passes the ball at `at_s` and the ball stays where it is.

        Give the club an `offset_mm` to say where it passes. The ball cannot be struck
        afterwards without being put down again.
        """
        return self.shoot(at_s, _NO_LAUNCH, club=club, missed=True)

    def drop_frame(self, camera: int, at_s: float) -> None:
        """The frame exposed at `at_s` is lost between the camera and the host."""
        with self._lock:
            self._faults.append((self._at(at_s), camera, "drop"))

    def miss_trigger(self, camera: int, at_s: float) -> None:
        """The camera ignores the trigger at `at_s`: no exposure, no frame."""
        with self._lock:
            self._faults.append((self._at(at_s), camera, "miss"))

    def trip_strobe(self, at_s: float) -> None:
        """The strobe's overcurrent comparator trips at `at_s`: no light until it is cleared."""
        with self._lock:
            self._trip_ns = self._at(at_s)

    def clear_trip(self) -> None:
        with self._lock:
            self._trip_ns = None

    def tripped(self) -> bool:
        trip = self._trip_ns
        return trip is not None and self.clock.now_ns() >= trip

    def _epoch_at(self, t_ns: int) -> _Epoch:
        starts = [e.start_ns for e in self._epochs]
        return self._epochs[max(0, bisect.bisect_right(starts, t_ns) - 1)]

    # ------------------------------------------------------------------ trigger train

    @property
    def run(self) -> Run:
        return self._run

    def start_triggers(self, timing: Timing) -> Run:
        """Begin a new run. The first trigger fires one frame period from now.

        A shot rendered ahead and not yet struck is fitted to the new run. If the
        timing has changed its pictures are no use: it is called off (the ball stays
        where it lies, `SimShot.called_off` is set) for whoever scheduled it to redo.
        """
        with self._lock:
            period_ns = round(timing.period_us * 1000)
            run = self._run = Run(
                id=self._run.id + 1,
                t0_ns=self.clock.now_ns() + period_ns,
                period_ns=period_ns,
                timing=timing,
            )
            for epoch in self._epochs:
                shot = epoch.shot
                if shot is None or epoch.staged is None or shot.impact_ns <= run.t0_ns:
                    continue
                if epoch.staged.timing == timing:
                    self._fit_flight(epoch, run)
                else:
                    shot.called_off = True
                    self.shots.remove(shot)
                    epoch.shot = epoch.staged = None
                    epoch.flight, epoch.flight_run = {}, None
            return run

    def stop_triggers(self) -> None:
        with self._lock:
            run = self._run
            if run.running:
                self._run = Run(run.id, run.t0_ns, run.period_ns, run.timing, self.clock.now_ns())

    def frames_issued(self, run: Run | None = None) -> int:
        """How many triggers of the run have fired."""
        run = run or self._run
        if run.timing is None:
            return 0
        end = self.clock.now_ns() if run.stopped_ns is None else run.stopped_ns
        return 0 if end < run.t0_ns else (end - run.t0_ns) // run.period_ns + 1

    def fault(self, camera: int, run: Run, index: int) -> str | None:
        """An injected fault for one camera's frame: "drop", "miss" or None."""
        if not self._faults:
            return None
        start = run.trigger_ns(index)
        for at_ns, cam, kind in self._faults:
            if cam == camera and start <= at_ns < start + run.period_ns:
                return kind
        return None

    def exposure_delay_us(self, camera: int, run: Run, index: int) -> float | None:
        """Trigger edge to exposure start. None if the camera did not expose that frame."""
        if self.fault(camera, run, index) == "miss":
            return None
        cfg = self.sim.cfg.camera
        # A fixed scramble of (run, camera, frame), so the camera and the control board agree.
        h = (run.id * 0x9E3779B1 + camera * 0x85EBCA77 + index * 0xC2B2AE3D) & 0xFFFFFFFF
        h ^= h >> 15
        h = (h * 0x2C1B3C6D) & 0xFFFFFFFF
        h ^= h >> 12
        return cfg.exposure_delay_us + cfg.exposure_jitter_us * (h / 0x100000000)

    def advance(self, seconds: float, progress=None, *, patience_s: float = 0.05) -> None:
        """Step a manual clock forward by whole frame periods while the triggers run.

        `progress` is a function returning a number that goes up as the frames are
        consumed, such as the capture daemon's count of frames processed. After each
        step this waits, up to `patience_s`, for it to go up, so the consumer and the
        world stay in step however slow the machine is. While the triggers are
        stopped the clock stands still and this waits for them to start.
        """
        if self.clock.real_time:
            raise RuntimeError("advance() needs a ManualClock")
        end = self.clock.now_ns() + round(seconds * 1e9)
        waited = 0.0
        while self.clock.now_ns() < end:
            if not self._run.running:
                time.sleep(0.002)
                waited += 0.002
                if waited > 10.0:
                    raise TimeoutError("the triggers did not start within 10 s")
                continue
            waited = 0.0
            before = progress() if progress else None
            self.clock.advance(self._run.period_ns)
            if progress:
                deadline = time.monotonic() + patience_s
                # Rendering a frame can take longer than the patience; that is not a stall.
                while progress() == before and (
                    time.monotonic() < deadline or self._rendering or self._bake_lock.locked()
                ):
                    time.sleep(0.0002)

    # ------------------------------------------------------------------ frames

    def _flashes(self, run: Run, trigger_ns: int) -> int:
        trip = self._trip_ns
        if run.timing is None or (trip is not None and trigger_ns >= trip):
            return 0
        return len(run.timing.flash_offsets_us)

    def _still_timing(self, run: Run, flashes: int) -> Timing:
        """Timing for a picture of something that is not moving: only the flash count matters."""
        offsets = tuple(run.timing.flash_offsets_us[:flashes])
        offsets += offsets[-1:] * (flashes - len(offsets))
        return Timing(
            period_us=run.timing.period_us,
            exposure_us=run.timing.exposure_us,
            flash_offsets_us=offsets,
            flash_width_us=run.timing.flash_width_us,
        )

    def _empty_pool(self, camera: int, run: Run, flashes: int) -> list[np.ndarray]:
        key = (camera, flashes)
        pool = self._pools.get(key)
        if pool is None:
            with self._bake_lock:
                pool = self._pools.get(key)
                if pool is None:
                    renderer = self.sim.renderer
                    rng = np.random.default_rng((self._seed, 1000 + camera, flashes))
                    light, _ = renderer.expose(camera, None, 0, self._still_timing(run, flashes))
                    pool = [_frozen(renderer.digitise(light, rng)) for _ in range(POOL)]
                    self._pools[key] = pool
        return pool

    def warm_up(self, timing: Timing) -> None:
        """Render the still pictures now, so the first frames are not late."""
        run = Run(id=0, t0_ns=0, period_ns=round(timing.period_us * 1000), timing=timing)
        for camera in (0, 1):
            for flashes in range(len(timing.flash_offsets_us) + 1):
                self._empty_pool(camera, run, flashes)

    def start_render_process(self) -> None:
        """Render balls in a helper process from now on. Returns once it is ready."""
        if self._workers is None:
            self._workers = ProcessPoolExecutor(
                max_workers=1, initializer=_worker_start, initargs=(self.sim.cfg,)
            )
            self._workers.submit(_worker_ready).result()

    def close(self) -> None:
        """Stop the helper process. A render it is in the middle of is given up."""
        workers, self._workers = self._workers, None
        if workers is not None:
            stop_now(workers)

    def _render(self, kind: str, *args) -> dict:
        self._rendering += 1
        try:
            if self._workers is not None:
                return self._workers.submit(_worker_render, kind, args).result()
            return _RENDERERS[kind](self.sim, *args)
        finally:
            self._rendering -= 1

    def _paste(self, camera: int, base: np.ndarray, rect: Rect, pixels: np.ndarray) -> np.ndarray:
        strip = self.sim.truth.cameras[camera].strip_rect
        frame = base.copy()
        x, y, w, h = rect
        frame[y - strip[1] : y - strip[1] + h, x - strip[0] : x - strip[0] + w] = pixels
        return _frozen(frame)

    def _rest_pool(self, epoch: _Epoch, camera: int, run: Run, flashes: int) -> list[np.ndarray]:
        pool = epoch.rest_pools.get((camera, flashes))
        if pool is None:
            empties = [self._empty_pool(cam, run, flashes) for cam in (0, 1)]
            with epoch.lock:
                if (camera, flashes) not in epoch.rest_pools:
                    patches = self._render(
                        "rest",
                        self._still_timing(run, flashes),
                        epoch.rest_mm,
                        epoch.orientation,
                        (self._seed, epoch.number, flashes),
                    )
                    for cam in (0, 1):
                        if cam in patches:
                            rect, noisy = patches[cam]
                            frames = [
                                self._paste(cam, base, rect, pixels)
                                for base, pixels in zip(empties[cam], noisy, strict=True)
                            ]
                        else:
                            frames = empties[cam]  # the ball is outside this camera's strip
                        epoch.rest_pools[cam, flashes] = frames
                pool = epoch.rest_pools[camera, flashes]
        return pool

    def shot_truth(self, shot: SimShot, run: Run | None = None) -> ShotTruth:
        """The shot in a run's own time, where frame 0's trigger is time zero."""
        run = run or self._run
        return ShotTruth(
            launch=shot.launch,
            impact_time_s=(shot.impact_ns - run.t0_ns) / 1e9,
            rest_mm=shot.rest_mm,
            orientation=shot.orientation,
            drag_cd=shot.drag_cd,
            roll_decel_mps2=shot.roll_decel_mps2,
            missed=shot.missed,
        ).with_club(shot.club)

    def _bake_flight(self, epoch: _Epoch, run: Run) -> None:
        """Render every frame in which the struck ball is in view, for this run's frame numbers."""
        timing = run.timing
        flashes = len(timing.flash_offsets_us)
        empties = [self._empty_pool(camera, run, flashes) for camera in (0, 1)]
        with epoch.lock:
            if epoch.flight_run == run.id:
                return
            last_flash_ns = round((timing.flash_offsets_us[-1] + timing.flash_width_us) * 1000)
            # The first frame with any light after impact.
            first = max(0, (epoch.shot.impact_ns - run.t0_ns - last_flash_ns) // run.period_ns + 1)
            truth = self.shot_truth(epoch.shot, run)
            first = max(0, first - club_lead_frames(self.sim, timing, truth, first))
            patches = self._render("flight", timing, truth, first, (self._seed, epoch.number, 7))
            epoch.flight = {
                (camera, index): self._paste(camera, empties[camera][index % POOL], rect, pixels)
                for (camera, index), (rect, pixels) in patches.items()
            }
            epoch.first_flight = first
            epoch.flight_run = run.id

    def prepare(self) -> None:
        """Render everything scheduled so far for the current run, ahead of its time."""
        run = self._run
        flashes = 0 if run.timing is None else len(run.timing.flash_offsets_us)
        if not flashes:
            return
        with self._lock:
            epochs = list(self._epochs)
        for epoch in epochs:
            if epoch.rest_mm is None:
                continue
            for camera in (0, 1):
                self._rest_pool(epoch, camera, run, flashes)
            if epoch.shot is not None and epoch.flight_run != run.id:
                self._bake_flight(epoch, run)

    def image(self, camera: int, run: Run, index: int) -> np.ndarray:
        """What `camera` captures on trigger `index` of `run`. Read-only; shared between calls."""
        trigger_ns = run.trigger_ns(index)
        flashes = self._flashes(run, trigger_ns)
        with self._lock:
            epoch = self._epoch_at(trigger_ns)
            covers = [c for c in self._covers if c[0] <= trigger_ns < c[1]] if self._covers else []
        if epoch.rest_mm is None or flashes == 0:
            frame = self._empty_pool(camera, run, flashes)[index % POOL]
        elif epoch.shot is None:
            frame = self._rest_pool(epoch, camera, run, flashes)[index % POOL]
        else:
            if epoch.flight_run != run.id:
                self._bake_flight(epoch, run)
            if index < epoch.first_flight:
                frame = self._rest_pool(epoch, camera, run, flashes)[index % POOL]
            else:
                frame = epoch.flight.get((camera, index))
                if frame is None and epoch.shot.missed:
                    frame = self._rest_pool(epoch, camera, run, flashes)[index % POOL]
                elif frame is None:
                    frame = self._empty_pool(camera, run, flashes)[index % POOL]
        if covers:
            frame = self._covered(camera, frame, covers[0][2], index)
        return frame

    def _covered(self, camera: int, frame: np.ndarray, level_dn: float, index: int) -> np.ndarray:
        cam = self.sim.truth.cameras[camera]
        strip = cam.strip_rect
        u, v = cam.project(np.array([[0.0, 0.0, BALL_RADIUS_MM]]))[0]
        rect = intersect((int(u) - 180, int(v) - 110, 300, 220), strip)
        if rect is None:
            return frame
        x, y, w, h = rect
        rng = np.random.default_rng((self._seed, 99, camera, index))
        patch = np.clip(np.rint(rng.normal(level_dn, 3.0, (h, w))), 0, 255).astype(np.uint8)
        return self._paste(camera, frame, rect, patch)


def _frozen(frame: np.ndarray) -> np.ndarray:
    frame.flags.writeable = False
    return frame
