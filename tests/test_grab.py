"""kestrel-grab on the simulated rig, in real time: the control board is driven through
its serial protocol and the cameras through the same interface as the real ones."""

import cv2
import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.calibration.model import StereoRig
from kestrel.calibration.session import Session, read_image
from kestrel.capture import grab
from kestrel.capture.config import CaptureConfig
from kestrel.capture.interfaces import CameraFrame, Hardware
from kestrel.sim import backend as sim_backend
from kestrel.sim.config import SimConfig
from kestrel.sim.world import RealClock
from kestrel.tools import check_ball


@pytest.fixture(scope="module")
def hardware():
    rig = sim_backend.open_hardware(SimConfig(), clock=RealClock(), session=False)
    yield rig
    rig.close()


def test_png_files_hold_the_pixels_exactly(tmp_path):
    image = np.random.default_rng(0).integers(0, 256, (37, 53)).astype(np.uint8)
    path = tmp_path / "deep" / "folder" / "picture.png"
    grab.write_png(path, image)
    assert np.array_equal(cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED), image)
    with pytest.raises(ValueError):
        grab.write_png(path, image.astype(np.float32))


def test_stills_of_the_mat_and_of_a_ball_measure_correctly(hardware):
    cfg = CaptureConfig()
    mats = grab.grab_pair(hardware, cfg)
    assert all(image.shape == (480, 1440) and image.dtype == np.uint8 for image in mats)
    assert 15 < mats[0].mean() < 60 and mats[0].max() < 150  # the lit mat, no ball

    world = hardware.world
    world.place_ball(world.time_s + 0.05, (25.0, -10.0))
    balls = grab.grab_pair(hardware, cfg)
    assert balls[0].max() > 200  # the ball is in the picture

    # The board ran at the slow grab rate with one flash, and is stopped again.
    assert world.run.timing.period_us == 20000.0 and len(world.run.timing.flash_offsets_us) == 1
    assert not world.run.running

    # Averaging four frames takes out half the sensor noise.
    single = CaptureConfig()
    single.grab.average = 1
    one = grab.grab_pair(hardware, single)
    flat = (slice(40, 120), slice(1200, 1400))  # mat, far from the ball
    noise_one = np.std(one[0][flat].astype(float) - balls[0][flat])
    assert 0.4 < noise_one < 3.0

    # The pictures go straight into the static check (project notes section 9, step 5).
    points, seen = check_ball.measure(
        StereoRig(cameras=hardware.world.sim.truth.cameras), *balls, AnalysisConfig(), mats
    )
    assert seen == (1, 1)
    assert np.allclose(points[0].position_mm, [25.0, -10.0, 21.335], atol=1.5)


class Stretched:
    """A simulated camera made to look like one delivering the full sensor."""

    def __init__(self, inner):
        self.inner = inner
        self.serial, self.width, self.height, self.offset_y = inner.serial, inner.width, 1080, 0

    def start(self):
        self.inner.start()

    def stop(self):
        self.inner.stop()

    def close(self):
        pass

    def read(self, timeout_s):
        frame = self.inner.read(timeout_s)
        if frame is None:
            return None
        full = np.zeros((1080, self.width), dtype=np.uint8)
        full[self.inner.offset_y : self.inner.offset_y + self.inner.height] = frame.image
        return CameraFrame(frame.frame_id, frame.timestamp_ns, frame.host_ns, full)


def test_views_build_a_session_folder_the_solver_can_read(hardware, tmp_path, monkeypatch, capsys):
    full = Hardware(
        cameras=tuple(Stretched(camera) for camera in hardware.cameras),
        controller=hardware.controller,
        description="stand-in for the full sensor",
    )
    monkeypatch.setattr(Hardware, "close", lambda self: None)  # keep the shared rig open
    opened = []
    monkeypatch.setattr(
        grab, "_open", lambda cfg, args, serials, full_frame: opened.append(serials) or full
    )
    folder = tmp_path / "session"

    with pytest.raises(SystemExit):  # a new session must be told which camera is which
        grab.main(["view", str(folder)])
    assert "--serials CAM0 CAM1" in capsys.readouterr().err

    grab.main(["view", str(folder), "--serials", "SIM-CAM0", "SIM-CAM1"])
    grab.main(["view", str(folder)])  # the serials are remembered
    grab.main(["room", str(folder)])
    assert opened == [["SIM-CAM0", "SIM-CAM1"]] * 3
    names = sorted(path.name for path in folder.iterdir())
    assert names == [
        "room_cam0.png", "room_cam1.png", "session.json",
        "view_000_cam0.png", "view_000_cam1.png", "view_001_cam0.png", "view_001_cam1.png",
    ]  # fmt: skip
    assert "1440 x 1080" in capsys.readouterr().out

    session = Session.load(folder)  # the calibration tool's own reader
    assert [camera.serial for camera in session.info.cameras] == ["SIM-CAM0", "SIM-CAM1"]
    assert session.image_size == (1440, 1080) and session.info.cameras[0].strip_height == 480
    assert sorted(session.views()) == [0, 1]
    assert session.read(session.room_path(1)).shape == (1080, 1440)
    assert read_image(session.view_path(0, 0)).max() > 0

    with pytest.raises(SystemExit):  # the cameras cannot be swapped halfway through
        grab.main(["view", str(folder), "--serials", "SIM-CAM1", "SIM-CAM0"])
    assert "was started with cameras" in capsys.readouterr().err


def test_a_camera_that_sees_no_triggers_is_reported(hardware):
    class Dead:
        serial, width, height, offset_y = "DEAD", 1440, 480, 0

        def start(self): ...
        def stop(self): ...
        def read(self, timeout_s):
            return None

    cfg = CaptureConfig()
    cfg.grab.timeout_s = 0.2
    broken = Hardware(cameras=(hardware.cameras[0], Dead()), controller=hardware.controller)
    with pytest.raises(grab.GrabFailed, match=r"camera 1 \(DEAD\) delivered 0 of 9 frames"):
        grab.grab_pair(broken, cfg)
    assert not hardware.world.run.running  # the strobe is not left running


def test_the_simulated_cameras_have_no_full_sensor(tmp_path, capsys):
    with pytest.raises(SystemExit):
        grab.main(["room", str(tmp_path / "s"), "--serials", "A", "B", "--backend", "sim"])
    assert "capture strips only" in capsys.readouterr().err
