"""The ready / impact / shot state machine, fed drawn frames one trigger at a time."""

import numpy as np
import pytest

from kestrel.capture.config import CaptureConfig
from kestrel.capture.interfaces import CameraFrame
from kestrel.capture.monitor import BallMonitor, Disturbed, ShotCaptured, State, StatusChanged
from kestrel.capture.ring import FrameRing, TelemetryLog
from kestrel.capture.shot import RingOverrun, _cut, flight_rect, rest_rect
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL

REST = (200.0, 420.0)
PERIOD_NS = 2_050_000
SPEED_PX = 45.0  # ball travel per frame once struck
IMPACT = 60  # first frame in which the ball has moved


class Bench:
    """A monitor with two rings, and a way to push frames through it."""

    def __init__(self, scene, **overrides) -> None:
        self.scene = scene
        self.cfg = CaptureConfig()
        self.cfg.ready.settle_ms = 40.0  # 20 frames, to keep the tests short
        self.cfg.ready.search_every = 4
        for name, value in overrides.items():
            section, field = name.split("__")
            setattr(getattr(self.cfg, section), field, value)
        self.rings = (FrameRing(256, 240, 720), FrameRing(256, 240, 720))
        self.telemetry = TelemetryLog()
        self.monitor = BallMonitor(
            self.rings, scene.views, self.cfg, self.telemetry, calibration_id="cal", shot_prefix="t"
        )
        self.index = 0
        self.events: list = []

    def push(self, count: int = 1, *, balls=(), cover=None, lose=()) -> list:
        """Feed `count` frames showing the same thing. `lose`: cameras whose frame is lost."""
        new = []
        for _ in range(count):
            for cam, ring in enumerate(self.rings):
                if cam in lose:
                    continue
                frame = CameraFrame(
                    frame_id=1000 + self.index,
                    timestamp_ns=self.index * PERIOD_NS,
                    host_ns=0,
                    image=self.scene.frame(balls=balls, cover=cover),
                )
                ring.write(self.index, frame)
            self.telemetry.add(self.index, (12.9, 13.4), 310)
            new += self.monitor.process(self.index)
            self.index += 1
        self.events += new
        return new

    def make_ready(self) -> None:
        self.push(8)
        self.push(IMPACT - 8, balls=[REST])
        assert self.monitor.state is State.READY

    def fly(self, frames: int = 40, **kwargs) -> list:
        """The ball leaves along the target line, two images per frame as with two flashes."""
        new = []
        for step in range(frames):
            x = REST[0] + SPEED_PX * (step + 0.3)
            balls = [(u, REST[1] + 0.05 * (u - REST[0])) for u in (x, x + 0.55 * SPEED_PX)]
            new += self.push(balls=[b for b in balls if b[0] < 760], **kwargs)
        return new


def shots(events) -> list[ShotCaptured]:
    return [e for e in events if isinstance(e, ShotCaptured)]


def test_a_ball_must_lie_still_before_it_is_ready(scene):
    bench = Bench(scene)
    assert bench.push(8) == [] and bench.monitor.state is State.EMPTY

    first = bench.push(4, balls=[REST])
    assert first == [StatusChanged(ready=False, ball_detected=True)]
    assert bench.monitor.state is State.SETTLING

    # Moved before it settled: the wait starts again.
    bench.push(16, balls=[(REST[0] + 6, REST[1])])
    assert bench.monitor.state is State.SETTLING
    events = bench.push(28, balls=[(REST[0] + 6, REST[1])])
    assert events == [StatusChanged(ready=True, ball_detected=True)]
    assert bench.monitor.ready and bench.monitor.ball_detected


def test_a_ball_only_one_camera_can_see_is_not_ready(scene):
    bench = Bench(scene)
    bench.push(8)
    bench.push(60, balls=[REST], lose=(1,))
    assert bench.monitor.state is State.SETTLING


def test_a_struck_ball_becomes_a_shot_bundle(scene):
    bench = Bench(scene)
    bench.make_ready()
    events = bench.fly()

    assert events[0] == StatusChanged(ready=False, ball_detected=False)  # busy at once
    (shot,) = shots(events)
    assert shot.impact_index == IMPACT
    # Closed as soon as the ball had left the view, long before the 60 ms window ran out.
    assert shot.closed_index < IMPACT + 22
    assert bench.monitor.state is State.EMPTY and bench.monitor.shots == 1

    bundle = shot.bundle
    assert bundle.shot.shot_id == "t-0001" and bundle.shot.calibration_id == "cal"
    assert bundle.shot.mode == "double" and len(bundle.shot.timing.flash_offsets_us) == 2
    assert bundle.shot.meta["impact_frame"] == IMPACT
    for cam in bundle.shot.cameras:
        indices = [f.frame_index for f in cam.frames]
        assert indices[0] == IMPACT - 15 and indices[-1] == shot.closed_index  # 30 ms before
        assert all(f.frame_id == 1000 + f.frame_index for f in cam.frames)
        assert cam.frames[0].exposure_delay_us in (12.9, 13.4)

        ball = {f.frame_index: c for f in cam.frames for c in f.crops if c.kind == CROP_BALL}
        # Three frames of the ball at rest, then every frame it was seen in.
        assert [i for i in ball if i < IMPACT] == [IMPACT - 3, IMPACT - 2, IMPACT - 1]
        flight = [i for i in ball if i > IMPACT]
        assert len(flight) >= 9
        for index in flight:
            crop = ball[index]
            x = REST[0] + SPEED_PX * (index - IMPACT + 0.3)
            # Both images of that frame are inside the crop, with room around them.
            if x + 0.55 * SPEED_PX + 20 < 720:
                assert crop.x <= x - 20 - 8 and x + 0.55 * SPEED_PX + 20 + 8 <= crop.x + crop.w
            assert crop.w >= 128 or crop.x + crop.w == 720
            assert bundle.patch(crop).max() > 200

        (background,) = [c for f in cam.frames for c in f.crops if c.kind == CROP_BACKGROUND]
        for crop in ball.values():  # it covers every ball crop
            assert background.x <= crop.x and crop.x + crop.w <= background.x + background.w
            assert background.y <= crop.y and crop.y + crop.h <= background.y + background.h
        pixels = bundle.patch(background).astype(float)
        # It shows the ball at rest and bare mat where the ball later flew.
        at_rest = pixels[
            int(REST[1]) - background.y - 5 : int(REST[1]) - background.y + 5,
            int(REST[0]) - background.x - 5 : int(REST[0]) - background.x + 5,
        ]
        assert at_rest.mean() > 200 and np.median(pixels) < 90


def test_the_next_ball_can_be_struck_after_a_shot(scene):
    bench = Bench(scene)
    bench.make_ready()
    bench.fly()
    bench.push(10)
    events = bench.push(40, balls=[REST])
    assert StatusChanged(ready=True, ball_detected=True) in events
    (second,) = shots(bench.fly())
    assert second.bundle.shot.shot_id == "t-0002"


def test_something_passing_over_the_ball_is_a_false_alarm(scene):
    bench = Bench(scene)
    bench.make_ready()
    hand = (120, 370, 150, 100, 150.0)
    events = bench.push(12, balls=[REST], cover=hand)
    assert events == [StatusChanged(ready=False, ball_detected=False)]
    events = bench.push(30, balls=[REST])
    assert shots(events) == []
    (disturbed,) = [e for e in events if isinstance(e, Disturbed)]
    assert "not moved" in disturbed.reason and disturbed.impact_index == IMPACT
    assert events[-1] == StatusChanged(ready=True, ball_detected=True)
    assert bench.monitor.false_alarms == 1

    # The same ball can still be struck.
    assert len(shots(bench.fly())) == 1


def test_a_ball_taken_away_is_not_a_shot(scene):
    bench = Bench(scene)
    bench.make_ready()
    events = bench.push(40)
    assert shots(events) == []
    (disturbed,) = [e for e in events if isinstance(e, Disturbed)]
    assert "taken away" in disturbed.reason
    assert bench.monitor.state is State.EMPTY


def test_a_nudged_ball_settles_again_where_it_now_lies(scene):
    bench = Bench(scene)
    bench.make_ready()
    moved = (REST[0] + 25.0, REST[1] - 12.0)
    events = bench.push(80, balls=[moved])
    assert shots(events) == []
    assert events[-1] == StatusChanged(ready=True, ball_detected=True)
    (shot,) = shots(
        [
            e
            for step in range(30)
            for e in bench.push(balls=[(moved[0] + 45.0 * (step + 0.5), moved[1])])
        ]
    )
    assert shot.bundle.shot.shot_id == "t-0001"


def test_a_flight_only_one_camera_saw_is_not_sent(scene):
    bench = Bench(scene)
    bench.make_ready()
    events = bench.fly(lose=(1,))
    assert shots(events) == []
    (disturbed,) = [e for e in events if isinstance(e, Disturbed)]
    assert "one camera" in disturbed.reason


def test_lost_frames_leave_gaps_but_not_a_lost_shot(scene):
    bench = Bench(scene)
    bench.make_ready()
    events = bench.push(balls=[(REST[0] + 0.3 * SPEED_PX, REST[1])], lose=(0,))  # the impact frame
    assert events == []  # the watching camera did not see it
    step = 1
    while not shots(events) and step < 40:
        x = REST[0] + SPEED_PX * (step + 0.3)
        events += bench.push(
            balls=[(x, REST[1])] if x < 740 else [], lose=(1,) if step == 3 else ()
        )
        step += 1
    (shot,) = shots(events)
    assert shot.impact_index == IMPACT + 1  # noticed one frame late
    frames0 = [f.frame_index for f in shot.bundle.shot.cameras[0].frames]
    frames1 = [f.frame_index for f in shot.bundle.shot.cameras[1].frames]
    assert IMPACT not in frames0 and IMPACT in frames1
    assert IMPACT + 3 in frames0 and IMPACT + 3 not in frames1


def test_a_shot_whose_frames_were_overwritten_is_reported_lost(scene, monkeypatch):
    bench = Bench(scene)
    bench.make_ready()

    def overrun(*args, **kwargs):
        raise RingOverrun("frame 48 was overwritten while it was being copied")

    monkeypatch.setattr("kestrel.capture.monitor.build_bundle", overrun)
    events = bench.fly()
    assert shots(events) == []
    assert any(isinstance(e, Disturbed) and "shot lost" in e.reason for e in events)
    assert bench.monitor.state is State.EMPTY


def test_cutting_a_crop_notices_a_frame_overwritten_meanwhile(scene):
    class Overwritten:
        """A ring whose writer comes round to the slot while it is being read."""

        def image(self, index):
            return scene.frame()

        def has(self, index):
            return False

    with pytest.raises(RingOverrun, match="overwritten"):
        _cut(Overwritten(), 5, (100, 320, 64, 64), scene.view.strip)
    with pytest.raises(RingOverrun, match="no longer"):
        _cut(FrameRing(4, 240, 720), 5, (100, 320, 64, 64), scene.view.strip)


def test_crops_stay_inside_the_strip_and_never_grow_without_limit(scene):
    cfg = CaptureConfig().shot
    view = scene.view
    # A small box in the middle: padded to the smallest crop.
    assert flight_rect(view, (300, 100, 40, 40), cfg) == (256, 356, 128, 128)
    # At the strip's edges the crop is cut off, not moved.
    x, y, w, h = flight_rect(view, (690, 0, 30, 40), cfg)
    assert (x + w, y) == (720, 300) and w < 128
    # Something long is in the box with the ball: keep the downrange end.
    x, y, w, h = flight_rect(view, (0, 100, 700, 40), cfg)
    assert x + w == 720 and cfg.max_crop_px - cfg.crop_margin_px <= w <= cfg.max_crop_px
    # A ball at rest near the strip's top.
    assert rest_rect(view, (200.0, 310.0), cfg) == (136, 300, 128, 74)


def test_restarting_the_triggers_forgets_the_ball(scene):
    bench = Bench(scene)
    bench.make_ready()
    timing = bench.cfg.timing.timing("single")
    events = bench.monitor.reset("single", timing)
    assert events == [StatusChanged(ready=False, ball_detected=False)]
    assert bench.monitor.state is State.EMPTY and bench.monitor.mode == "single"
    for ring in bench.rings:
        ring.clear()
    bench.index = 0
    bench.push(8)
    bench.push(40, balls=[REST])
    (shot,) = shots(bench.fly())
    assert shot.bundle.shot.mode == "single"
    assert len(shot.bundle.shot.timing.flash_offsets_us) == 1


@pytest.mark.parametrize("search_every", [1, 16])
def test_ready_does_not_depend_on_how_often_the_mat_is_searched(scene, search_every):
    bench = Bench(scene, ready__search_every=search_every)
    bench.push(8)
    bench.push(60, balls=[REST])
    assert bench.monitor.state is State.READY
