"""The Daheng camera backend against a stand-in gxipy.

The stand-in follows the calls in Daheng's Python manual (V1.0.12). These tests show
that the backend drives that API as intended. They cannot show that a real camera
accepts the feature names and values: that needs the camera (see the module's notes).
"""

import asyncio
import gc
import logging
import sys
import time
import types

import numpy as np
import pytest

from kestrel.capture import cli
from kestrel.capture import daemon as daemon_module
from kestrel.capture.backends import galaxy
from kestrel.capture.config import CaptureConfig
from kestrel.protocol import calibfile, messages

SUCCESS, INCOMPLETE = 0, 1


class FakeFeature:
    def __init__(self, control, name, kind):
        self.control, self.name, self.kind = control, name, kind

    def set(self, value):
        if self.name in self.control.refuse:
            raise ValueError("out of range")
        self.control.sets.append((self.name, value, self.kind))
        self.control.values[self.name] = value

    def get(self):
        return self.control.values[self.name]

    def get_range(self):
        return {"min": 0, "max": 600, "inc": 2}


class FakeControl:
    def __init__(self, values=None, missing=(), refuse=()):
        self.values = dict(values or {})
        self.missing, self.refuse = set(missing), set(refuse)
        self.sets = []

    def is_implemented(self, name):
        return name not in self.missing

    def get_enum_feature(self, name):
        return FakeFeature(self, name, "enum")

    def get_int_feature(self, name):
        return FakeFeature(self, name, "int")

    def get_float_feature(self, name):
        return FakeFeature(self, name, "float")

    def get_bool_feature(self, name):
        return FakeFeature(self, name, "bool")


class FakeImage:
    def __init__(self, frame_id, ticks, status=SUCCESS, shape=(480, 1440)):
        self.frame_id, self.ticks, self.status, self.shape = frame_id, ticks, status, shape

    def get_status(self):
        return self.status

    def get_numpy_array(self):
        if self.status != SUCCESS:
            return None
        return np.full(self.shape, self.frame_id % 256, dtype=np.uint8)

    def get_frame_id(self):
        return self.frame_id

    def get_timestamp(self):
        return self.ticks


class FakeStream:
    def __init__(self):
        self.queue, self.timeouts, self.buffers = [], [], None
        self.control = FakeControl({"StreamLostFrameCount": 3})

    def set_acquisition_buffer_number(self, count):
        self.buffers = count

    def get_feature_control(self):
        return self.control

    def get_image(self, timeout=1000):
        assert isinstance(timeout, int) and timeout >= 1  # the manual: an int, in ms
        self.timeouts.append(timeout)
        return self.queue.pop(0) if self.queue else None


class FakeDevice:
    def __init__(self, serial, **control):
        self.serial = serial
        self.control = FakeControl({"TimestampTickFrequency": 1_000_000_000}, **control)
        self.data_stream = [FakeStream()]
        self.calls = []

    def get_remote_device_feature_control(self):
        return self.control

    def stream_on(self):
        self.calls.append("stream_on")

    def stream_off(self):
        self.calls.append("stream_off")

    def close_device(self):
        self.calls.append("close_device")


class FakeManager:
    devices: dict = {}

    def update_device_list(self):
        return len(self.devices), [{"sn": serial, "model_name": "MER2"} for serial in self.devices]

    def open_device_by_sn(self, serial):
        return self.devices[serial]


@pytest.fixture
def gx(monkeypatch):
    """A gxipy with two cameras attached. Returns their stand-in devices by serial."""
    devices = {"CAM-A": FakeDevice("CAM-A"), "CAM-B": FakeDevice("CAM-B")}
    manager = type("Manager", (FakeManager,), {"devices": devices})
    module = types.SimpleNamespace(
        DeviceManager=manager,
        GxFrameStatusList=types.SimpleNamespace(SUCCESS=SUCCESS, INCOMPLETE=INCOMPLETE),
    )
    monkeypatch.setitem(sys.modules, "gxipy", module)
    return devices


def calibration(serials=("CAM-A", "CAM-B")) -> calibfile.Calibration:
    eye = [[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]]
    return calibfile.Calibration(
        calibration_id="test",
        created="2026-12-12",
        cameras=[
            calibfile.CameraCalibration(
                serial=serial, image_size=(1440, 1080), K=eye, dist=[0.0] * 5, strip_offset_y=offset
            )
            for serial, offset in zip(serials, (556, 42), strict=True)
        ],
        stereo_R=eye,
        stereo_T=[0.0, 300.0, 0.0],
        room_R=eye,
        room_t=[0.0, 0.0, 2700.0],
    )


def specs(serials=("CAM-A", "CAM-B")) -> list[galaxy.CameraSpec]:
    return galaxy.specs_from_calibration(calibration(serials))


def test_the_cameras_are_set_up_as_the_notes_say(gx):
    cfg = CaptureConfig()
    cfg.camera.gain_db = 6.0
    cam0, cam1 = galaxy.open_cameras(cfg, specs())
    assert (cam0.serial, cam0.width, cam0.height, cam0.offset_y) == ("CAM-A", 1440, 480, 556)
    assert (cam1.serial, cam1.offset_y) == ("CAM-B", 42)

    sets = gx["CAM-A"].control.sets
    values = gx["CAM-A"].control.values
    assert values["PixelFormat"] == "Mono8" and values["Width"] == 1440 and values["Height"] == 480
    assert values["OffsetY"] == 556 and values["OffsetX"] == 0
    assert values["ExposureTime"] == 1300.0 and values["Gain"] == 6.0
    assert values["ExposureAuto"] == "Off" and values["GainAuto"] == "Off"
    assert values["AcquisitionFrameRateMode"] == "Off"
    assert values["TriggerMode"] == "On" and values["TriggerSource"] == "Line2"
    assert values["TriggerActivation"] == "RisingEdge"
    # Each kind of feature through its own accessor.
    kinds = {name: kind for name, _, kind in sets}
    assert kinds["PixelFormat"] == "enum" and kinds["Height"] == "int"
    assert kinds["ExposureTime"] == "float" and kinds["Gain"] == "float"
    # The offset is cleared before the size is set, and set last.
    names = [name for name, _, _ in sets]
    first_offset = names.index("OffsetY")
    assert sets[first_offset][1] == 0 and first_offset < names.index("Height")
    assert [value for name, value, _ in sets if name == "OffsetY"] == [0, 556]
    # Line2 is made an input, then Line3 an output carrying ExposureActive.
    lines = [(name, value) for name, value, _ in sets if name.startswith("Line")]
    assert lines == [
        ("LineSelector", "Line2"),
        ("LineMode", "Input"),
        ("LineSelector", "Line3"),
        ("LineMode", "Output"),
        ("LineSource", "ExposureActive"),
    ]
    # A fixed black level, and none of the camera's own 300 MB/s limit (433 fps).
    assert values["BlackLevelAuto"] == "Off" and values["BlackLevel"] == 15.0
    assert values["DeviceLinkThroughputLimitMode"] == "Off"
    assert "DeviceLinkThroughputLimit" not in values

    stream = gx["CAM-A"].data_stream[0]
    assert stream.buffers == 64
    assert stream.control.values["StreamBufferHandlingMode"] == "OldestFirst"
    assert cam0.lost_frames() == 3


def test_the_whole_sensor_for_calibration_captures(gx):
    cfg = CaptureConfig()
    cfg.camera.black_level = 4.0
    cfg.camera.throughput_limit_bps = 200_000_000
    cam0, _ = galaxy.open_cameras(cfg, specs(), full_frame=True)
    values = gx["CAM-A"].control.values
    assert (cam0.height, cam0.offset_y) == (1080, 0)
    assert values["Height"] == 1080 and values["OffsetY"] == 0
    assert values["BlackLevel"] == 4.0 and values["DeviceLinkThroughputLimit"] == 200_000_000
    assert values["DeviceLinkThroughputLimitMode"] == "On"


def test_the_device_manager_lives_as_long_as_the_cameras(gx, monkeypatch):
    # gxipy closes its library under the open cameras when the last one is collected.
    closed = []
    manager = sys.modules["gxipy"].DeviceManager
    monkeypatch.setattr(manager, "__del__", lambda self: closed.append(1), raising=False)
    cameras = galaxy.open_cameras(CaptureConfig(), specs())
    gc.collect()
    assert not closed
    del cameras
    gc.collect()
    assert closed


def test_gxipy_finds_the_numpy_module_it_imports(gx, monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy.compat", None)  # as in a NumPy without it
    galaxy.load_gxipy()
    from numpy.compat import long

    assert long is int


def test_frames_are_read_in_order_with_their_ids_and_times(gx):
    cam0, _ = galaxy.open_cameras(CaptureConfig(), specs())
    stream = gx["CAM-A"].data_stream[0]
    cam0.start()
    assert gx["CAM-A"].calls == ["stream_on"]
    stream.queue = [FakeImage(10, 5_000_000), FakeImage(11, 7_050_000)]
    first = cam0.read(0.25)
    second = cam0.read(0.25)
    assert (first.frame_id, first.timestamp_ns) == (10, 5_000_000)
    assert second.timestamp_ns - first.timestamp_ns == 2_050_000  # one frame period
    assert first.image.shape == (480, 1440) and first.image.dtype == np.uint8
    assert first.host_ns <= second.host_ns
    assert cam0.read(0.02) is None  # nothing more: a timeout, not an error
    assert stream.timeouts[0] in range(200, 251)

    # A damaged frame is thrown away and counted; the next good one is returned.
    stream.queue = [FakeImage(12, 0, status=INCOMPLETE), FakeImage(13, 11_150_000)]
    assert cam0.read(0.25).frame_id == 13 and cam0.incomplete == 1

    cam0.stop()
    cam0.stop()  # harmless twice
    cam0.close()
    cam0.close()
    assert gx["CAM-A"].calls == ["stream_on", "stream_off", "close_device"]


def test_camera_time_is_scaled_from_its_tick_rate(gx):
    gx["CAM-A"].control.values["TimestampTickFrequency"] = 125_000_000  # 8 ns ticks
    cam0, _ = galaxy.open_cameras(CaptureConfig(), specs())
    gx["CAM-A"].data_stream[0].queue = [FakeImage(1, 1000)]
    assert cam0.read(0.1).timestamp_ns == 8000


def test_the_rows_captured_can_be_changed_while_the_camera_is_stopped(gx):
    cam0, _ = galaxy.open_cameras(CaptureConfig(), specs())
    strip = (cam0.height, cam0.offset_y)
    control = gx["CAM-A"].control
    control.sets.clear()

    cam0.set_region(1080, 0)  # the whole sensor, for the Setup page
    # The offset goes to zero before the height grows: a camera refuses a height that
    # does not fit below its present offset.
    assert [(name, value) for name, value, _ in control.sets] == [
        ("OffsetY", 0),
        ("Height", 1080),
        ("OffsetY", 0),
    ]
    assert (cam0.height, cam0.offset_y) == (1080, 0)

    cam0.set_region(*strip)  # and back to the capture strip
    assert (control.values["Height"], control.values["OffsetY"]) == strip

    cam0.start()
    with pytest.raises(galaxy.CameraError, match="must be stopped"):
        cam0.set_region(1080, 0)
    cam0.stop()


def test_with_no_calibration_the_two_cameras_connected_are_used(gx):
    cfg = CaptureConfig()
    found = galaxy.specs_without_calibration(cfg)
    assert [spec.serial for spec in found] == ["CAM-A", "CAM-B"]  # in serial order
    cam0, cam1 = galaxy.open_cameras(cfg, found, full_frame=True)
    assert (cam0.height, cam0.offset_y) == (cfg.camera.sensor_height, 0)
    assert (cam1.height, cam1.offset_y) == (cfg.camera.sensor_height, 0)

    gx["CAM-C"] = FakeDevice("CAM-C")  # a third camera: which two are meant?
    with pytest.raises(galaxy.CameraError) as failure:
        galaxy.specs_without_calibration(cfg)
    assert "exactly two" in str(failure.value) and "CAM-A, CAM-B, CAM-C" in str(failure.value)


def test_a_camera_that_is_not_connected_is_named(gx):
    with pytest.raises(galaxy.CameraError) as failure:
        galaxy.open_cameras(CaptureConfig(), specs(("CAM-A", "CAM-Z")))
    message = str(failure.value)
    assert "CAM-Z" in message and "CAM-A, CAM-B" in message
    assert gx["CAM-A"].calls == ["close_device"]  # the one already opened is closed again


def test_features_a_camera_lacks_or_refuses(gx):
    # Optional ones are skipped; a required one stops the start with a clear message.
    gx["CAM-A"].control.missing = {"TriggerSelector", "AcquisitionFrameRateMode"}
    gx["CAM-B"].control.missing = {"TimestampTickFrequency"}
    cam0, cam1 = galaxy.open_cameras(CaptureConfig(), specs())
    assert "TriggerSelector" not in gx["CAM-A"].control.values
    gx["CAM-B"].data_stream[0].queue = [FakeImage(1, 777)]
    assert cam1.read(0.1).timestamp_ns == 777  # assumed to be nanoseconds

    gx["CAM-A"].control.missing = {"LineSource"}
    with pytest.raises(galaxy.CameraError, match="no feature 'LineSource'"):
        galaxy.open_cameras(CaptureConfig(), specs())
    gx["CAM-A"].control.missing = set()
    gx["CAM-A"].control.refuse = {"OffsetY"}
    with pytest.raises(galaxy.CameraError, match="refused OffsetY = 0"):
        galaxy.open_cameras(CaptureConfig(), specs())


def test_the_control_board_port(gx, monkeypatch):
    cfg = CaptureConfig()
    with pytest.raises(galaxy.CameraError, match="controller_port is not set"):
        galaxy.open_hardware(cfg, specs())

    opened = []
    monkeypatch.setattr(galaxy, "SerialLink", lambda port, **_: opened.append(port) or "link")
    cfg.hardware.controller_port = "COM7"
    hardware = galaxy.open_hardware(cfg, specs())
    assert opened == ["COM7"] and hardware.controller == "link"
    assert "CAM-A and CAM-B (capture strips)" in hardware.description

    def no_port(port, **_):
        raise OSError("could not open port")

    monkeypatch.setattr(galaxy, "SerialLink", no_port)
    for device in gx.values():
        device.calls.clear()
    with pytest.raises(galaxy.CameraError, match="control board at COM7"):
        galaxy.open_hardware(cfg, specs())
    assert all(device.calls == ["close_device"] for device in gx.values())


def test_without_the_sdk_the_message_says_where_to_get_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "gxipy", None)  # makes `import gxipy` fail
    with pytest.raises(galaxy.CameraError, match="Galaxy SDK"):
        galaxy.open_cameras(CaptureConfig(), specs())


# ---------------------------------------------------------------------- no control board


class LiveStream(FakeStream):
    """Delivers a frame every few ms. Like the SDK, a read fails if the camera is stopped
    while it waits."""

    def __init__(self, device):
        super().__init__()
        self.device, self.count = device, 0

    def get_image(self, timeout=1000):
        time.sleep(0.01)
        if self.device.calls[-1:] != ["stream_on"]:
            raise RuntimeError("DataStream.get_image: std::exception")
        self.count += 1
        shape = (self.device.control.values["Height"], 1440)
        return FakeImage(self.count, self.count * 50_000_000, shape=shape)


class FakeLink:
    """The PC, as far as the daemon can tell."""

    connected = True

    def __init__(self, cfg, hello, *, on_message, on_connect):
        self.sent = []

    async def run(self):
        await asyncio.Event().wait()

    async def send(self, message, payload=b""):
        self.sent.append(message)
        return True


@pytest.mark.parametrize("calibrated", [False, True])
def test_with_no_control_board_there_is_setup_mode_and_nothing_else(
    gx, monkeypatch, caplog, tmp_path, calibrated
):
    caplog.set_level(logging.INFO)
    for device in gx.values():
        device.data_stream = [LiveStream(device)]
    monkeypatch.setattr(daemon_module, "PcLink", FakeLink)
    monkeypatch.setattr(galaxy, "SerialLink", None)  # no serial port is opened
    cfg = CaptureConfig()
    cfg.hardware.backend, cfg.hardware.controller_port = "galaxy", "none"
    cfg.hardware.calibration_file = str(tmp_path / "calibration.json")
    cfg.link.status_interval_s = 0.05
    known = calibration() if calibrated else None
    hardware = cli.open_hardware(cfg, None, known)
    values = gx["CAM-A"].control.values
    assert values["TriggerMode"] == "Off" and values["AcquisitionFrameRate"] == 20.0
    assert values["ExposureAuto"] == "Continuous" and values["GainAuto"] == "Continuous"
    assert values["AutoExposureTimeMax"] == pytest.approx(45_000) and values["Height"] == 1080
    daemon = daemon_module.CaptureDaemon(cfg, hardware, known)

    async def until(condition):
        while not condition():
            await asyncio.sleep(0.01)

    async def session():
        running = asyncio.create_task(daemon.run())
        await until(lambda: daemon.link is not None and daemon.link.sent)
        status = daemon.link.sent[-1]
        assert status.state == messages.STATE_NO_BOARD and not status.ready
        assert status.stats["no_board"] and "board" not in status.stats
        assert status.calibration_id == ("test" if calibrated else "")
        assert sum(daemon.stills.frames) == 0

        await daemon._on_message(messages.Setup(active=True, rate_hz=20.0, expecting="live"))

        def stills():
            return [m for m in daemon.link.sent if isinstance(m, messages.Still)]

        await until(lambda: len(stills()) >= 3)
        assert daemon.state == messages.STATE_SETUP
        assert [(c.width, c.height) for c in stills()[-1].cameras] == [(1440, 1080)] * 2

        # A calibration can be made and kept, and still nothing is watched for.
        text = calibfile.dumps(calibration())
        await daemon._on_message(messages.InstallCalibration(calibration_id="test", document=text))
        await daemon._on_message(messages.Setup(active=False))
        assert daemon.setup_error == "" and daemon.calibration_id == "test"
        assert daemon.state == messages.STATE_NO_BOARD and daemon.monitor is None
        assert (tmp_path / "calibration.json").is_file()
        await daemon._on_message(messages.SetMode(club="PT"))
        assert not any(daemon.frames_received)
        daemon.stop()
        await running

    asyncio.run(asyncio.wait_for(session(), 30))
    hardware.close()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert gx["CAM-A"].calls[-2:] == ["stream_off", "close_device"]


def test_a_fixed_exposure_and_gain_without_a_board(gx):
    cfg = CaptureConfig()
    cfg.hardware.controller_port = "none"
    cfg.no_board.exposure_us, cfg.no_board.gain_db = 80_000.0, 3.0
    galaxy.open_hardware(cfg, specs(), full_frame=True)
    values = gx["CAM-B"].control.values
    assert values["ExposureTime"] == pytest.approx(45_000)  # as long as 20 a second allow
    assert values["Gain"] == 3.0
    assert values["ExposureAuto"] == "Off" and values["GainAuto"] == "Off"


def test_an_sdk_that_does_not_load_is_told_from_one_that_is_missing(tmp_path, monkeypatch):
    (tmp_path / "gxipy.py").write_text("dll.GXInitLib\n")  # as gxipy fails with no library
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "gxipy", raising=False)
    with pytest.raises(galaxy.CameraError, match="does not load.*install-camera-sdk"):
        galaxy.load_gxipy()
