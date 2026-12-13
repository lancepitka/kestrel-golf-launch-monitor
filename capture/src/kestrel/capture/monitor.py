"""Watches the mat frame by frame: ball placed, ball at rest, ball struck, shot cut out.

    EMPTY     no ball. Every few frames, look for one near the rest point.
    SETTLING  a ball is there but has not been still for long enough.
    READY     the ball is at rest. Every frame is compared with a reference picture.
    TRACKING  the ball was disturbed. Follow it until it leaves the view or the
              post-impact window ends (much longer in putting mode), then decide
              what happened:
                  seen flying by both cameras  -> a shot; build the bundle
                  still where it was           -> a false alarm (something passed over it)
                  neither                      -> it was moved or taken away

This class has no threads and no I/O: `process(index)` is called once per trigger
index, in order, after both cameras' frames for that index are in the rings (or are
known lost). That keeps it testable frame by frame.
"""

import enum
import logging
import math
from dataclasses import dataclass

import numpy as np

from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.messages import MODE_PUTT, Timing

from .config import CaptureConfig
from .detect import RestWatch, find_ball, leading_box, reduce
from .geometry import CameraView
from .ring import FrameRing, TelemetryLog
from .shot import RingOverrun, ShotWindow, build_bundle

log = logging.getLogger(__name__)


class State(enum.Enum):
    EMPTY = "empty"
    SETTLING = "settling"
    READY = "ready"
    TRACKING = "tracking"


@dataclass(frozen=True)
class StatusChanged:
    ready: bool
    ball_detected: bool


@dataclass(frozen=True)
class ShotCaptured:
    bundle: ShotBundle
    impact_index: int
    closed_index: int  # the frame at which the shot was cut


@dataclass(frozen=True)
class Disturbed:
    """The ball at rest was disturbed but no shot came of it."""

    reason: str
    impact_index: int


Event = StatusChanged | ShotCaptured | Disturbed


class BallMonitor:
    def __init__(
        self,
        rings: tuple[FrameRing, FrameRing],
        views: tuple[CameraView, CameraView],
        cfg: CaptureConfig,
        telemetry: TelemetryLog,
        *,
        calibration_id: str = "",
        shot_prefix: str = "shot",
    ) -> None:
        self.rings = rings
        self.views = views
        self.cfg = cfg
        self.telemetry = telemetry
        self.calibration_id = calibration_id
        self.shot_prefix = shot_prefix
        self.shots = 0
        self.false_alarms = 0
        self.state = State.EMPTY
        self.mode = cfg.modes.default
        self.timing = cfg.timing.timing(self.mode)
        self._reported = StatusChanged(ready=False, ball_detected=False)
        self._candidate: tuple[float, float] | None = None
        self._since = 0
        self._watch: RestWatch | None = None
        self._rest_px: tuple[tuple[float, float], tuple[float, float]] | None = None
        self._window: ShotWindow | None = None
        self._background: list[np.ndarray | None] = [None, None]
        self._ignore: list[tuple[slice, slice] | None] = [None, None]
        self._seen = [False, False]
        self._gone = [0, 0]
        self._lead: list[float | None] = [None, None]  # furthest downrange the ball has been
        self._step = [0.0, 0.0]  # most it has moved between two frames, strip pixels

    # ------------------------------------------------------------------ control

    def reset(self, mode: str, timing: Timing) -> list[Event]:
        """The trigger train was restarted: frame numbers begin again and nothing is known."""
        self.mode = mode
        self.timing = timing
        self._candidate = None
        self._watch = None
        self._window = None
        return self._enter(State.EMPTY)

    @property
    def ready(self) -> bool:
        return self.state is State.READY

    @property
    def ball_detected(self) -> bool:
        return self.state in (State.SETTLING, State.READY)

    def _frames(self, ms: float) -> int:
        return max(1, round(ms * 1000.0 / self.timing.period_us))

    def _enter(self, state: State) -> list[Event]:
        self.state = state
        status = StatusChanged(ready=self.ready, ball_detected=self.ball_detected)
        if status == self._reported:
            return []
        self._reported = status
        return [status]

    # ------------------------------------------------------------------ per frame

    def process(self, index: int) -> list[Event]:
        if self.state is State.TRACKING:
            return self._track(index)
        image = self.rings[0].image(index)
        if image is None:
            return []  # this frame never arrived from the watching camera
        if self.state is State.READY:
            if self._watch.changed(image) > self.cfg.impact.trigger_fraction:
                return self._begin_tracking(index)
            return []
        if index % max(1, self.cfg.ready.search_every):
            return []
        return self._look_for_ball(index, image)

    def _look_for_ball(self, index: int, image: np.ndarray) -> list[Event]:
        found = find_ball(image, self.views[0], self.cfg.ready)
        if found is None:
            self._candidate = None
            return self._enter(State.EMPTY)
        moved = self._candidate is None or (
            math.dist(found, self._candidate) > self.cfg.ready.still_px
        )
        if moved:
            self._candidate = found
            self._since = index
            return self._enter(State.SETTLING)
        if index - self._since < self._frames(self.cfg.ready.settle_ms):
            return []

        # Still for long enough. The other camera must see it too.
        other = self.rings[1].image(index)
        found_other = None if other is None else find_ball(other, self.views[1], self.cfg.ready)
        if found_other is None:
            return []
        watch = RestWatch(self.views[0], found, self.cfg.impact)
        for back in range(self.cfg.ready.reference_frames):
            earlier = self.rings[0].image(index - back)
            if earlier is not None:
                watch.add_reference(earlier)
        if not watch.finish_reference():
            return []
        self._watch = watch
        self._rest_px = (found, found_other)
        log.debug("ball at rest at %s / %s (frame %d)", found, found_other, index)
        return self._enter(State.READY)

    # ------------------------------------------------------------------ a disturbed ball

    def _begin_tracking(self, index: int) -> list[Event]:
        shot = self.cfg.shot
        oldest = max(ring.oldest for ring in self.rings)
        first = max(index - self._frames(shot.pre_impact_ms), oldest + 2, 0)
        self._window = ShotWindow(
            first=first, impact=index, last=index, boxes=({}, {}), rest_px=self._rest_px
        )
        # What each camera saw before anything moved, reduced for the tracker.
        for cam, ring in enumerate(self.rings):
            stack = []
            for i in range(first, index):
                image = ring.image(i)
                if image is not None:
                    stack.append(reduce(image, shot.track_scale))
                if len(stack) >= max(1, shot.background_frames):
                    break
            self._background[cam] = (
                np.rint(np.mean(stack, axis=0)).astype(np.int16) if stack else None
            )
            # Where the ball lies in that picture, in the reduced frame's pixels.
            view = self.views[cam]
            step = shot.track_scale
            reach = 1.2 * view.ball_radius_px + step
            u = self._rest_px[cam][0] - view.strip[0]
            v = self._rest_px[cam][1] - view.strip[1]
            self._ignore[cam] = (
                slice(max(0, int((v - reach) // step)), int((v + reach) // step) + 1),
                slice(max(0, int((u - reach) // step)), int((u + reach) // step) + 1),
            )
        self._seen = [False, False]
        self._gone = [0, 0]
        self._lead = [None, None]
        self._step = [0.0, 0.0]
        events = self._enter(State.TRACKING)
        return events + self._track(index)

    def _in_flight(self, cam: int, box) -> bool:
        view = self.views[cam]
        x, y, w, h = box
        dx = x + w / 2 + view.strip[0] - self._rest_px[cam][0]
        dy = y + h / 2 + view.strip[1] - self._rest_px[cam][1]
        along = dx * view.downrange[0] + dy * view.downrange[1]
        return along > self.cfg.shot.min_move_mm * view.px_per_mm

    def _track(self, index: int) -> list[Event]:
        shot = self.cfg.shot
        window = self._window
        window.last = index
        for cam, ring in enumerate(self.rings):
            image = ring.image(index)
            background = self._background[cam]
            if image is None or background is None:
                continue
            view = self.views[cam]
            forward = view.downrange[0] >= 0
            ball_px = 2 * view.ball_radius_px
            box = leading_box(
                reduce(image, shot.track_scale),
                background,
                shot.track_threshold_dn,
                shot.track_scale,
                ignore=self._ignore[cam],
                forward=forward,
                ball_px=ball_px,
                reach_px=self._reach(cam, ball_px),
            )
            if box is None:
                self._gone[cam] += 1
                continue
            # How far downrange the leading edge is. The ball only ever goes forward:
            # if the leader is suddenly further back, the ball has left the view and
            # this is the club behind it.
            lead = float(box[0] + box[2]) if forward else float(-box[0])
            before = self._lead[cam]
            if before is not None and self._seen[cam] and lead < before - ball_px:
                self._gone[cam] += 1
                continue
            if before is not None:
                self._step[cam] = max(self._step[cam], lead - before)
            self._lead[cam] = lead if before is None else max(before, lead)
            window.boxes[cam][index] = box
            if self._in_flight(cam, box):
                self._seen[cam] = True
                self._gone[cam] = 0
        left_view = all(self._seen) and all(g >= shot.gone_frames for g in self._gone)
        putting = self.mode == MODE_PUTT
        post_ms = self.cfg.putt.post_impact_ms if putting else shot.post_impact_ms
        if left_view or index - window.impact >= self._frames(post_ms):
            return self._close(index)
        return []

    def _reach(self, cam: int, ball_px: float) -> float:
        """How far back from the leading edge the ball's images in one frame can extend."""
        shot = self.cfg.shot
        offsets = self.timing.flash_offsets_us
        if len(offsets) < 2:
            return 1.4 * ball_px
        if self._step[cam] <= 0:
            return shot.max_crop_px - 2 * shot.crop_margin_px  # speed not known yet
        gap = (offsets[-1] - offsets[0]) / self.timing.period_us
        return 1.4 * ball_px + 1.25 * gap * self._step[cam]

    def _close(self, index: int) -> list[Event]:
        window = self._window
        self._window = None
        flying = [
            sum(self._in_flight(cam, box) for box in window.boxes[cam].values()) for cam in (0, 1)
        ]
        # Is the ball still where it was? Then whatever moved was not the ball: a
        # practice swing over it, a hand, a club waggled past it.
        image = self.rings[0].image(index)
        still_there = (
            image is not None and self._watch.changed(image) <= self.cfg.impact.trigger_fraction
        )
        if still_there:
            self.false_alarms += 1
            reason = "something passed over the ball; it has not moved"
            return [Disturbed(reason, window.impact), *self._enter(State.READY)]
        if min(flying) == 0:
            self._candidate = None
            reason = (
                "the ball left its place but only one camera saw it fly"
                if max(flying)
                else "the ball was moved or taken away"
            )
            return [Disturbed(reason, window.impact), *self._enter(State.EMPTY)]

        self._candidate = None
        self.shots += 1
        try:
            bundle = build_bundle(
                self.rings,
                self.views,
                self.telemetry,
                self.cfg.shot,
                window,
                shot_id=f"{self.shot_prefix}-{self.shots:04d}",
                mode=self.mode,
                timing=self.timing,
                calibration_id=self.calibration_id,
                meta={"flight_frames": flying},
                stride=self.cfg.putt.frame_stride if self.mode == MODE_PUTT else 1,
                club=self.cfg.club,
            )
        except RingOverrun as exc:
            log.error("shot lost: %s", exc)
            return [Disturbed(f"shot lost: {exc}", window.impact), *self._enter(State.EMPTY)]
        return [ShotCaptured(bundle, window.impact, index), *self._enter(State.EMPTY)]
