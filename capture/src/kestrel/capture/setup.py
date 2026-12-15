"""Setup mode on the capture daemon's side (project notes 10.11a).

In setup mode the cameras deliver the full sensor, the triggers run slowly with one
flash per frame, and a few times a second one frame from each camera goes to the PC
as a `Still`. Everything that looks at the pictures (finding the calibration board,
focus, the solve) happens on the PC: the Pi has no imaging library.

This module holds the parts with no threads of their own. The daemon drives them.
"""

import logging
import threading

import numpy as np

from kestrel.protocol import calibfile, messages
from kestrel.protocol.messages import MODE_SINGLE, Timing

from .config import CaptureConfig
from .interfaces import CameraFrame, FrameSource

log = logging.getLogger(__name__)


class SetupError(RuntimeError):
    """A setup request that could not be carried out. The text goes to the Setup page."""


def setup_timing(cfg: CaptureConfig) -> Timing:
    """Slow triggers and one flash per frame: the full sensor cannot keep up with 488 fps."""
    return Timing(
        period_us=cfg.grab.period_ms * 1000.0,
        exposure_us=cfg.timing.exposure_us,
        flash_offsets_us=(cfg.timing.flash1_us,),
        flash_width_us=cfg.timing.flash_width_us,
    )


SETUP_MODE = MODE_SINGLE


class Stills:
    """The next frame of each camera, copied only when one has been asked for.

    The camera threads call `offer` with every frame; any other thread calls `take`.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._wanted = [False, False]
        self._held: list[tuple[int, np.ndarray] | None] = [None, None]
        self.frames = [0, 0]  # frames seen from each camera since `reset`

    def reset(self) -> None:
        with self._changed:
            self._wanted = [False, False]
            self._held = [None, None]
            self.frames = [0, 0]

    def offer(self, cam: int, frame: CameraFrame) -> None:
        self.frames[cam] += 1
        if not self._wanted[cam]:
            return
        with self._changed:
            # The camera's own buffer is only good until its next read: copy.
            self._held[cam] = (frame.frame_id, frame.image.copy())
            self._wanted[cam] = False
            self._changed.notify_all()

    def take(self, timeout_s: float) -> list[tuple[int, np.ndarray] | None]:
        """The next frame from each camera: (frame_id, pixels), or None for a camera
        that delivered nothing within `timeout_s`."""
        with self._changed:
            self._held = [None, None]
            self._wanted = [True, True]
            self._changed.wait_for(lambda: not any(self._wanted), timeout_s)
            held, self._held = self._held, [None, None]
            self._wanted = [False, False]
        return held


def still_message(
    sequence: int,
    cameras: tuple[FrameSource, FrameSource],
    frames: list[tuple[int, np.ndarray] | None],
    timing: Timing,
) -> tuple[messages.Still, bytes]:
    parts: list[bytes] = []
    described = []
    offset = 0
    for index, (camera, frame) in enumerate(zip(cameras, frames, strict=True)):
        if frame is None:
            width = height = frame_id = 0
            pixels = b""
        else:
            frame_id, image = frame
            height, width = image.shape
            pixels = image.tobytes()
        described.append(
            messages.CameraStill(
                camera=index,
                serial=camera.serial,
                width=width,
                height=height,
                offset_y=camera.offset_y,
                frame_id=frame_id,
                offset=offset,
                length=len(pixels),
            )
        )
        parts.append(pixels)
        offset += len(pixels)
    return messages.Still(sequence=sequence, cameras=described, timing=timing), b"".join(parts)


def set_region(camera: FrameSource, height: int, offset_y: int) -> None:
    """Change the rows a camera delivers. It must not be acquiring."""
    if (camera.height, camera.offset_y) == (height, offset_y):
        return
    change = getattr(camera, "set_region", None)
    if change is None:
        raise SetupError(
            f"camera {camera.serial} cannot change its picture size, so this hardware "
            "has no setup mode"
        )
    try:
        change(height, offset_y)
    except SetupError:
        raise
    except Exception as exc:
        raise SetupError(f"camera {camera.serial} refused rows {offset_y}+{height}: {exc}") from exc


def read_calibration(message: messages.InstallCalibration) -> calibfile.Calibration:
    try:
        calibration = calibfile.loads(message.document)
    except calibfile.CalibrationError as exc:
        raise SetupError(f"the calibration sent by the PC cannot be read: {exc}") from exc
    if calibration.calibration_id != message.calibration_id:
        raise SetupError(
            f"the calibration sent by the PC is '{calibration.calibration_id}', "
            f"not '{message.calibration_id}' as announced"
        )
    return calibration


def order_cameras(
    cameras: tuple[FrameSource, FrameSource], calibration: calibfile.Calibration
) -> tuple[FrameSource, FrameSource]:
    """The cameras in the order the calibration lists them (camera 0 is left of the
    target line; the solve may have found them plugged in the other way round)."""
    by_serial = {camera.serial: camera for camera in cameras}
    wanted = [cam.serial for cam in calibration.cameras]
    if sorted(by_serial) != sorted(wanted):
        raise SetupError(
            f"the calibration is for cameras {' and '.join(wanted)}, but this unit has "
            f"{' and '.join(camera.serial for camera in cameras)}"
        )
    return by_serial[wanted[0]], by_serial[wanted[1]]
