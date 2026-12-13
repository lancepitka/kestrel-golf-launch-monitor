"""A club head in the picture: every real shot has one, so simulated ones can too.

The simulated club is a guess at what a club looks like (kestrel.sim.club). These
tests are about the capture daemon and the analysis not being thrown by a second
bright object that arrives behind the ball and follows it.
"""

import asyncio
import functools

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.pipeline import analyse
from kestrel.capture.config import CaptureConfig
from kestrel.capture.daemon import CaptureDaemon
from kestrel.capture.detect import leading_box
from kestrel.capture.monitor import Disturbed, ShotCaptured, State
from kestrel.protocol.messages import CROP_BALL, CROP_CLUB, CROP_CLUB_BACKGROUND
from kestrel.protocol.result import BallLaunch
from kestrel.sim.backend import open_hardware
from kestrel.sim.club import ClubTruth, club_for
from kestrel.sim.shot import BALL_RADIUS_MM, ShotTruth
from kestrel.sim.world import ManualClock, club_rect

SETTLE_S = 0.35


# ------------------------------------------------------------------ the simulated club


def test_the_club_arrives_at_the_ball_and_follows_it(sim):
    club = ClubTruth(
        shape=sim.cfg.club, speed_mps=40.0, impact_time_s=0.01, path_deg=3.0, attack_deg=-4.0
    )
    # At impact the face is one ball radius behind the ball's centre, along the path.
    at_impact = club.top_line(0.01)
    assert np.hypot(at_impact[0], at_impact[1]) == pytest.approx(BALL_RADIUS_MM)
    assert at_impact[2] == sim.cfg.club.top_mm
    # 5 ms earlier it is 200 mm back along a path 3 degrees left, and higher (hitting down).
    before = club.top_line(0.005) - at_impact
    assert np.linalg.norm(before) == pytest.approx(200.0)
    assert np.degrees(np.arctan2(-before[1], -before[0])) == pytest.approx(3.0)
    assert before[2] == pytest.approx(200.0 * np.sin(np.radians(4.0)))
    # Afterwards it keeps 70 % of its speed.
    after = club.top_line(0.015) - at_impact
    assert np.linalg.norm(after) == pytest.approx(0.7 * 200.0)
    # Two dot stickers, 50 mm apart on a line square to the face, just behind it.
    dots = club.dots(0.01)
    assert dots.shape == (2, 3)
    assert np.linalg.norm(dots[1] - dots[0]) == pytest.approx(50.0)
    assert (dots[1] - dots[0]) @ club.face_normal == pytest.approx(0.0, abs=1e-9)
    assert not club.stopped(10.0)

    putter = club_for(sim.cfg.club, 1.7, putt=True)
    assert putter.speed_mps == pytest.approx(1.0) and putter.follow_mm == 250.0
    assert not putter.stopped(0.25) and putter.stopped(0.3)  # 250 mm at 0.9 m/s
    assert np.allclose(putter.top_line(0.3), putter.top_line(5.0))


def test_the_club_is_drawn_behind_the_ball(sim):
    launch = BallLaunch.from_angles(speed_mps=50.0, vla_deg=14.0, total_spin_rpm=3000.0)
    plain = ShotTruth(launch=launch, impact_time_s=0.0005)
    struck = plain.with_club(club_for(sim.cfg.club, 50.0))
    assert struck.club.impact_time_s == 0.0005  # the club is put at this shot's impact
    timing = sim.cfg.timing.timing("single")
    cam = sim.truth.cameras[0]
    without, rect = sim.renderer.render(0, plain, 1, timing)
    with_club, _ = sim.renderer.render(0, struck, 1, timing)
    changed = np.abs(with_club.astype(int) - without.astype(int)) > 12

    # What changed is where the club is, and nowhere else.
    box = club_rect(sim, 0, struck.club, timing.flash_times_s(1))
    x, y, w, h = box
    inside = np.zeros_like(changed)
    inside[y - rect[1] : y - rect[1] + h, x - rect[0] : x - rect[0] + w] = True
    assert changed.sum() > 3000 and not (changed & ~inside).any()
    # The dot stickers are the brightest thing on it.
    u, v = cam.project(struck.club.dots(timing.flash_times_s(1)[0]))[0]
    dot = with_club[round(v) - rect[1], round(u) - rect[0]]
    plate = np.median(with_club[changed])
    assert dot > plate + 40
    # The ball is in front: its picture is the same with or without the club.
    bu, bv = cam.project(plain.position(timing.flash_times_s(1)[0])[None])[0]
    rows = slice(round(bv) - rect[1] - 25, round(bv) - rect[1] + 25)
    cols = slice(round(bu) - rect[0] - 25, round(bu) - rect[0] + 25)
    assert not changed[rows, cols].any()


# ------------------------------------------------------------------ the tracker


def drawn(width=360, height=120):
    """A reduced frame and its background: empty, to draw bright things on."""
    return np.zeros((height, width), dtype=np.int16), np.zeros((height, width), dtype=np.int16)


def box_of(small, background, **options):
    settings = {"ignore": None, "forward": True, "ball_px": 72.0, "reach_px": 100.0}
    return leading_box(small, background, 25.0, 4, **(settings | options))


def test_the_tracker_boxes_the_leading_object_only():
    small, background = drawn()
    small[50:68, 200:218] = 200  # the ball: 18 reduced pixels across
    small[30:90, 120:160] = 150  # a club head behind it
    small[0:30, 150:154] = 150  # and its shaft, up to the edge of the frame
    assert box_of(small, background) == (800, 200, 72, 72)
    # With the reach of a fast double-flash shot, the earlier flash image is kept too...
    small[50:68, 170:188] = 200
    assert box_of(small, background, reach_px=200.0) == (680, 200, 192, 72)
    # ...but never the shaft's rows, and a short reach leaves the second image out.
    assert box_of(small, background, reach_px=80.0) == (800, 200, 72, 72)
    # Whatever lay at the rest position is not looked at.
    small[40:80, 300:340] = 220
    ignore = (slice(40, 80), slice(300, 340))
    assert box_of(small, background, ignore=ignore) == (800, 200, 72, 72)
    assert box_of(*drawn()) is None  # nothing there

    # A club head that touches the ball in the picture, with its shaft: the box stays
    # within a ball width either side of the middle of the ball's leading edge.
    joined, _ = drawn()
    joined[50:68, 200:218] = 200
    joined[20:100, 185:206] = 150
    joined[0:20, 201:205] = 150
    assert box_of(joined, background) == (772, 160, 100, 148)

    # Downrange to the left: the mirror image gives the mirrored box.
    mirrored = small[:, ::-1].copy()
    mirror_ignore = (slice(40, 80), slice(20, 60))
    assert box_of(mirrored, background, forward=False, ignore=mirror_ignore) == (
        4 * (360 - 218),
        200,
        72,
        72,
    )


# ------------------------------------------------------------------ through the capture daemon


def scenario(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 240))

    return wrapper


class Rig:
    """The capture daemon on the stepped simulated rig. Nothing listens for its shots."""

    def __init__(self, sim, mode: str) -> None:
        self.sim = sim
        self.hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
        self.world = self.hardware.world
        cfg = CaptureConfig()
        cfg.link.port = 1
        cfg.link.reconnect_s = 0.05
        cfg.link.status_interval_s = 0.05
        cfg.modes.default = mode
        calibration = sim.truth.to_calibration(created="2026-01-01")
        self.daemon = CaptureDaemon(cfg, self.hardware, calibration, shot_prefix="club")
        self.events: list = []
        self.daemon.on_event = self.events.append

    async def __aenter__(self) -> "Rig":
        self._task = asyncio.create_task(self.daemon.run())
        while not self.world.run.running:
            await asyncio.sleep(0.005)
        return self

    async def __aexit__(self, *exc) -> None:
        self.daemon.stop()
        await self._task
        self.hardware.close()

    async def advance(self, seconds: float) -> None:
        await asyncio.to_thread(self.world.advance, seconds, lambda: self.daemon.frames_processed)
        await asyncio.sleep(0.03)

    def of(self, kind) -> list:
        return [e for e in self.events if isinstance(e, kind)]


CASES = {
    # mode, ball launch, rolling deceleration, seconds to follow it, frames until it is let go
    "driver": ("double", (70.0, 12.0, 2.0, 2800.0, 5.0), None, 0.09, 14),
    "wedge": ("single", (24.0, 30.0, -3.0, 8000.0, -6.0), None, 0.12, 22),
    "putt": ("putt", (3.6, 0.0, 1.5, None, 0.0), 0.6, 0.28, 110),
}


@pytest.mark.parametrize("name", list(CASES))
@scenario
async def test_shots_with_a_club_in_view_are_captured_and_measured(sim, name):
    mode, (speed, vla, hla, spin, axis), decel, follow_s, let_go = CASES[name]
    truth = BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=hla, total_spin_rpm=spin, spin_axis_deg=axis
    )
    club = club_for(sim.cfg.club, speed, putt=decel is not None, face_deg=hla)
    async with Rig(sim, mode) as rig:
        world = rig.world
        world.place_ball(at_s=world.time_s + 0.02, offset_mm=(5.0, -7.0))
        world.shoot(
            at_s=world.time_s + 0.02 + SETTLE_S + 0.2,
            launch=truth,
            roll_decel_mps2=decel,
            club=club,
        )
        await rig.advance(0.02 + SETTLE_S + 0.2 + follow_s)
        stats = rig.daemon.stats()
        state = rig.daemon.monitor.state

    assert rig.of(Disturbed) == [], rig.events
    (shot,) = rig.of(ShotCaptured)
    assert stats["false_alarms"] == 0 and stats["max_lag_frames"] < 12
    # The ball was let go when it left the view, though the club was still crossing it.
    assert shot.closed_index - shot.impact_index <= let_go
    assert state in (State.EMPTY, State.SETTLING)

    # The crops are of the ball, not of the club and its shaft.
    bundle = shot.bundle
    for camera in bundle.shot.cameras:
        flight = [
            c
            for f in camera.frames
            if f.frame_index >= shot.impact_index
            for c in f.crops
            if c.kind == CROP_BALL
        ]
        assert flight and max(c.h for c in flight) <= 208, [(c.w, c.h) for c in flight]
        # In the frame of impact the crop also takes in the place the ball lay.
        assert max(c.w for c in flight) <= 420 + 128
    assert len(bundle.payload) < 1_500_000

    result = analyse(bundle, sim.truth, AnalysisConfig()).result
    assert result.quality.ok, result.quality
    assert abs(result.ball.speed_mph - truth.speed_mph) < 0.5
    assert abs(result.ball.vla_deg - truth.vla_deg) < 0.5
    assert abs(result.ball.hla_deg - truth.hla_deg) < 0.5
    if spin is not None:
        assert result.ball.total_spin_rpm == pytest.approx(spin, rel=0.05)

    # The club's approach went with a full shot, and the club is measured from it.
    kinds = [c.kind for cam in bundle.shot.cameras for f in cam.frames for c in f.crops]
    if mode == "putt":
        # A putter is over the ball from address on: there is no ground without it.
        assert CROP_CLUB not in kinds and result.club is None
    else:
        assert kinds.count(CROP_CLUB_BACKGROUND) == 2 and kinds.count(CROP_CLUB) >= 4
        assert result.club is not None, result.quality
        assert result.club.speed_mps == pytest.approx(club.speed_mps, rel=0.02)
        assert abs(result.club.path_deg) < 1.0 and result.club.face_estimated


@scenario
async def test_a_practice_swing_over_the_ball_is_not_a_shot(sim):
    # The head passes above the ball, in the cameras' line of sight, and the ball stays.
    club = ClubTruth(shape=sim.cfg.club, speed_mps=35.0, offset_mm=(0.0, 0.0, 60.0))
    async with Rig(sim, "double") as rig:
        world = rig.world
        world.place_ball(at_s=world.time_s + 0.02)
        world.swing(at_s=world.time_s + 0.02 + SETTLE_S + 0.2, club=club)
        await rig.advance(0.02 + SETTLE_S + 0.2 + 0.12)
        stats = rig.daemon.stats()
        state = rig.daemon.monitor.state

    assert rig.of(ShotCaptured) == []
    (disturbed,) = rig.of(Disturbed)
    assert "has not moved" in disturbed.reason
    assert stats["false_alarms"] == 1 and stats["shots"] == 0
    assert state is State.READY  # ready for the real swing, without waiting to settle again
