"""kestrel-view: look at a shot bundle (.kshot).

Writes a contact sheet (PNG) with every crop of every camera in frame order, and
opens it. Each crop is labelled with its frame index. If the bundle carries the
simulator's ground truth, the true ball centres are marked with a cross. With --fit
the analysis is run and the circles it fitted are drawn in green.
"""

import argparse
import os
import sys
from pathlib import Path

import cv2
import numpy as np

from kestrel.protocol.bundle import ShotBundle

_PAD = 6
_LABEL_H = 16
_TRUTH_COLOUR = (60, 200, 255)  # BGR
_FIT_COLOUR = (80, 255, 80)


def contact_sheet(
    bundle: ShotBundle,
    *,
    scale: int = 2,
    max_width: int = 1800,
    overlays: dict[tuple[int, int], list[tuple[float, float, float]]] | None = None,
) -> np.ndarray:
    """One row block per camera, crops left to right in frame order.

    `overlays` maps (camera, frame_index) to circles (u, v, radius) in full-sensor
    pixels, drawn in green: the analysis passes its fits here.
    """
    truth = bundle.shot.meta.get("truth", {}).get("images", [])
    truth_by_frame: dict[tuple[int, int], list] = {}
    for image in truth:
        truth_by_frame.setdefault((image["camera"], image["frame_index"]), []).append(image)

    rows: list[np.ndarray] = []
    for cam in bundle.shot.cameras:
        tiles = []
        for frame in cam.frames:
            for crop in frame.crops:
                grey = bundle.patch(crop)
                tile = cv2.cvtColor(
                    cv2.resize(grey, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST),
                    cv2.COLOR_GRAY2BGR,
                )
                key = (cam.camera, frame.frame_index)
                for u, v, radius in (overlays or {}).get(key, []):
                    centre = (
                        round((u - crop.x + 0.5) * scale),
                        round((v - crop.y + 0.5) * scale),
                    )
                    cv2.circle(tile, centre, round(radius * scale), _FIT_COLOUR, 1, cv2.LINE_AA)
                for image in truth_by_frame.get(key, []):
                    centre = (
                        round((image["centre_px"][0] - crop.x + 0.5) * scale),
                        round((image["centre_px"][1] - crop.y + 0.5) * scale),
                    )
                    cv2.drawMarker(tile, centre, _TRUTH_COLOUR, cv2.MARKER_CROSS, 9, 1)
                label = np.full((_LABEL_H, tile.shape[1], 3), 32, np.uint8)
                cv2.putText(
                    label,
                    f"cam{cam.camera} f{frame.frame_index} {crop.kind}",
                    (3, 12),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.4,
                    (220, 220, 220),
                    1,
                    cv2.LINE_AA,
                )
                tiles.append(np.vstack([label, tile]))
        rows += _flow(tiles, max_width)
    if not rows:
        return np.full((40, 320, 3), 32, np.uint8)
    width = max(r.shape[1] for r in rows)
    padded = [
        cv2.copyMakeBorder(
            r, 0, _PAD, 0, width - r.shape[1], cv2.BORDER_CONSTANT, value=(16, 16, 16)
        )
        for r in rows
    ]
    return np.vstack(padded)


def _flow(tiles: list[np.ndarray], max_width: int) -> list[np.ndarray]:
    """Lay tiles out left to right, wrapping to a new row at `max_width`."""
    rows: list[np.ndarray] = []
    current: list[np.ndarray] = []
    width = 0
    for tile in tiles:
        if current and width + tile.shape[1] + _PAD > max_width:
            rows.append(_join(current))
            current, width = [], 0
        current.append(tile)
        width += tile.shape[1] + _PAD
    if current:
        rows.append(_join(current))
    return rows


def _join(tiles: list[np.ndarray]) -> np.ndarray:
    height = max(t.shape[0] for t in tiles)
    padded = [
        cv2.copyMakeBorder(
            t, 0, height - t.shape[0], 0, _PAD, cv2.BORDER_CONSTANT, value=(16, 16, 16)
        )
        for t in tiles
    ]
    return np.hstack(padded)


def summary(bundle: ShotBundle) -> str:
    shot = bundle.shot
    lines = [
        f"shot {shot.shot_id}  mode {shot.mode}  calibration {shot.calibration_id or '-'}",
        f"timing: period {shot.timing.period_us:g} us, flashes at "
        f"{', '.join(f'{o:g}' for o in shot.timing.flash_offsets_us)} us, "
        f"{shot.timing.flash_width_us:g} us wide",
    ]
    for cam in shot.cameras:
        crops = [c for f in cam.frames for c in f.crops]
        lines.append(
            f"camera {cam.camera} ({cam.serial}): {len(cam.frames)} frames, {len(crops)} crops, "
            f"{sum(c.length for c in crops) / 1024:.0f} kB"
        )
    ball = shot.meta.get("truth", {}).get("ball")
    if ball:
        lines.append(
            f"truth: {ball['speed_mps']:.2f} m/s, VLA {ball['vla_deg']:+.2f}, "
            f"HLA {ball['hla_deg']:+.2f}"
            + (
                f", spin {ball['total_spin_rpm']:.0f} rpm, axis {ball['spin_axis_deg']:+.1f}"
                if ball.get("total_spin_rpm") is not None
                else ", no spin"
            )
        )
    return "\n".join(lines)


def _fits(bundle: ShotBundle, calibration: str | None, config: str | None):
    """Run the analysis and return its fitted circles for the contact sheet."""
    from kestrel.analysis import config as analysis_config
    from kestrel.analysis.pipeline import ShotRejected, analyse
    from kestrel.analysis.service import load_rig

    cfg = analysis_config.load(config)
    rig = load_rig(calibration or cfg.service.calibration_file)
    try:
        analysis = analyse(bundle, rig, cfg)
    except ShotRejected as exc:
        print(f"analysis: shot rejected: {exc}")
        return None
    ball = analysis.result.ball
    print(
        f"analysis: {ball.speed_mps:.2f} m/s ({ball.speed_mph:.1f} mph), launch "
        f"{ball.vla_deg:+.2f} deg, direction {ball.hla_deg:+.2f} deg, "
        f"{int(analysis.fit.used.sum())} positions used"
    )
    return analysis.overlays


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kestrel-view", description=__doc__)
    parser.add_argument("bundle", help="a .kshot file")
    parser.add_argument("--out", help="where to write the PNG (default: next to the bundle)")
    parser.add_argument("--scale", type=int, default=2, help="magnification of each crop")
    parser.add_argument("--no-open", action="store_true", help="write the PNG but don't open it")
    parser.add_argument(
        "--fit", action="store_true", help="run the analysis and draw its ball fits in green"
    )
    parser.add_argument("--calibration", help="calibration file for --fit (default from config)")
    parser.add_argument("--config", help="analysis config for --fit")
    args = parser.parse_args(argv)

    bundle = ShotBundle.load(args.bundle)
    print(summary(bundle))
    overlays = None
    if args.fit:
        try:
            overlays = _fits(bundle, args.calibration, args.config)
        except (OSError, ValueError) as exc:
            sys.exit(f"kestrel-view: {exc}")
    out = Path(args.out) if args.out else Path(args.bundle).with_suffix(".png")
    if not cv2.imwrite(str(out), contact_sheet(bundle, scale=args.scale, overlays=overlays)):
        sys.exit(f"could not write {out}")
    print(f"contact sheet: {out}")
    if not args.no_open and hasattr(os, "startfile"):
        os.startfile(out)  # Windows: open with the default image viewer


if __name__ == "__main__":
    main()
