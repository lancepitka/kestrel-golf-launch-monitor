"""Daheng MER2 cameras through gxipy (the Galaxy SDK's Python package), and the control
board on its serial port.

First run on two MER2-160-227U3M on a Pi 5 on 2026-12-23 (SDK 2.4.2507, gxipy
2.0.2412), without a control board: free-running and by software trigger. What that
showed is in project notes 10.6. Still to check, with the board: Line2 triggers at
488 fps, and Line3 as ExposureActive.

gxipy comes with the Galaxy SDK, which is not redistributed here: install it from VA
Imaging's customer downloads page (tools/pi-setup/README.md says how on a Pi 5).
"""

import contextlib
import logging
import sys
import threading
import time
import types
from dataclasses import dataclass
from typing import Any

from kestrel.protocol import calibfile

from ..config import CameraConfig, CaptureConfig, NoBoardConfig
from ..controller import SerialLink
from ..interfaces import CameraFrame, Hardware
from .stand_in import StandInBoard

log = logging.getLogger(__name__)

NO_BOARD = "none"  # hardware.controller_port when there is no control board


class CameraError(RuntimeError):
    pass


@dataclass(frozen=True)
class CameraSpec:
    """Which camera, and where its capture strip is."""

    serial: str
    sensor_height: int = 1080
    strip_height: int = 480
    strip_offset_y: int = 0


def specs_from_calibration(calibration: calibfile.Calibration) -> list[CameraSpec]:
    return [
        CameraSpec(
            serial=cam.serial,
            sensor_height=cam.image_size[1],
            strip_height=cam.strip_height,
            strip_offset_y=cam.strip_offset_y,
        )
        for cam in calibration.cameras
    ]


def _stand_in_for_numpy_compat() -> None:
    """gxipy 2.0.2412 does `from numpy.compat import long`, a module NumPy has since
    removed. It wants only Python 2's name for int."""
    try:
        import numpy.compat  # noqa: F401
    except ImportError:
        module = types.ModuleType("numpy.compat")
        module.long = int
        sys.modules["numpy.compat"] = module


def load_gxipy() -> Any:
    _stand_in_for_numpy_compat()
    try:
        import gxipy
    except ImportError as exc:
        raise CameraError(
            "the Daheng camera backend needs the gxipy package, which comes with the Galaxy "
            f"SDK from VA Imaging's customer downloads page ({exc}). On a Pi, "
            "packaging/pi/install-camera-sdk.sh installs it"
        ) from exc
    except NameError as exc:
        # gxipy prints "Cannot find libgxiapi.so", carries on, and trips over it later.
        raise CameraError(
            "gxipy is installed but the Galaxy SDK's library does not load. On a Raspberry "
            "Pi 5 one of its files must be mended first: packaging/pi/install-camera-sdk.sh "
            f"does that ({exc})"
        ) from exc
    return gxipy


class Features:
    """A device's (or a stream's) settings by GenICam name."""

    def __init__(self, control: Any, serial: str) -> None:
        self._control = control
        self._serial = serial

    def has(self, name: str) -> bool:
        return bool(self._control.is_implemented(name))

    def _node(self, name: str, value: Any) -> Any:
        if isinstance(value, bool):
            return self._control.get_bool_feature(name)
        if isinstance(value, int):
            return self._control.get_int_feature(name)
        if isinstance(value, float):
            return self._control.get_float_feature(name)
        return self._control.get_enum_feature(name)

    def set(self, name: str, value: Any, *, required: bool = True) -> bool:
        """Set one feature. A missing optional feature is skipped, with a note in the log."""
        if not self.has(name):
            if required:
                raise CameraError(f"camera {self._serial} has no feature '{name}'")
            log.info("camera %s has no feature '%s'; left alone", self._serial, name)
            return False
        try:
            self._node(name, value).set(value)
        except Exception as exc:
            if required:
                raise CameraError(
                    f"camera {self._serial} refused {name} = {value!r}: {exc}"
                ) from exc
            log.warning("camera %s refused %s = %r: %s", self._serial, name, value, exc)
            return False
        return True

    def int(self, name: str, default: int = 0) -> int:
        if not self.has(name):
            return default
        return int(self._control.get_int_feature(name).get())

    def int_range(self, name: str) -> dict[str, Any]:
        return dict(self._control.get_int_feature(name).get_range())


def _strip_features(cfg: CameraConfig, height: int, offset_y: int, exposure_us: float) -> list:
    """Project notes 10.6, first bullet. (name, value, required)"""
    features = [
        ("PixelFormat", "Mono8", True),
        # The offsets go to zero first: a camera refuses a size that does not fit
        # below its present offset.
        ("OffsetX", 0, True),
        ("OffsetY", 0, True),
        ("Width", cfg.width, True),
        ("Height", height, True),
        ("OffsetY", offset_y, True),
        ("ExposureAuto", "Off", False),
        ("ExposureTime", float(exposure_us), True),
        ("GainAuto", "Off", False),
        ("Gain", float(cfg.gain_db), True),
        ("AcquisitionFrameRateMode", "Off", False),  # the frame rate comes from the triggers
    ]
    # Left to itself the camera adjusts its black level while it runs.
    features.append(("BlackLevelAuto", "Off", False))
    if cfg.black_level >= 0:
        features.append(("BlackLevel", float(cfg.black_level), False))
    if cfg.throughput_limit_bps > 0:
        features.append(("DeviceLinkThroughputLimitMode", "On", False))
        features.append(("DeviceLinkThroughputLimit", cfg.throughput_limit_bps, False))
    else:
        # The camera comes with a limit of 300 MB/s, which holds 480 rows to 433 fps.
        features.append(("DeviceLinkThroughputLimitMode", "Off", False))
    return features


def _trigger_features(cfg: CameraConfig) -> list:
    """Project notes 10.6, second bullet."""
    return [
        ("TriggerSelector", "FrameStart", False),
        ("TriggerMode", "On", True),
        ("TriggerSource", cfg.trigger_line, True),
        ("TriggerActivation", "RisingEdge", True),
        ("LineSelector", cfg.trigger_line, True),
        ("LineMode", "Input", True),
        ("LineSelector", cfg.exposure_out_line, True),
        ("LineMode", "Output", True),
        ("LineSource", "ExposureActive", True),
    ]


class GalaxyCamera:
    """One MER2 as the capture daemon's FrameSource."""

    def __init__(
        self,
        gx: Any,
        manager: Any,
        device: Any,
        serial: str,
        cfg: CameraConfig,
        *,
        height: int,
        offset_y: int,
        exposure_us: float,
    ) -> None:
        self._gx = gx
        # Kept, not used: gxipy shuts its library down, under every open camera, when
        # the last DeviceManager is garbage-collected.
        self._manager = manager
        self._device = device
        self.serial = serial
        self.width = cfg.width
        self.height = height
        self.offset_y = offset_y
        self.incomplete = 0  # frames the driver delivered damaged; thrown away
        self._streaming = False
        self._closed = False

        self.features = Features(device.get_remote_device_feature_control(), serial)
        for name, value, required in _strip_features(cfg, height, offset_y, exposure_us):
            self.features.set(name, value, required=required)
        for name, value, required in _trigger_features(cfg):
            self.features.set(name, value, required=required)
        with contextlib.suppress(Exception):
            log.info("camera %s: OffsetY range %s", serial, self.features.int_range("OffsetY"))
        ticks_per_s = self.features.int("TimestampTickFrequency", 1_000_000_000)
        self._ns_per_tick = 1e9 / ticks_per_s if ticks_per_s > 0 else 1.0

        self._stream = device.data_stream[0]
        self._stream.set_acquisition_buffer_number(cfg.buffer_frames)
        self.stream_features = Features(self._stream.get_feature_control(), serial)
        # Frames in the order exposed, and none thrown away to make room without it
        # showing in the lost-frame count.
        self.stream_features.set("StreamBufferHandlingMode", "OldestFirst", required=False)

    def set_region(self, height: int, offset_y: int) -> None:
        """Change the rows captured: the capture strip, or the full sensor for the Setup
        page. The camera must be stopped."""
        if self._streaming:
            raise CameraError(f"camera {self.serial} must be stopped to change its region")
        # The offset goes to zero first: a camera refuses a height that does not fit
        # below its present offset.
        for name, value in (("OffsetY", 0), ("Height", height), ("OffsetY", offset_y)):
            self.features.set(name, value)
        self.height, self.offset_y = height, offset_y

    def run_free(self, cfg: NoBoardConfig) -> None:
        """Take pictures without triggers, on the light there is. Stopped only."""
        longest_us = 0.9e6 / cfg.rate_fps
        self.features.set("TriggerMode", "Off")
        self.features.set("AcquisitionFrameRateMode", "On")
        self.features.set("AcquisitionFrameRate", float(cfg.rate_fps))
        if cfg.exposure_us > 0:
            self.features.set("ExposureTime", float(min(cfg.exposure_us, longest_us)))
        else:
            self.features.set("ExposureTime", float(longest_us))
            self.features.set("AutoExposureTimeMax", float(longest_us), required=False)
            self.features.set("ExposureAuto", "Continuous", required=False)
        if cfg.gain_db >= 0:
            self.features.set("Gain", float(cfg.gain_db))
        else:
            self.features.set("GainAuto", "Continuous", required=False)

    def start(self) -> None:
        self._device.stream_on()
        self._streaming = True

    def stop(self) -> None:
        if self._streaming:
            self._streaming = False
            self._device.stream_off()

    def read(self, timeout_s: float) -> CameraFrame | None:
        deadline = time.monotonic() + timeout_s
        while True:
            wait_ms = max(1, round((deadline - time.monotonic()) * 1000))
            raw = self._stream.get_image(timeout=wait_ms)
            host_ns = time.monotonic_ns()
            if raw is None:
                return None  # no frame in time
            if raw.get_status() == self._gx.GxFrameStatusList.SUCCESS:
                image = raw.get_numpy_array()
                if image is not None:
                    return CameraFrame(
                        frame_id=int(raw.get_frame_id()),
                        timestamp_ns=round(raw.get_timestamp() * self._ns_per_tick),
                        host_ns=host_ns,
                        image=image,
                    )
            # A damaged frame. Its FrameID is skipped, so the daemon counts it as lost.
            self.incomplete += 1
            if time.monotonic() >= deadline:
                return None

    def lost_frames(self) -> int:
        """Frames the driver dropped because its buffers were full."""
        return self.stream_features.int("StreamLostFrameCount")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            log.info(
                "camera %s: driver lost %d frames, %d arrived damaged",
                self.serial, self.lost_frames(), self.incomplete,
            )  # fmt: skip
        with contextlib.suppress(Exception):
            self.stop()
        self._device.close_device()


def specs_without_calibration(cfg: CaptureConfig) -> list[CameraSpec]:
    """For a unit with no calibration yet: the two cameras that are connected, in the
    order of their serial numbers. The Setup page's solve finds out which is the left
    one. Open them with `full_frame=True`."""
    gx = load_gxipy()
    count, found = gx.DeviceManager().update_device_list()
    present = sorted(str(info.get("sn")) for info in found) if count else []
    if len(present) != 2:
        raise CameraError(
            "with no calibration file to name them, exactly two cameras must be "
            f"connected. Cameras found: {', '.join(present) or 'none'}"
        )
    height = cfg.camera.sensor_height
    return [
        CameraSpec(serial=serial, sensor_height=height, strip_height=height) for serial in present
    ]


def open_cameras(
    cfg: CaptureConfig, specs: list[CameraSpec], *, full_frame: bool = False
) -> tuple[GalaxyCamera, GalaxyCamera]:
    """Open and set up the two cameras, camera 0 first.

    `full_frame` gives the whole sensor instead of the capture strip, for calibration
    captures (project notes 10.6, last bullet).
    """
    if len(specs) != 2:
        raise CameraError(f"expected 2 cameras, got {len(specs)}")
    gx = load_gxipy()
    manager = gx.DeviceManager()
    count, found = manager.update_device_list()
    present = [str(info.get("sn")) for info in found] if count else []
    cameras: list[GalaxyCamera] = []
    try:
        for spec in specs:
            if spec.serial not in present:
                raise CameraError(
                    f"camera {spec.serial} is not connected. "
                    f"Cameras found: {', '.join(present) or 'none'}"
                )
            cameras.append(
                GalaxyCamera(
                    gx,
                    manager,
                    manager.open_device_by_sn(spec.serial),
                    spec.serial,
                    cfg.camera,
                    height=spec.sensor_height if full_frame else spec.strip_height,
                    offset_y=0 if full_frame else spec.strip_offset_y,
                    exposure_us=cfg.timing.exposure_us,
                )
            )
    except Exception:
        for camera in cameras:
            camera.close()
        raise
    return cameras[0], cameras[1]


class _FreeRun:
    """The trigger train of a unit without a board: no more than whether it is on."""

    def __init__(self) -> None:
        self._on = threading.Event()
        self._run = 0

    def start(self) -> None:
        self._run += 1
        self._on.set()

    def stop(self) -> None:
        self._on.clear()

    def state(self) -> tuple[int, int]:
        return self._run, int(self._on.is_set())


class _FreeCamera:
    """A camera that runs by itself. Its frames count only while the train is on."""

    def __init__(self, camera: GalaxyCamera, train: _FreeRun) -> None:
        self._camera = camera
        self._train = train

    def __getattr__(self, name: str) -> Any:
        return getattr(self._camera, name)

    def read(self, timeout_s: float) -> CameraFrame | None:
        frame = self._camera.read(timeout_s)
        return frame if self._train.state()[1] else None


def _open_without_board(cfg: CaptureConfig, specs: list[CameraSpec], full_frame: bool) -> Hardware:
    if not cfg.no_board.rate_fps > 0:
        raise CameraError("no_board.rate_fps must be above zero")
    cameras = open_cameras(cfg, specs, full_frame=full_frame)
    try:
        for camera in cameras:
            camera.run_free(cfg.no_board)
    except Exception:
        for camera in cameras:
            camera.close()
        raise
    train = _FreeRun()
    return Hardware(
        cameras=(_FreeCamera(cameras[0], train), _FreeCamera(cameras[1], train)),
        controller=StandInBoard(train),
        description=f"Daheng cameras {cameras[0].serial} and {cameras[1].serial}, "
        "NO CONTROL BOARD: setup mode only, no shots",
        setup_only=True,
    )


def open_hardware(
    cfg: CaptureConfig, specs: list[CameraSpec], *, full_frame: bool = False
) -> Hardware:
    if not cfg.hardware.controller_port:
        raise CameraError(
            "hardware.controller_port is not set: the control board's serial port, "
            'for example /dev/ttyAMA0 on the Pi, or "none" if there is no board yet'
        )
    if cfg.hardware.controller_port == NO_BOARD:
        return _open_without_board(cfg, specs, full_frame)
    cameras = open_cameras(cfg, specs, full_frame=full_frame)
    try:
        link = SerialLink(cfg.hardware.controller_port, baudrate=cfg.hardware.controller_baud)
    except Exception as exc:
        for camera in cameras:
            camera.close()
        raise CameraError(
            f"could not open the control board at {cfg.hardware.controller_port}: {exc}"
        ) from exc
    shape = "full sensor" if full_frame else "capture strips"
    return Hardware(
        cameras=cameras,
        controller=link,
        description=f"Daheng cameras {cameras[0].serial} and {cameras[1].serial} ({shape}), "
        f"control board on {cfg.hardware.controller_port}",
    )
