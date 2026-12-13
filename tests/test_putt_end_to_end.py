"""Putting mode: a ball rolling on the mat, through the simulator, capture and analysis."""

import asyncio
import functools
import math

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.launch import LaunchError, fit_putt
from kestrel.analysis.pipeline import analyse
from kestrel.analysis.sinks import gspro, opengolfsim
from kestrel.capture import record
from kestrel.capture.backends import replay
from kestrel.capture.config import CaptureConfig
from kestrel.capture.daemon import CaptureDaemon
from kestrel.capture.monitor import ShotCaptured
from kestrel.protocol.messages import CROP_BALL
from kestrel.protocol.result import BallLaunch
from kestrel.sim.backend import open_hardware
from kestrel.sim.bundles import make_bundle
from kestrel.sim.shot import BALL_RADIUS_MM, ShotTruth, random_orientation
from kestrel.sim.world import ManualClock

SETTLE_S = 0.35


def putt(speed: float, hla: float = 0.0) -> BallLaunch:
    return BallLaunch.from_angles(speed_mps=speed, vla_deg=0.0, hla_deg=hla)


# ------------------------------------------------------------------ the model


def test_a_simulated_putt_rolls_slows_and_stops():
    truth = ShotTruth(launch=putt(1.2, 5.0), impact_time_s=0.1, roll_decel_mps2=0.6)
    assert np.allclose(truth.position(0.05), [0.0, 0.0, BALL_RADIUS_MM])  # before the strike
    # After 0.5 s: 1.2 * 0.5 - 0.3 * 0.25 = 0.525 m along a line 5 degrees left, on the mat.
    p = truth.position(0.6)
    assert math.hypot(p[0], p[1]) == pytest.approx(525.0)
    assert math.degrees(math.atan2(p[1], p[0])) == pytest.approx(5.0)
    assert p[2] == BALL_RADIUS_MM
    # It stops after 2 s, 1.2 m away, and stays there.
    assert not truth.stopped(2.05) and truth.stopped(2.11)
    assert np.allclose(truth.position(2.1), truth.position(9.0))
    assert math.hypot(*truth.position(9.0)[:2]) == pytest.approx(1200.0)

    # Rolling without slipping: the point of the ball touching the mat is not moving.
    t, dt = 0.4, 1e-5
    centre_velocity = (truth.position(t + dt) - truth.position(t - dt)) / (2 * dt)
    spin = (truth.rotation(t + dt) @ truth.rotation(t - dt).T - np.eye(3)) / (2 * dt)
    omega = np.array([spin[2, 1], spin[0, 2], spin[1, 0]])  # rad/s
    contact = centre_velocity + np.cross(omega, [0.0, 0.0, -BALL_RADIUS_MM])
    assert np.allclose(contact, 0.0, atol=0.5)  # mm/s, of about 1000
    # A ball in flight never "stops", whatever its speed.
    assert not ShotTruth(launch=putt(1.0)).stopped(100.0)


# ------------------------------------------------------------------ the fit


def rolling_points(speed, hla, decel, times, rest=(4.0, -6.0, BALL_RADIUS_MM), noise=0.0, seed=0):
    truth = ShotTruth(launch=putt(speed, hla), rest_mm=rest, roll_decel_mps2=decel)
    points = np.array([truth.position(t) for t in times])
    return points + np.random.default_rng(seed).normal(0.0, noise, points.shape)


def test_the_putt_fit_measures_speed_direction_and_slowing():
    cfg = AnalysisConfig().putt
    rest = np.array([4.0, -6.0, BALL_RADIUS_MM])
    times = 0.04 + 0.0164 * np.arange(12)
    points = rolling_points(2.0, 3.0, 1.1, times, noise=0.2)
    fit = fit_putt(times, points, rest, cfg)
    assert np.linalg.norm(fit.velocity_mps) == pytest.approx(2.0, abs=0.01)
    assert math.degrees(math.atan2(fit.velocity_mps[1], fit.velocity_mps[0])) == pytest.approx(
        3.0, abs=0.1
    )
    assert fit.velocity_mps[2] == 0.0
    assert fit.decel_mps2 == pytest.approx(1.1, abs=0.15)
    assert fit.impact_time_s == pytest.approx(0.0, abs=0.0005) and fit.used.all()
    assert fit.rms_mm < 0.5
    # The fitted path can be asked where the ball was.
    assert np.allclose(fit.position(times[5]), points[5], atol=0.6)

    # One position knocked off the path is left out.
    bad = points.copy()
    bad[4] += [0.0, 9.0, 0.0]
    fit = fit_putt(times, bad, rest, cfg)
    assert not fit.used[4] and fit.used.sum() == 11
    assert np.linalg.norm(fit.velocity_mps) == pytest.approx(2.0, abs=0.01)


def test_with_few_positions_the_slowing_is_assumed():
    cfg = AnalysisConfig().putt
    rest = np.array([0.0, 0.0, BALL_RADIUS_MM])
    times = 0.02 + 0.0164 * np.arange(4)  # a fast putt: four positions
    points = rolling_points(6.0, -2.0, 0.6, times, rest=tuple(rest))
    fit = fit_putt(times, points, rest, cfg)
    assert fit.decel_mps2 == pytest.approx(cfg.decel_mps2) and cfg.decel_mps2 == 0.6
    assert np.linalg.norm(fit.velocity_mps) == pytest.approx(6.0, abs=0.005)

    # A measurement that makes no sense (the ball speeding up) is not believed.
    times = 0.05 + 0.0164 * np.arange(8)
    speeding = rolling_points(1.5, 0.0, -1.0, times, rest=tuple(rest))
    assert fit_putt(times, speeding, rest, cfg).decel_mps2 == pytest.approx(cfg.decel_mps2)

    with pytest.raises(LaunchError, match="only 2 ball positions"):
        fit_putt(times[:2], points[:2], rest, cfg)


# ------------------------------------------------------------------ bundle -> result


@pytest.mark.parametrize(
    ("speed", "hla", "decel"),
    [(0.7, 1.0, 0.6), (2.5, -3.0, 1.2), (5.0, 2.0, 0.6)],
)
def test_simulated_putts_are_measured(sim, speed, hla, decel):
    rng = np.random.default_rng(round(speed * 10))
    truth = ShotTruth(
        launch=putt(speed, hla),
        impact_time_s=float(rng.uniform(0.0, 0.002)),
        rest_mm=(float(rng.uniform(-15, 15)), float(rng.uniform(-15, 15)), BALL_RADIUS_MM),
        orientation=random_orientation(rng),
        roll_decel_mps2=decel,
    )
    bundle = make_bundle(sim, truth, mode="putt", shot_id="putt", seed=7)
    shot = bundle.shot
    assert shot.mode == "putt" and len(shot.timing.flash_offsets_us) == 1
    # Every 8th frame after impact, so even a slow putt is a small bundle.
    for camera in shot.cameras:
        after = [f.frame_index for f in camera.frames if f.frame_index > 0]
        assert after and all(index % 8 == 0 for index in after)
    assert len(bundle.payload) < 2_000_000

    result = analyse(bundle, sim.truth, AnalysisConfig()).result
    assert result.quality.ok and result.quality.flags == [], result.quality
    assert result.mode == "putt"
    assert result.ball.speed_mps == pytest.approx(speed, abs=0.02)
    assert result.ball.hla_deg == pytest.approx(hla, abs=0.15)
    assert result.ball.vla_deg == 0.0 and result.ball.spin_rpm is None
    assert result.quality.metrics["roll_decel_mps2"] == pytest.approx(decel, abs=0.25)
    assert abs(result.quality.metrics["lift_mm"]) < 6.0

    # The simulators get no spin for a putt, and no made-up fallback spin either.
    ogs = opengolfsim.shot_message(result, AnalysisConfig().sinks.opengolfsim)["shot"]
    assert ogs["spinSpeed"] == 0.0 and ogs["verticalLaunchAngle"] == 0.0
    assert ogs["ballSpeed"] == pytest.approx(speed, abs=0.02)
    open_connect = gspro.shot_message(result, AnalysisConfig().sinks.gspro, 1)["BallData"]
    assert open_connect["TotalSpin"] == 0.0 and open_connect["VLA"] == 0.0


def test_a_chip_sent_as_a_putt_is_flagged(sim):
    # The putter is selected but the ball is chipped: it leaves the mat.
    truth = ShotTruth(
        launch=BallLaunch.from_angles(speed_mps=6.0, vla_deg=20.0, total_spin_rpm=3000.0)
    )
    result = analyse(make_bundle(sim, truth, mode="putt", seed=3), sim.truth, AnalysisConfig())
    assert "putt_left_the_mat" in result.result.quality.flags
    assert result.result.quality.metrics["lift_mm"] > 50


# ------------------------------------------------------------------ through the capture daemon


def scenario(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 180))

    return wrapper


class Running:
    def __init__(self, cfg, hardware, calibration) -> None:
        cfg.link.port = 1  # nothing listens: the daemon runs without a PC
        cfg.link.reconnect_s = 0.05
        cfg.link.status_interval_s = 0.05
        self.hardware = hardware
        self.daemon = CaptureDaemon(cfg, hardware, calibration, shot_prefix="putt")
        self.events: list = []
        self.daemon.on_event = self.events.append

    async def __aenter__(self) -> "Running":
        self._task = asyncio.create_task(self.daemon.run())
        return self

    async def __aexit__(self, *exc) -> None:
        self.daemon.stop()
        await self._task
        self.hardware.close()

    def shots(self) -> list[ShotCaptured]:
        return [e for e in self.events if isinstance(e, ShotCaptured)]


@scenario
async def test_the_daemon_captures_a_putt_and_a_recording_of_it_replays(sim, tmp_path):
    hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
    world = hardware.world
    cfg = CaptureConfig()
    cfg.modes.default = "putt"  # as if the putter were selected in the simulator
    cfg.record.enabled = True
    cfg.record.folder = str(tmp_path)
    truth = putt(3.2, -2.0)
    async with Running(cfg, hardware, sim.truth.to_calibration(created="2026-01-01")) as rig:
        while not world.run.running:
            await asyncio.sleep(0.005)
        assert len(world.run.timing.flash_offsets_us) == 1  # one flash per frame
        world.place_ball(at_s=world.time_s + 0.02, offset_mm=(-8.0, 5.0))
        world.shoot(at_s=world.time_s + 0.02 + SETTLE_S + 0.05, launch=truth, roll_decel_mps2=0.7)
        # 3.2 m/s leaves the view about 0.2 s after it is struck.
        await asyncio.to_thread(
            world.advance, 0.02 + SETTLE_S + 0.05 + 0.3, lambda: rig.daemon.frames_processed
        )
        await asyncio.sleep(0.05)
        (shot,) = rig.shots()
        assert rig.daemon.stats()["max_lag_frames"] < 10

    bundle = shot.bundle
    assert bundle.shot.mode == "putt" and bundle.shot.shot_id == "putt-0001"
    # Followed until it left both views, well past the 60 ms a full shot gets.
    assert 80 < shot.closed_index - shot.impact_index < 140
    for camera in bundle.shot.cameras:
        after = [f.frame_index - shot.impact_index for f in camera.frames]
        assert all(step % 8 == 0 for step in after if step > 0)
        flight = [f for f in camera.frames if f.frame_index > shot.impact_index]
        assert 8 <= len(flight) <= 18
        assert all(c.kind == CROP_BALL for f in flight for c in f.crops)
    assert len(bundle.payload) < 2_500_000

    result = analyse(bundle, sim.truth, AnalysisConfig()).result
    assert result.quality.ok, result.quality
    assert result.ball.speed_mps == pytest.approx(3.2, abs=0.03)
    assert result.ball.hla_deg == pytest.approx(-2.0, abs=0.2)
    assert result.quality.metrics["roll_decel_mps2"] == pytest.approx(0.7, abs=0.3)

    # The raw recording holds every frame of it, and plays back as the same putt.
    recording = record.load(tmp_path / "putt-0001")
    assert recording.info.mode == "putt"
    frames = recording.info.last_index - recording.info.first_index + 1
    assert shot.closed_index - shot.impact_index + 20 <= frames <= 160
    replay_cfg = CaptureConfig()
    calibration = replay.prepare(replay_cfg, recording)
    assert replay_cfg.modes.default == "putt"
    played = replay.open_hardware(replay_cfg, recording)
    assert played.player.total - played.player.lead - frames > 0.6 / 0.00205  # a long tail
    async with Running(replay_cfg, played, calibration) as rig:
        for _ in range(600):
            if rig.shots():
                break
            await asyncio.sleep(0.01)
        (again,) = rig.shots()
    assert again.impact_index == played.player.impact_trigger()
    second = analyse(again.bundle, sim.truth, AnalysisConfig()).result
    assert second.ball.speed_mps == pytest.approx(result.ball.speed_mps, abs=0.01)
    assert second.ball.hla_deg == pytest.approx(result.ball.hla_deg, abs=0.05)


def test_a_long_putt_recording_is_cut_short():
    class Ring:
        oldest, latest = 0, 5000

    cfg = CaptureConfig().record
    recorder = record.Recorder(cfg)
    # A full shot: 40 ms before impact to 10 ms after it was closed.
    assert recorder.window((Ring, Ring), 1000, 1012, 2050.0) == (980, 1017)
    # A slow putt followed for 600 ms: only the first 160 frames are kept.
    assert recorder.window((Ring, Ring), 1000, 1293, 2050.0) == (980, 1139)
