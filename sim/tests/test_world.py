"""The simulated world: what the cameras are shown, frame by frame, and how they deliver it."""

import time
import types
from concurrent.futures.process import BrokenProcessPool

import numpy as np
import pytest

from kestrel.capture.ring import FrameIndexer
from kestrel.protocol.result import BallLaunch
from kestrel.sim.backend import Session, open_hardware
from kestrel.sim.bundles import SimRig
from kestrel.sim.camera import SimCamera
from kestrel.sim.config import SessionConfig, SimConfig
from kestrel.sim.shot import BALL_RADIUS_MM
from kestrel.sim.world import POOL, ManualClock, RealClock, SimWorld

PERIOD_NS = 2_050_000
DRIVE = BallLaunch.from_angles(speed_mps=70.0, vla_deg=12.0, hla_deg=2.0, total_spin_rpm=2800.0)


@pytest.fixture(scope="module")
def sim() -> SimRig:
    return SimRig.build(SimConfig())


@pytest.fixture
def world(sim) -> SimWorld:
    return SimWorld(sim, ManualClock())


def patch(sim, camera: int, frame: np.ndarray, room_point, half: int = 12) -> np.ndarray:
    """The pixels of a strip frame around where a room point appears."""
    cam = sim.truth.cameras[camera]
    u, v = cam.project(np.array([room_point], dtype=float))[0]
    row, col = round(v) - cam.strip_offset_y, round(u)
    return frame[row - half : row + half, col - half : col + half]


def test_the_mat_is_empty_until_a_ball_is_put_down(sim, world):
    world.place_ball(at_s=0.02, offset_mm=(5.0, -8.0))
    run = world.start_triggers(sim.cfg.timing.timing("double"))
    rest = (5.0, -8.0, BALL_RADIUS_MM)
    for camera in (0, 1):
        before = world.image(camera, run, 2)
        assert before.shape == (480, 1440) and before.dtype == np.uint8
        assert 50 < np.median(before) < 75  # two flashes on a mat of albedo 0.15
        assert patch(sim, camera, before, rest).mean() < 110

        after = world.image(camera, run, 12)
        assert patch(sim, camera, after, rest).mean() > 200  # the ball, twice exposed
        assert not after.flags.writeable
        # Elsewhere nothing changed but the noise.
        assert abs(float(after[:, 900:].mean()) - float(before[:, 900:].mean())) < 1.0

        # A handful of noisy copies are served in turn.
        assert world.image(camera, run, 12) is world.image(camera, run, 12 + POOL)
        assert world.image(camera, run, 12) is not world.image(camera, run, 13)
        differ = world.image(camera, run, 12).astype(int) - world.image(camera, run, 13)
        assert 1.0 < differ.std() < 8.0


def test_one_flash_gives_half_the_light(sim, world):
    double = world.start_triggers(sim.cfg.timing.timing("double"))
    two = float(np.median(world.image(0, double, 0)))
    world.stop_triggers()
    single = world.start_triggers(sim.cfg.timing.timing("single"))
    one = float(np.median(world.image(0, single, 0)))
    assert single.id == double.id + 1
    assert one == pytest.approx(two / 2, abs=3.0)


def test_a_struck_ball_is_drawn_where_it_is_at_each_flash(sim, world):
    world.place_ball(at_s=0.01)
    shot = world.shoot(at_s=0.0503, launch=DRIVE)
    run = world.start_triggers(sim.cfg.timing.timing("double"))
    world.prepare()
    truth = world.shot_truth(shot, run)
    assert truth.impact_time_s == pytest.approx(
        0.0503 - PERIOD_NS / 1e9
    )  # run time, not world time
    impact_frame = int(truth.impact_time_s * 1e9 // PERIOD_NS)

    rest = (0.0, 0.0, BALL_RADIUS_MM)
    for camera in (0, 1):
        assert patch(sim, camera, world.image(camera, run, impact_frame - 1), rest).mean() > 200
        seen = 0
        for index in range(impact_frame + 1, impact_frame + 12):
            frame = world.image(camera, run, index)
            for t in run.timing.flash_times_s(index):
                position = truth.position(t)
                if 0 < position[0] < 520:  # comfortably inside the view
                    assert patch(sim, camera, frame, position, half=8).mean() > 120
                    seen += 1
            assert patch(sim, camera, frame, rest).mean() < 110  # it has left its place
        assert seen >= 6
        # Long after, the mat is empty again.
        gone = world.image(camera, run, impact_frame + 40)
        assert gone is world.image(camera, run, impact_frame + 40 + POOL)
        assert gone.max() < 200


def assert_flight_is_drawn(sim, world, shot, run, frames: int = 10) -> int:
    """Every flash of the frames after impact shows the ball where the truth puts it."""
    truth = world.shot_truth(shot, run)
    impact_frame = int(truth.impact_time_s * 1e9 // run.period_ns)
    rest = tuple(shot.rest_mm)
    seen = 0
    for camera in (0, 1):
        assert patch(sim, camera, world.image(camera, run, impact_frame - 1), rest).mean() > 150
        for index in range(impact_frame + 1, impact_frame + 1 + frames):
            frame = world.image(camera, run, index)
            for t in run.timing.flash_times_s(index):
                position = truth.position(t)
                if 0 < position[0] < 520:
                    assert patch(sim, camera, frame, position, half=8).mean() > 120
                    seen += 1
    return seen


def test_a_shot_rendered_ahead_is_the_same_shot(sim, world):
    """What a real-time world does: render first, schedule afterwards."""
    with pytest.raises(RuntimeError, match="triggers"):
        world.stage()
    double, single = sim.cfg.timing.timing("double"), sim.cfg.timing.timing("single")
    run = world.start_triggers(double)
    staged = world.stage((4.0, -6.0), DRIVE)
    assert world.shots == [] and 0 <= staged.phase_ns < PERIOD_NS and staged.first in (0, 1)
    assert set(staged.rest) == {(0, 1), (0, 2), (1, 1), (1, 2)}

    world.clock.advance(100 * PERIOD_NS)  # rendering took a while; nothing was scheduled
    shot = world.play(staged, at_s=world.time_s + 0.01, address_s=0.05)
    asked_ns = round((world.time_s + 0.06) * 1e9)
    assert 0 <= shot.impact_ns - asked_ns < PERIOD_NS  # moved by less than a frame
    assert (shot.impact_ns - run.t0_ns) % PERIOD_NS == staged.phase_ns
    assert shot.rest_mm[:2] == (4.0, -6.0) and world.shots == [shot]
    assert assert_flight_is_drawn(sim, world, shot, run) >= 12
    first_impact = shot.impact_ns

    # The triggers restart before the ball is struck: same pictures, new frame numbers.
    world.stop_triggers()
    world.clock.advance(3 * PERIOD_NS + 12_345)
    again = world.start_triggers(double)
    assert 0 <= shot.impact_ns - first_impact < PERIOD_NS and not shot.called_off
    assert (shot.impact_ns - again.t0_ns) % PERIOD_NS == staged.phase_ns
    assert assert_flight_is_drawn(sim, world, shot, again) >= 12

    # They restart with one flash per frame: the pictures are no use, the shot is off.
    world.stop_triggers()
    world.clock.advance(PERIOD_NS)
    one = world.start_triggers(single)
    assert shot.called_off and world.shots == []
    rest = (4.0, -6.0, BALL_RADIUS_MM)
    late = int((shot.impact_ns - one.t0_ns) // PERIOD_NS) + 20
    for camera in (0, 1):
        still = patch(sim, camera, world.image(camera, one, late), rest)
        assert 100 < still.mean() < 200  # still lying there, lit once

    # Staged for the wrong timing: refused, and the mat is left alone.
    assert world.shoot_staged(world.time_s + 0.01, staged) is None
    assert world.play(staged, world.time_s + 0.01, 0.05) is None
    # Struck after all, with pictures for the new timing and the same ball.
    chip = BallLaunch.from_angles(speed_mps=12.0, vla_deg=25.0, hla_deg=-3.0)
    with pytest.raises(ValueError, match="not the one"):
        world.shoot_staged(world.time_s + 0.01, world.stage((4.0, -6.0), chip))
    restaged = world.stage((4.0, -6.0), chip, orientation=staged.orientation)
    second = world.shoot_staged(world.time_s + 0.01, restaged)
    assert world.shots == [second]
    assert assert_flight_is_drawn(sim, world, second, one, frames=6) >= 6
    with pytest.raises(ValueError, match="without a shot"):
        world.shoot_staged(world.time_s + 1.0, world.stage())


def test_scenes_are_scheduled_ahead_and_make_sense(sim, world):
    world.clock.advance(1_000_000_000)
    with pytest.raises(ValueError, match="past"):
        world.place_ball(at_s=0.5)
    with pytest.raises(ValueError, match="no ball"):
        world.shoot(at_s=1.5, launch=DRIVE)
    world.place_ball(at_s=1.2)
    world.shoot(at_s=1.5, launch=DRIVE)
    with pytest.raises(ValueError, match="no ball"):
        world.shoot(at_s=1.6, launch=DRIVE)  # already struck
    world.remove_ball(at_s=1.3)  # taken away before the swing: that shot never shows
    assert len(world.shots) == 1


def test_a_cover_hides_the_ball_and_a_tripped_strobe_darkens_everything(sim, world):
    world.place_ball(at_s=0.0)
    world.cover(at_s=0.05, duration_s=0.02, level_dn=120.0)
    world.trip_strobe(at_s=0.2)
    run = world.start_triggers(sim.cfg.timing.timing("double"))
    rest = (0.0, 0.0, BALL_RADIUS_MM)
    hidden = patch(sim, 0, world.image(0, run, 28), rest)
    assert hidden.mean() == pytest.approx(120.0, abs=3.0)
    assert patch(sim, 0, world.image(0, run, 40), rest).mean() > 200  # uncovered again
    assert not world.tripped()
    world.clock.advance(300_000_000)
    assert world.tripped()
    dark = world.image(0, run, 120)
    assert dark.mean() < 5.0  # only what room light gets through the filter
    world.clear_trip()
    assert not world.tripped()


def test_the_trigger_count_follows_the_clock(sim, world):
    assert world.frames_issued() == 0
    run = world.start_triggers(sim.cfg.timing.timing("double"))
    assert world.frames_issued() == 0  # the first trigger is one period away
    world.clock.advance(PERIOD_NS)
    assert world.frames_issued() == 1
    world.clock.advance(10 * PERIOD_NS - 1)
    assert world.frames_issued() == 10
    world.stop_triggers()
    world.clock.advance(50 * PERIOD_NS)
    assert world.frames_issued() == 10
    assert not world.run.running and world.run.id == run.id


def read_all(camera: SimCamera, count: int) -> list:
    frames = []
    for _ in range(count):
        frame = camera.read(0.05)
        if frame is None:
            break
        frames.append(frame)
    return frames


def test_a_camera_delivers_each_triggered_frame_once_in_order(sim, world):
    cameras = (SimCamera(world, 0), SimCamera(world, 1))
    assert (cameras[0].serial, cameras[0].width, cameras[0].height) == ("SIM-CAM0", 1440, 480)
    assert cameras[0].offset_y == sim.truth.cameras[0].strip_offset_y
    assert cameras[0].read(0.02) is None  # not started, no triggers

    for camera in cameras:
        camera.start()
    assert cameras[0].read(0.02) is None  # started, but still no triggers
    world.start_triggers(sim.cfg.timing.timing("double"))
    world.clock.advance(PERIOD_NS)  # trigger 0 fires...
    assert cameras[0].read(0.02) is None  # ...but its frame is not read out yet
    world.clock.advance(20 * PERIOD_NS)

    firsts = []
    for camera in cameras:
        frames = read_all(camera, 50)
        firsts.append(frames[0].timestamp_ns)
        assert len(frames) == 20
        assert [f.frame_id for f in frames] == list(range(1, 21))
        steps = np.diff([f.timestamp_ns for f in frames])
        assert np.all(np.abs(steps - PERIOD_NS) < 5_000)  # the period, give or take exposure jitter
        assert frames[0].image.shape == (480, 1440)
    # Each camera has its own clock: the same instant, seconds apart.
    assert abs(firsts[0] - firsts[1]) > 1_000_000_000


def test_lost_frames_and_ignored_triggers_look_different(sim, world):
    camera = SimCamera(world, 0)
    camera.start()
    run = world.start_triggers(sim.cfg.timing.timing("double"))
    world.drop_frame(0, at_s=run.trigger_ns(4) / 1e9)
    world.miss_trigger(0, at_s=run.trigger_ns(9) / 1e9)
    world.clock.advance(16 * PERIOD_NS)
    frames = read_all(camera, 50)
    assert len(frames) == 13
    # The lost frame took a FrameID with it; the ignored trigger did not.
    assert [f.frame_id for f in frames] == [1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14]
    assert camera.dropped == 1
    assert world.exposure_delay_us(0, run, 9) is None and world.exposure_delay_us(0, run, 4) > 12

    # The capture daemon's numbering puts every frame on the right trigger regardless.
    indexer = FrameIndexer(PERIOD_NS)
    numbers = [indexer.index(f.frame_id, f.timestamp_ns) for f in frames]
    assert numbers == [0, 1, 2, 3, 5, 6, 7, 8, 10, 11, 12, 13, 14]
    assert (indexer.dropped, indexer.missed, indexer.confused) == (1, 1, 0)


def test_a_restarted_train_starts_the_frames_again_but_not_the_frame_ids(sim, world):
    camera = SimCamera(world, 0)
    camera.start()
    world.start_triggers(sim.cfg.timing.timing("double"))
    world.clock.advance(6 * PERIOD_NS)
    assert len(read_all(camera, 50)) == 5
    world.stop_triggers()
    world.clock.advance(PERIOD_NS)  # the last triggered frame still comes out
    assert [f.frame_id for f in read_all(camera, 50)] == [6]
    world.clock.advance(20 * PERIOD_NS)
    assert read_all(camera, 50) == []

    world.start_triggers(sim.cfg.timing.timing("single"))
    world.clock.advance(4 * PERIOD_NS)
    again = read_all(camera, 50)
    assert [f.frame_id for f in again] == [7, 8, 9]
    assert float(np.median(again[0].image)) < 45  # one flash now


def test_a_stepped_clock_waits_for_its_consumer(sim, world):
    camera = SimCamera(world, 0)
    camera.start()
    world.start_triggers(sim.cfg.timing.timing("double"))
    seen = []

    def consume() -> int:
        frame = camera.read(0.0005)
        if frame is not None:
            seen.append(frame.frame_id)
        return len(seen)

    world.advance(0.0205 + 0.0001, progress=consume)  # ten whole periods and a bit
    assert world.frames_issued() == 11 and seen == list(range(1, 11))
    with pytest.raises(RuntimeError):
        SimWorld(sim, RealClock()).advance(0.1)


def test_a_real_time_camera_keeps_pace_and_drops_when_nobody_reads(sim):
    world = SimWorld(sim, RealClock(speed=4.0))
    world.warm_up(sim.cfg.timing.timing("double"))
    camera = SimCamera(world, 0, buffer_frames=8)
    camera.start()
    world.start_triggers(sim.cfg.timing.timing("double"))
    began = time.monotonic()
    frames = [camera.read(0.5) for _ in range(40)]
    elapsed = time.monotonic() - began
    assert all(f is not None for f in frames)
    # 40 frames at four times 488 fps is about 20 ms; allow for a busy machine.
    assert 0.015 < elapsed < 1.0

    time.sleep(0.15)  # nobody reading: about 290 frames go by, the buffer holds 8
    late = camera.read(0.5)
    assert camera.dropped > 100
    assert late.frame_id > frames[-1].frame_id + 100


def test_the_simulated_rig_opens_as_capture_hardware(sim):
    cfg = SimConfig()
    cfg.session.kind = "idle"
    cfg.session.first_ball_s = 0.3
    cfg.session.place_error_mm = 0.0
    hardware = open_hardware(cfg, clock=RealClock(speed=4.0), sim=sim)
    try:
        assert [c.serial for c in hardware.cameras] == ["SIM-CAM0", "SIM-CAM1"]
        assert hardware.session is not None and "simulated" in hardware.description
        run = hardware.world.start_triggers(cfg.timing.timing("double"))
        deadline = time.monotonic() + 5.0
        rest = (0.0, 0.0, BALL_RADIUS_MM)
        while time.monotonic() < deadline:
            index = max(0, hardware.world.frames_issued() - 1)
            if patch(sim, 0, hardware.world.image(0, run, index), rest).mean() > 200:
                break
            time.sleep(0.02)
        else:
            pytest.fail("the session never put a ball down")
    finally:
        hardware.close()
    # With a stepped clock there is no session: the test scripts the mat itself.
    assert open_hardware(cfg, clock=ManualClock(), sim=sim).session is None


def test_a_session_stopped_in_the_middle_of_a_render_ends_quietly():
    """Closing the rig ends the render process under the session (SimWorld.close). That
    is no error when the session has been told to stop, and one when it has not."""

    class World:  # as far as a session uses one
        time_s = 0.0
        run = types.SimpleNamespace(running=True, timing=None)
        staged = 0

        def stage(self, *args, **kwargs):
            self.staged += 1
            if stop_first:
                session.stop()  # what closing the rig does first
            raise BrokenProcessPool("the render process was ended")

    cfg = SessionConfig()
    cfg.club = False
    stop_first = True
    world = World()
    session = Session(world, cfg)
    session.run()  # no error
    assert world.staged == 1

    session.run()  # and once stopped, it starts no new render
    assert world.staged == 1

    stop_first = False
    session = Session(world, cfg)
    with pytest.raises(BrokenProcessPool):
        session.run()
