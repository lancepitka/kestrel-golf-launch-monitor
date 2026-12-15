"""Measuring balls lying still on the mat: the static check of a calibration (project
notes section 9, step 5).

A ball on the mat should read one ball radius (21.3 mm) above it, and two balls a
measured distance apart should read that distance. Used by `kestrel-check-ball` and by
the Setup page.
"""

import itertools

import numpy as np

from kestrel.calibration.model import Camera, StereoRig
from kestrel.protocol import calibfile

from .ball import BallImage, detect_balls
from .stereo import StereoPoint, match

BALL_RADIUS_MM = 21.335


class CheckFailed(ValueError):
    pass


def image_origin(image: np.ndarray, cam: Camera) -> tuple[int, int]:
    """Where the image's top-left pixel is on the sensor: full frame or the capture strip."""
    height, width = image.shape
    if (width, height) == tuple(cam.image_size):
        return 0, 0
    if (width, height) == (cam.image_size[0], cam.strip_height):
        return 0, cam.strip_offset_y
    raise CheckFailed(
        f"an image of {width} x {height} is neither camera {cam.serial}'s full sensor "
        f"({cam.image_size[0]} x {cam.image_size[1]}) nor its capture strip "
        f"({cam.image_size[0]} x {cam.strip_height})"
    )


def find_balls(
    image: np.ndarray, cam: Camera, cfg, mat: np.ndarray | None = None
) -> list[BallImage]:
    if mat is not None and mat.shape != image.shape:
        raise CheckFailed(
            f"the empty-mat image is {mat.shape[1]} x {mat.shape[0]} but the ball image is "
            f"{image.shape[1]} x {image.shape[0]}"
        )
    expected_radius_px = cam.K[0, 0] * BALL_RADIUS_MM / (cam.centre[2] - BALL_RADIUS_MM)
    origin = image_origin(image, cam)
    if origin == (0, 0) and image.shape[0] > cam.strip_height:
        # The full sensor: look in the capture strip, where shots are measured. The
        # detector judges contrast over the whole picture it is given, and a ball is
        # too small a part of the full sensor to stand out.
        rows = slice(cam.strip_offset_y, cam.strip_offset_y + cam.strip_height)
        image = image[rows]
        mat = None if mat is None else mat[rows]
        origin = (0, cam.strip_offset_y)
    found = detect_balls(image, origin, expected_radius_px, cfg.ball, background=mat)
    return [ball for ball in found if ball.ok]


def measure(
    rig: StereoRig,
    image0: np.ndarray,
    image1: np.ndarray,
    cfg,
    mats: tuple[np.ndarray, np.ndarray] | None = None,
) -> tuple[list[StereoPoint], tuple[int, int]]:
    """Balls seen by both cameras, sorted along the target line, and how many each saw.

    `mats` are the same two views of the empty mat, which make the centres more exact.
    In pictures of the full sensor only balls inside the capture strips are found.
    """
    balls0 = find_balls(image0, rig.cameras[0], cfg, None if mats is None else mats[0])
    balls1 = find_balls(image1, rig.cameras[1], cfg, None if mats is None else mats[1])
    return match(rig, balls0, balls1, cfg.stereo), (len(balls0), len(balls1))


def with_origin_at(cal: calibfile.Calibration, point_mm: np.ndarray, new_id: str, created: str):
    """A copy of `cal` whose origin is on the mat under `point_mm` (the old room frame)."""
    shift = np.array([point_mm[0], point_mm[1], 0.0])
    moved = calibfile.loads(calibfile.dumps(cal))  # a deep copy
    # x_cam0 = R @ (x_new + shift) + t
    moved.room_t = (np.array(cal.room_t) + np.array(cal.room_R) @ shift).tolist()
    moved.calibration_id = new_id
    moved.created = created
    moved.notes = (
        f"{cal.notes} Origin moved {shift[0]:+.1f}, {shift[1]:+.1f} mm to a ball on the "
        f"laser cross (was {cal.calibration_id})."
    ).strip()
    return moved


def report(points: list[StereoPoint]) -> list[str]:
    lines = []
    for number, point in enumerate(points, start=1):
        x, y, z = point.position_mm
        lines.append(
            f"ball {number}: {x:+.1f} mm downrange, {y:+.1f} mm left, centre {z:.1f} mm above "
            f"the mat ({z - BALL_RADIUS_MM:+.1f} mm from a ball resting on it); "
            f"the two cameras' rays pass {point.gap_mm:.2f} mm apart"
        )
    for (a, first), (b, second) in itertools.combinations(enumerate(points, start=1), 2):
        distance = float(np.linalg.norm(first.position_mm - second.position_mm))
        lines.append(f"ball {a} to ball {b}: {distance:.1f} mm")
    return lines
