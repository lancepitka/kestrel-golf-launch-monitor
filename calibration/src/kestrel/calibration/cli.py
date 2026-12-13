"""kestrel-calibrate: solve the unit's calibration from views of the ChArUco board."""

import argparse
import sys
from pathlib import Path

from kestrel.protocol import calibfile
from kestrel.protocol.config import ConfigError

from . import board, calibrate, config, solve
from .model import StereoRig
from .session import Session, SessionError, write_image


def _check_out(args: argparse.Namespace) -> None:
    """Refuse before doing the work, not after."""
    if Path(args.out).exists() and not args.overwrite:
        raise solve.CalibrationFailed(
            f"{args.out} already exists. Give another --out, or --overwrite to replace it."
        )


def _report(outcome: calibrate.Outcome) -> None:
    print("\n".join(outcome.report))
    for warning in outcome.warnings:
        print(f"WARNING: {warning}")


def _solve(args: argparse.Namespace) -> None:
    _check_out(args)
    cfg = config.load(args.config)
    session = Session.load(args.session)
    outcome = calibrate.calibrate(
        session,
        cfg,
        calibration_id=args.id,
        centre_strips=args.centre_strips,
        progress=print if args.verbose else None,
    )
    _report(outcome)
    path = calibfile.save(outcome.calibration, args.out)
    print(f"wrote {path} (calibration id '{outcome.calibration.calibration_id}')")


def _room(args: argparse.Namespace) -> None:
    _check_out(args)
    cfg = config.load(args.config)
    existing = calibfile.load(args.calibration)
    outcome = calibrate.recalibrate_room(
        Session.load(args.session),
        cfg,
        existing,
        calibration_id=args.id,
        recentre_strips=args.centre_strips,
    )
    _report(outcome)
    moved = solve.compare(StereoRig.from_calibration(existing), outcome.rig)
    print(
        f"against '{existing.calibration_id}', positions in the hitting area differ by up to "
        f"{moved['position_max_mm']:.1f} mm"
    )
    path = calibfile.save(outcome.calibration, args.out)
    print(f"wrote {path} (calibration id '{outcome.calibration.calibration_id}')")


def _board(args: argparse.Namespace) -> None:
    cfg = config.load(args.config)
    image = board.draw(cfg.board, args.px_per_mm)
    write_image(Path(args.out), image)
    width, height = board.size_mm(cfg.board)
    print(
        f"wrote {args.out}: {cfg.board.squares[0]} x {cfg.board.squares[1]} squares of "
        f"{cfg.board.square_mm} mm, {width:.0f} x {height:.0f} mm, {cfg.board.dictionary}, "
        f"{image.shape[1]} x {image.shape[0]} px. Compare it with the printed board: the "
        "markers must be in the same places."
    )


def _compare(args: argparse.Namespace) -> None:
    a = StereoRig.from_calibration(calibfile.load(args.a))
    b = StereoRig.from_calibration(calibfile.load(args.b))
    diff = solve.compare(a, b)
    print(f"'{a.calibration_id}' against '{b.calibration_id}', over the hitting area:")
    print(
        f"  position: {diff['position_rms_mm']:.2f} mm typical, "
        f"{diff['position_max_mm']:.2f} mm at most ({diff['height_max_mm']:.2f} mm in height)"
    )
    print(
        f"  over 300 mm of flight: length {diff['length_max_pct']:.3f} %, launch angle "
        f"{diff['vla_max_deg']:.3f} deg, direction {diff['hla_max_deg']:.3f} deg, at most"
    )
    for index, (cam_a, cam_b) in enumerate(zip(a.cameras, b.cameras, strict=True)):
        if cam_a.strip_rect != cam_b.strip_rect:
            print(
                f"  camera {index}: capture strip OffsetY {cam_a.strip_offset_y} "
                f"against {cam_b.strip_offset_y}"
            )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kestrel-calibrate", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(command: argparse.ArgumentParser) -> None:
        command.add_argument("--config", help="tool settings (default config/calibrate.toml)")

    def output(command: argparse.ArgumentParser) -> None:
        command.add_argument("--out", default="config/calibration.json", help="file to write")
        command.add_argument("--overwrite", action="store_true", help="replace --out if it exists")
        command.add_argument("--id", help="calibration id (default: cal-<date>-<time>)")
        command.add_argument(
            "--centre-strips",
            action="store_true",
            help="choose each camera's capture strip from the solved geometry, even if the "
            "session or the old calibration names one",
        )

    full = sub.add_parser("solve", help="lens, stereo and room from a capture session")
    full.add_argument("session", help="folder of calibration images (see calibration/README.md)")
    full.add_argument("-v", "--verbose", action="store_true", help="list what each view shows")
    common(full)
    output(full)
    full.set_defaults(func=_solve)

    room = sub.add_parser(
        "room", help="the room frame only, after the unit has moved: lenses and stereo are kept"
    )
    room.add_argument("session", help="folder holding room_cam0.png and room_cam1.png")
    room.add_argument(
        "--calibration", default="config/calibration.json", help="the calibration to update"
    )
    common(room)
    output(room)
    room.set_defaults(func=_room)

    draw = sub.add_parser("board", help="draw the board this tool expects, to check the print")
    draw.add_argument("--out", required=True, help="image file to write, e.g. board.png")
    draw.add_argument("--px-per-mm", type=float, default=5.0)
    common(draw)
    draw.set_defaults(func=_board)

    diff = sub.add_parser("compare", help="how differently two calibration files measure")
    diff.add_argument("a")
    diff.add_argument("b")
    diff.set_defaults(func=_compare)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (
        solve.CalibrationFailed,
        SessionError,
        board.BoardError,
        calibfile.CalibrationError,
        ConfigError,
        FileNotFoundError,
    ) as exc:
        print(f"kestrel-calibrate: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
