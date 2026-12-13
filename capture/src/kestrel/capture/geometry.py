"""What the capture daemon needs to know about each camera's view, from the calibration file.

Only rough answers are needed here (where to look for the ball, how big it appears,
which way is downrange), so this is a plain pinhole projection with NumPy and leaves
lens distortion out. That keeps OpenCV off the Pi. The analysis uses the full model
in kestrel.calibration.
"""

from dataclasses import dataclass

import numpy as np

from kestrel.protocol import calibfile

from .interfaces import Rect

BALL_RADIUS_MM = 42.67 / 2


@dataclass(frozen=True)
class CameraView:
    serial: str
    strip: Rect  # the capture strip in full-sensor coordinates
    rest_px: tuple[float, float]  # where a ball on the calibrated rest point appears
    ball_radius_px: float
    px_per_mm: float  # at mat level near the rest point
    downrange: tuple[float, float]  # unit vector in the image along +X (the target line)


def _project(K: np.ndarray, R: np.ndarray, t: np.ndarray, point: np.ndarray) -> np.ndarray:
    pc = R @ point + t
    return np.array([K[0, 0] * pc[0] / pc[2] + K[0, 2], K[1, 1] * pc[1] / pc[2] + K[1, 2]])


def camera_views(cal: calibfile.Calibration) -> tuple[CameraView, CameraView]:
    r0, t0 = np.array(cal.room_R, dtype=float), np.array(cal.room_t, dtype=float)
    rs, ts = np.array(cal.stereo_R, dtype=float), np.array(cal.stereo_T, dtype=float)
    poses = [(r0, t0), (rs @ r0, rs @ t0 + ts)]
    rest = np.array([0.0, 0.0, BALL_RADIUS_MM])
    step_mm = 100.0
    views = []
    for cam, (R, t) in zip(cal.cameras, poses, strict=True):
        K = np.array(cam.K, dtype=float)
        at_rest = _project(K, R, t, rest)
        ahead = _project(K, R, t, rest + np.array([step_mm, 0.0, 0.0]))
        along = ahead - at_rest
        scale = float(np.linalg.norm(along)) / step_mm
        depth = float((R @ rest + t)[2])
        views.append(
            CameraView(
                serial=cam.serial,
                strip=(0, cam.strip_offset_y, cam.image_size[0], cam.strip_height),
                rest_px=(float(at_rest[0]), float(at_rest[1])),
                ball_radius_px=float(K[0, 0]) * BALL_RADIUS_MM / depth,
                px_per_mm=scale,
                downrange=(
                    float(along[0] / (scale * step_mm)),
                    float(along[1] / (scale * step_mm)),
                ),
            )
        )
    return views[0], views[1]
