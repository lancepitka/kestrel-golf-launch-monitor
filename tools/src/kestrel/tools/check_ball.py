"""kestrel-check-ball: measure balls lying still on the mat, to check a calibration.

Give it one image from each camera, taken at the same time, of one or more balls
at rest. It reports where each ball is. A ball on the mat should read one ball
radius (21.3 mm) above it, and two balls a measured distance apart should read
that distance (project notes section 9, step 5).

With --set-origin and a single ball placed on the laser cross, it writes a copy of
the calibration whose origin (the ball's rest point) is exactly under that ball.

Images are 8-bit greyscale, either the full sensor or the capture strip.

For the height reading, also give --mat: the same two views of the empty mat, taken
before the balls were put down. Without them the mat's texture around a ball pulls
its measured centre by up to a pixel, which is several millimetres of height.
"""

import argparse
import itertools
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

from kestrel.analysis import config as analysis_config
from kestrel.analysis.ball import BallImage, detect_balls
from kestrel.analysis.stereo import StereoPoint, match
from kestrel.calibration.model import Camera, StereoRig
from kestrel.calibration.session import SessionError, read_image
from kestrel.protocol import calibfile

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
    found = detect_balls(
        image, image_origin(image, cam), expected_radius_px, cfg.ball, background=mat
    )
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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="kestrel-check-ball",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("cam0", help="image from camera 0")
    parser.add_argument("cam1", help="image from camera 1, taken at the same time")
    parser.add_argument(
        "--mat",
        nargs=2,
        metavar=("CAM0", "CAM1"),
        help="the same two views of the empty mat, for an exact height reading",
    )
    parser.add_argument("--calibration", help="default: the one in config/analysis.toml")
    parser.add_argument("--config", help="analysis settings (default config/analysis.toml)")
    parser.add_argument(
        "--set-origin",
        action="store_true",
        help="write a calibration whose origin is under the one ball in view",
    )
    parser.add_argument("--out", help="with --set-origin: the file to write")
    parser.add_argument("--overwrite", action="store_true", help="replace --out if it exists")
    args = parser.parse_args(argv)

    try:
        cfg = analysis_config.load(args.config)
        path = args.calibration or cfg.service.calibration_file
        cal = calibfile.load(path)
        rig = StereoRig.from_calibration(cal)
        mats = None
        if args.mat:
            mats = (read_image(Path(args.mat[0])), read_image(Path(args.mat[1])))
        points, seen = measure(
            rig, read_image(Path(args.cam0)), read_image(Path(args.cam1)), cfg, mats
        )
        print(
            f"calibration '{cal.calibration_id}': camera 0 sees {seen[0]} balls, camera 1 {seen[1]}"
        )
        if not points:
            raise CheckFailed(
                "no ball was found by both cameras. Is the ball lit, in the capture strip, "
                "and is this the right calibration?"
            )
        print("\n".join(report(points)))
        if mats is None:
            print("(heights are rough without --mat: see --help)")
        if args.set_origin:
            if len(points) != 1:
                raise CheckFailed(f"--set-origin needs exactly one ball in view, not {len(points)}")
            if not args.out:
                raise CheckFailed("--set-origin needs --out")
            out = Path(args.out)
            if out.exists() and not args.overwrite:
                raise CheckFailed(f"{out} already exists; give --overwrite to replace it")
            now = datetime.now()
            moved = with_origin_at(
                cal, points[0].position_mm, f"cal-{now:%Y%m%d-%H%M%S}", now.date().isoformat()
            )
            calibfile.save(moved, out)
            print(f"wrote {out} (calibration id '{moved.calibration_id}')")
    except (CheckFailed, SessionError, calibfile.CalibrationError, FileNotFoundError) as exc:
        print(f"kestrel-check-ball: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
