"""The capture daemon on the simulated rig, stepped frame by frame.

Simulated cameras and control board on one side; on the other, either nothing (the
bundles are taken straight from the daemon and analysed here) or the real analysis
service and a stand-in OpenGolfSim, which is the whole chain on one machine.
"""

import asyncio
import functools
import urllib.request
from urllib.parse import quote

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig, ViewerConfig
from kestrel.analysis.pipeline import analyse
from kestrel.analysis.service import AnalysisService, build_sinks
from kestrel.analysis.viewer import Viewer
from kestrel.capture.config import CaptureConfig
from kestrel.capture.daemon import CaptureDaemon, HardwareMismatch, choose_mode
from kestrel.capture.geometry import camera_views
from kestrel.capture.lights import OFF, LightState
from kestrel.capture.monitor import Disturbed, ShotCaptured, State, StatusChanged
from kestrel.protocol import controller as wire
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL
from kestrel.protocol.result import MPS_PER_MPH, BallLaunch
from kestrel.sim.backend import open_hardware
from kestrel.sim.ogs_server import FakeOpenGolfSim
from kestrel.sim.shot import BALL_RADIUS_MM
from kestrel.sim.world import ManualClock

SETTLE_S = 0.35  # a ball put down is ready within this (250 ms still, plus the search step)


def scenario(test):
    """Run an async test to completion, with a time limit so a hang fails instead."""

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 120))

    return wrapper


def launch(speed: float, vla: float = 12.0, hla: float = 0.0) -> BallLaunch:
    return BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=hla, total_spin_rpm=3000.0, spin_axis_deg=4.0
    )


class Loop:
    """The capture daemon running against a simulated rig on a stepped clock."""

    def __init__(self, sim, *, mode: str = "double", **overrides) -> None:
        self.sim = sim
        self.hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
        self.world = self.hardware.world
        cfg = CaptureConfig()
        cfg.link.port = 0  # any free port; until a PC connects, the daemon runs without one
        cfg.link.status_interval_s = 0.05
        cfg.hardware.ring_seconds = 0.25
        cfg.modes.default = mode
        for name, value in overrides.items():
            section, field = name.split("__")
            setattr(getattr(cfg, section), field, value)
        self.cfg = cfg
        self.calibration = sim.truth.to_calibration(created="2026-01-01")
        self.daemon = CaptureDaemon(cfg, self.hardware, self.calibration, shot_prefix="loop")
        self.events: list = []
        self.daemon.on_event = self.events.append

    async def __aenter__(self) -> "Loop":
        self._task = asyncio.create_task(self.daemon.run())
        await self.until(lambda: self.world.run.running)
        return self

    async def __aexit__(self, *exc) -> None:
        self.daemon.stop()
        await self._task
        self.hardware.close()

    async def until(self, condition, timeout: float = 10.0) -> None:
        async def poll() -> None:
            while not condition():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(poll(), timeout)

    async def advance(self, seconds: float) -> None:
        """Let `seconds` of simulated time pass, in step with the daemon's processing."""
        await asyncio.to_thread(self.world.advance, seconds, lambda: self.daemon.frames_processed)
        await asyncio.sleep(0.02)  # let what the daemon noticed reach this thread

    @property
    def now(self) -> float:
        return self.world.time_s

    def shots(self) -> list[ShotCaptured]:
        return [e for e in self.events if isinstance(e, ShotCaptured)]

    def kinds(self) -> list:
        return [
            (e.ready, e.ball_detected) if isinstance(e, StatusChanged) else type(e).__name__
            for e in self.events
        ]

    def measure(self, shot: ShotCaptured):
        return analyse(shot.bundle, self.sim.truth, AnalysisConfig()).result


def assert_measured(result, truth: BallLaunch) -> None:
    """Within the project's accuracy targets (notes 10.12)."""
    assert result.quality.ok, result.quality
    assert abs(result.ball.speed_mph - truth.speed_mph) < 0.5
    assert abs(result.ball.vla_deg - truth.vla_deg) < 0.5
    assert abs(result.ball.hla_deg - truth.hla_deg) < 0.5


@scenario
async def test_a_struck_ball_is_found_cut_out_and_measured(sim):
    truth = launch(70.0, 12.0, 2.0)
    async with Loop(sim) as loop:
        loop.world.place_ball(at_s=loop.now + 0.02, offset_mm=(6.0, -9.0))
        struck = loop.world.shoot(at_s=loop.now + 0.02 + SETTLE_S + 0.05, launch=truth)
        await loop.advance(0.02 + SETTLE_S + 0.05 + 0.08)

        # Ball seen, ball at rest, busy the moment it is disturbed, then the shot.
        assert loop.kinds() == [(False, True), (True, True), (False, False), "ShotCaptured"]
        (shot,) = loop.shots()
        bundle = shot.bundle
        assert bundle.shot.shot_id == "loop-0001" and bundle.shot.mode == "double"
        assert bundle.shot.calibration_id == sim.truth.calibration_id

        # The disturbance was noticed in the first frame that shows it.
        run = loop.world.run
        in_run = loop.world.shot_truth(struck, run)
        last_flash_s = (run.timing.flash_offsets_us[-1] + run.timing.flash_width_us) * 1e-6
        first_changed = int((in_run.impact_time_s - last_flash_s) // (run.period_ns / 1e9)) + 1
        assert shot.impact_index in (first_changed, first_changed + 1)
        # A drive is out of view in under 10 ms; the daemon did not wait out the 60 ms window.
        assert shot.closed_index - shot.impact_index < 12

        for cam_index, frames in enumerate(bundle.shot.cameras):
            cam = sim.truth.cameras[cam_index]
            assert frames.serial == cam.serial
            assert frames.frames[0].frame_index == shot.impact_index - 15  # 30 ms before
            # The control board's exposure feedback is attached where it had arrived. How
            # many frames that is depends on how far behind the board's reports were.
            delays = [f.exposure_delay_us for f in frames.frames if f.exposure_delay_us is not None]
            assert all(12.8 < d < 16.8 for d in delays)

            crops = {
                f.frame_index: c for f in frames.frames for c in f.crops if c.kind == CROP_BALL
            }
            covered = 0
            for index, crop in crops.items():
                for t in run.timing.flash_times_s(index):
                    u, v = cam.project(in_run.position(t)[None])[0]
                    radius = cam.K[0, 0] * BALL_RADIUS_MM / 2680.0
                    x0, y0, w, h = cam.strip_rect
                    if not (
                        x0 + radius < u < x0 + w - radius and y0 + radius < v < y0 + h - radius
                    ):
                        continue  # this image is cut by the edge of the view
                    # Every ball image wholly in view is wholly inside its crop.
                    assert crop.x + radius <= u <= crop.x + crop.w - radius, (index, u, crop)
                    assert crop.y + radius <= v <= crop.y + crop.h - radius, (index, v, crop)
                    covered += 1
            assert covered >= 3 + 6  # three frames at rest, then the flight
            assert sum(c.kind == CROP_BACKGROUND for f in frames.frames for c in f.crops) == 1

        # The board's report for every frame of the shot does arrive, if after the shot left.
        board = loop.daemon.telemetry
        await loop.until(lambda: board.latest >= shot.closed_index)
        for cam_index, frames in enumerate(bundle.shot.cameras):
            for frame in frames.frames:
                assert 12.8 < board.exposure_delay_us(frame.frame_index, cam_index) < 16.8

        assert_measured(loop.measure(shot), truth)
        stats = loop.daemon.stats()
        assert stats["dropped"] == [0, 0] and stats["missed_triggers"] == [0, 0]
        assert stats["max_lag_frames"] < 10  # stepped in lockstep; a busy machine can slip a few
        assert stats["frames"][0] == stats["frames"][1] == stats["processed"]
        assert loop.daemon.monitor.state is State.EMPTY


@scenario
async def test_a_slow_shot_with_one_flash_per_frame(sim):
    truth = launch(9.0, 20.0, -4.0)  # still in view 60 ms after impact
    async with Loop(sim, mode="single") as loop:
        assert loop.world.run.timing.flash_offsets_us == (20.0,)
        loop.world.place_ball(at_s=loop.now + 0.02)
        loop.world.shoot(at_s=loop.now + 0.02 + SETTLE_S + 0.03, launch=truth)
        await loop.advance(0.02 + SETTLE_S + 0.03 + 0.09)
        (shot,) = loop.shots()
        assert shot.bundle.shot.mode == "single"
        # In view for the whole window: closed when the 60 ms ran out.
        assert shot.closed_index - shot.impact_index == 29
        assert_measured(loop.measure(shot), truth)


@scenario
async def test_a_shot_rendered_ahead_measures_the_same(sim):
    """The real-time simulator renders a shot before scheduling it (SimWorld.stage)."""
    truth = launch(58.0, 17.0, -3.0)
    async with Loop(sim) as loop:
        staged = await asyncio.to_thread(loop.world.stage, (-4.0, 7.0), truth)
        struck = loop.world.play(staged, at_s=loop.now + 0.02, address_s=SETTLE_S + 0.05)
        await loop.advance(0.02 + SETTLE_S + 0.05 + 0.08)
        (shot,) = loop.shots()
        run = loop.world.run
        impact_frame = (struck.impact_ns - run.t0_ns) // run.period_ns
        assert shot.impact_index in (impact_frame, impact_frame + 1, impact_frame + 2)
        assert_measured(loop.measure(shot), truth)


@scenario
async def test_only_a_struck_ball_is_a_shot(sim):
    truth = launch(55.0, 18.0, -3.0)
    async with Loop(sim) as loop:
        world = loop.world
        t = loop.now
        world.place_ball(at_s=t + 0.02)
        world.cover(at_s=t + 0.45, duration_s=0.02)  # a hand over the ball
        world.place_ball(at_s=t + 0.70, offset_mm=(14.0, 9.0))  # nudged to a new spot
        world.remove_ball(at_s=t + 1.15)  # picked up
        world.place_ball(at_s=t + 1.30, offset_mm=(-5.0, 3.0))
        world.shoot(at_s=t + 1.75, launch=truth)
        await loop.advance(1.85)

        assert loop.kinds() == [
            (False, True),
            (True, True),  # at rest
            (False, False),  # disturbed: the hand
            "Disturbed",
            (True, True),  # still there, ready again
            (False, False),  # disturbed: the nudge
            "Disturbed",
            (False, True),
            (True, True),  # settled at the new spot
            (False, False),  # disturbed: picked up
            "Disturbed",
            (False, True),
            (True, True),
            (False, False),  # struck
            "ShotCaptured",
        ]
        reasons = [e.reason for e in loop.events if isinstance(e, Disturbed)]
        assert "not moved" in reasons[0]
        assert "taken away" in reasons[1] and "taken away" in reasons[2]
        assert loop.daemon.monitor.false_alarms == 1
        (shot,) = loop.shots()
        assert_measured(loop.measure(shot), truth)


@scenario
async def test_lost_frames_are_counted_and_the_shot_survives(sim):
    truth = launch(40.0, 15.0, 1.0)
    async with Loop(sim) as loop:
        world = loop.world
        t = loop.now
        world.place_ball(at_s=t + 0.02)
        hit = t + 0.02 + SETTLE_S + 0.05
        world.shoot(at_s=hit, launch=truth)
        world.miss_trigger(0, at_s=t + 0.1)  # camera 0 ignores one trigger
        world.drop_frame(1, at_s=hit + 0.0045)  # camera 1 loses a frame of the flight
        world.drop_frame(0, at_s=hit + 0.0090)
        await loop.advance(0.02 + SETTLE_S + 0.05 + 0.09)

        stats = loop.daemon.stats()
        assert stats["dropped"] == [1, 1] and stats["missed_triggers"] == [1, 0]
        assert stats["confused"] == [0, 0] and stats["resyncs"] == 1
        assert loop.daemon.dropped_frames == 3
        (shot,) = loop.shots()
        frames = [{f.frame_index for f in cam.frames} for cam in shot.bundle.shot.cameras]
        assert len(frames[0] ^ frames[1]) == 2  # each camera lacks the frame it lost
        assert_measured(loop.measure(shot), truth)
        # The control board reported the ignored trigger too.
        assert loop.daemon.fault_flags & wire.Fault.EXPOSURE_MISSING


@scenario
async def test_a_slip_in_frame_numbering_is_caught_and_corrected(sim):
    truth = launch(62.0, 10.0, 0.0)
    loop = Loop(sim)
    # Camera 1 ignores the very first trigger, so its first frame is really trigger 1.
    # Numbered as 0, every pair of frames after it would be from different instants.
    loop.world.miss_trigger(1, at_s=loop.world.run.period_ns / 1e9)
    async with loop:
        for _ in range(100):
            await loop.advance(0.03)
            if loop.daemon.resyncs == 2:
                break
        assert loop.daemon.resyncs == 2  # the board's telemetry gave it away
        assert loop.world.run.id == 2

        loop.world.place_ball(at_s=loop.now + 0.02)
        loop.world.shoot(at_s=loop.now + 0.02 + SETTLE_S + 0.05, launch=truth)
        await loop.advance(0.02 + SETTLE_S + 0.05 + 0.08)
        (shot,) = loop.shots()
        assert_measured(loop.measure(shot), truth)


@scenario
async def test_a_strobe_fault_stops_shots_until_it_is_cleared(sim):
    async with Loop(sim) as loop:
        daemon, world = loop.daemon, loop.world
        world.place_ball(at_s=loop.now + 0.02)
        await loop.advance(0.02 + SETTLE_S)
        assert daemon.monitor.ready
        # Green strip and laser off: a ball is ready to hit (lights.py).
        lights = daemon.lights
        await loop.until(lambda: lights.state == LightState(green=100.0))

        world.trip_strobe(at_s=loop.now + 0.05)
        await loop.advance(0.3)
        await loop.until(lambda: daemon.fault_latched)
        assert daemon.fault_flags & wire.Fault.STROBE_OVERCURRENT
        # No light: the ball cannot be seen, so nothing is ready and no shot is made up.
        assert not daemon.monitor.ready and loop.shots() == []
        status = daemon._status(ready=True, ball_detected=True)
        assert status.ready is False and status.controller_faults & wire.Fault.STROBE_OVERCURRENT
        await loop.advance(0.2)
        assert daemon.fault_latched and daemon.resyncs == 1  # it does not clear itself
        await loop.until(lambda: lights.state == LightState(laser=True, red=100.0))

        # Cleared on request (the PC sends this as a config message).
        await daemon._clear_fault()
        assert not daemon.fault_latched and daemon.resyncs == 2
        await loop.advance(SETTLE_S + 0.05)
        assert daemon.monitor.ready
        truth = launch(48.0, 20.0, 3.0)
        world.shoot(at_s=loop.now + 0.03, launch=truth)
        await loop.advance(0.12)
        (shot,) = loop.shots()
        assert_measured(loop.measure(shot), truth)
    assert lights.state == OFF  # everything off once the daemon has stopped


def fetch(url: str) -> bytes:
    """GET a URL on this machine, whatever proxy the system is set up with."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=5) as response:
        return response.read()


@scenario
async def test_the_whole_chain_from_mat_to_simulator(sim, tmp_path):
    """Simulated rig -> capture daemon -> analysis service -> stand-in OpenGolfSim."""
    ogs = FakeOpenGolfSim(port=0, club=("Pitching Wedge", "PW"))
    await ogs.start()
    cfg = AnalysisConfig()
    cfg.unit.reconnect_s = 0.05
    cfg.service.shot_dir = str(tmp_path / "shots")
    cfg.sinks.opengolfsim.port = ogs.port
    cfg.sinks.opengolfsim.reconnect_s = 0.1
    results: list = []
    viewer = Viewer(ViewerConfig(port=0))  # the replay page, on any free port
    await viewer.start()
    service = AnalysisService(
        cfg,
        sim.truth,
        build_sinks(cfg),
        on_result=lambda result, bundle: results.append(result),
        viewer=viewer,
    )
    try:
        async with Loop(sim) as loop:
            daemon, world = loop.daemon, loop.world
            await daemon.link.listening.wait()
            cfg.unit.port = daemon.link.port  # the PC connects to the unit
            await service.start()
            # The simulator has a wedge selected, so the daemon is told to use one flash.
            await loop.until(lambda: daemon.mode == "single" and world.run.running)
            assert daemon.link.peer.calibration_id == sim.truth.calibration_id
            assert world.run.timing.flash_offsets_us == (20.0,)
            await ogs.wait_for(lambda: ogs.device_status == "busy")

            chip = launch(16.0, 30.0, 3.0)
            world.place_ball(at_s=loop.now + 0.02)
            await loop.advance(0.02 + SETTLE_S)
            await ogs.wait_for(lambda: ogs.device_status == "ready")
            world.shoot(at_s=loop.now + 0.03, launch=chip)
            await loop.advance(0.13)
            await ogs.wait_for(lambda: len(ogs.shots) == 1, timeout=30.0)
            sent = ogs.shots[0]["shot"]
            assert abs(sent["ballSpeed"] - chip.speed_mps) < 0.5 * MPS_PER_MPH
            assert sent["verticalLaunchAngle"] == pytest.approx(chip.vla_deg, abs=0.5)
            assert sent["horizontalLaunchAngle"] == pytest.approx(-chip.hla_deg, abs=0.5)
            # Spin from the marks on the ball: 3000 rpm, axis tilted 4 degrees.
            assert sent["spinSpeed"] == pytest.approx(3000, rel=0.05)
            assert sent["spinAxis"] == pytest.approx(-4.0, abs=2.0)  # curving left
            # The simulator was told "busy" before the shot arrived, and nothing else since.
            kinds = [(m["type"], m.get("status")) for m in ogs.received]
            assert kinds[kinds.index(("shot", None)) - 1] == ("device", "busy")
            assert kinds[-1] == ("shot", None)
            assert (tmp_path / "shots" / "loop-0001.kshot").is_file()
            assert daemon.shots_sent == 1

            # The golfer takes the driver: two flashes per frame from now on.
            await ogs.send_player("Driver", "DR", 230.0)
            await loop.until(lambda: daemon.mode == "double" and world.run.running)
            assert len(world.run.timing.flash_offsets_us) == 2
            drive = launch(72.0, 11.0, -2.0)
            world.place_ball(at_s=loop.now + 0.02, offset_mm=(3.0, 5.0))
            await loop.advance(0.02 + SETTLE_S)
            await ogs.wait_for(lambda: ogs.device_status == "ready")
            world.shoot(at_s=loop.now + 0.03, launch=drive)
            await loop.advance(0.10)
            await ogs.wait_for(lambda: len(ogs.shots) == 2, timeout=30.0)
            sent = ogs.shots[1]["shot"]
            assert abs(sent["ballSpeed"] - drive.speed_mps) < 0.5 * MPS_PER_MPH
            assert sent["verticalLaunchAngle"] == pytest.approx(drive.vla_deg, abs=0.5)
            assert sent["spinSpeed"] == pytest.approx(3000, rel=0.05)
            # The service reports a result once the simulator has acknowledged the shot.
            for _ in range(300):
                if len(results) == 2:
                    break
                await asyncio.sleep(0.01)
            assert [r.quality.ok for r in results] == [True, True]
            assert [r.mode for r in results] == ["single", "double"]

            # The replay page has both shots: the numbers, the clip the daemon sent after
            # each shot, and what the simulator made of it.
            def complete() -> bool:
                shots = viewer.state()["shots"]
                return len(shots) == 2 and all("clip" in s and "flight" in s for s in shots)

            for _ in range(300):
                if complete():
                    break
                await asyncio.sleep(0.01)
            assert complete(), viewer.state()
            state = viewer.state()
            newest, older = state["shots"]
            assert state["pi_connected"] and state["club"] == {"name": "Driver", "id": "DR"}
            assert [newest["status"], older["status"]] == ["measured", "measured"]
            assert [newest["mode"], older["mode"]] == ["double", "single"]
            assert newest["ball"]["speed_mps"] == pytest.approx(drive.speed_mps, abs=0.3)
            assert newest["flight"]["carry_m"] > older["flight"]["carry_m"] > 0
            film = newest["clip"]
            # The whole strip at half size, from 8 frames before impact past the follow-through.
            assert (film["width"], film["height"], film["impact"]) == (720, 240, 8)
            assert film["frames"] >= 25 and film["fps"] == pytest.approx(487.8, abs=0.1)
            url = f"http://127.0.0.1:{viewer.port}/clip/{quote(newest['id'])}"
            frames = np.frombuffer(await asyncio.to_thread(fetch, url), dtype=np.uint8)
            frames = frames.reshape(film["frames"], 240, 720)
            # Something bright crosses the picture after impact that was not there before.
            still = frames[0].astype(int)
            assert np.abs(frames[2].astype(int) - still).max() < 40
            assert np.abs(frames[film["impact"] + 2].astype(int) - still).max() > 60
            assert daemon.clips_sent == 2
    finally:
        await service.stop()
        await viewer.stop()
        await ogs.stop()


def test_the_daemon_refuses_cameras_that_do_not_match_the_calibration(sim):
    hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
    try:
        swapped = sim.truth.to_calibration(created="2026-01-01")
        swapped.cameras.reverse()
        with pytest.raises(HardwareMismatch, match="SIM-CAM0"):
            CaptureDaemon(CaptureConfig(), hardware, swapped)
        moved = sim.truth.to_calibration(created="2026-01-01")
        moved.cameras[1].strip_offset_y += 2
        with pytest.raises(HardwareMismatch, match="rows"):
            CaptureDaemon(CaptureConfig(), hardware, moved)
    finally:
        hardware.close()


def test_the_daemons_rough_geometry_agrees_with_the_full_camera_model(sim):
    views = camera_views(sim.truth.to_calibration(created="2026-01-01"))
    rest = np.array([[0.0, 0.0, BALL_RADIUS_MM]])
    for view, cam in zip(views, sim.truth.cameras, strict=True):
        assert view.serial == cam.serial and view.strip == cam.strip_rect
        # No lens distortion in the daemon's version, so not exact, but close.
        assert np.allclose(view.rest_px, cam.project(rest)[0], atol=1.0)
        assert 35.0 < view.ball_radius_px < 38.5  # "about 73 px across" (notes 10.7)
        assert view.px_per_mm == pytest.approx(1.70, abs=0.03)
        assert view.downrange[0] > 0.999  # image columns run along the target line


def test_the_flash_mode_follows_the_club():
    modes = CaptureConfig().modes
    assert choose_mode(modes, "DR", "", "single") == "double"
    assert choose_mode(modes, "7i", "", "single") == "double"
    assert choose_mode(modes, "pw", "", "double") == "single"
    assert choose_mode(modes, " SW ", "", "double") == "single"
    assert choose_mode(modes, "PT", "", "double") == "putt"
    assert choose_mode(modes, "putter", "", "single") == "putt"
    assert choose_mode(modes, "DR", "putt", "double") == "putt"
    assert choose_mode(modes, "", "", "single") == "single"  # nothing said: no change
    assert choose_mode(modes, "DR", "single", "double") == "single"  # an explicit mode wins
    assert choose_mode(modes, "PW", "double", "single") == "double"
