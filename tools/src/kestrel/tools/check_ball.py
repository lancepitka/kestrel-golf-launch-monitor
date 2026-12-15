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
import sys
from datetime import datetime
from pathlib import Path

from kestrel.analysis import config as analysis_config
from kestrel.analysis.ballcheck import (
    BALL_RADIUS_MM,
    CheckFailed,
    find_balls,
    image_origin,
    measure,
    report,
    with_origin_at,
)
from kestrel.calibration.model import StereoRig
from kestrel.calibration.session import SessionError, read_image
from kestrel.protocol import calibfile

__all__ = [
    "BALL_RADIUS_MM",
    "CheckFailed",
    "find_balls",
    "image_origin",
    "main",
    "measure",
    "report",
    "with_origin_at",
]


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
