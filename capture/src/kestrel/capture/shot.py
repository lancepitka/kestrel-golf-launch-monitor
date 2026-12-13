"""Cuts one shot out of the ring buffers into the bundle sent to the PC (project notes 10.7).

Per camera the bundle holds: a few crops of the ball at rest, a crop around the ball
in every frame it was seen flying, and one background crop covering all of those as
the mat looked before the shot.
"""

from dataclasses import dataclass

import numpy as np

from kestrel.protocol.bundle import BundleBuilder, ShotBundle
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL, Timing

from .config import ShotConfig
from .geometry import CameraView
from .interfaces import Rect
from .ring import FrameRing, TelemetryLog


class RingOverrun(RuntimeError):
    """A frame the shot needed was overwritten before it could be copied out."""


@dataclass
class ShotWindow:
    """What the tracker learned about one shot. Frame numbers are trigger indices."""

    first: int  # start of the pre-impact window
    impact: int  # the frame in which the ball at rest was first seen disturbed
    last: int
    # Per camera: frame -> box around the ball images, in strip pixels.
    boxes: tuple[dict[int, Rect], dict[int, Rect]]
    rest_px: tuple[tuple[float, float], tuple[float, float]]  # ball at rest, full-sensor


def _clip(rect: Rect, strip: Rect) -> Rect | None:
    x0, y0 = max(rect[0], strip[0]), max(rect[1], strip[1])
    x1 = min(rect[0] + rect[2], strip[0] + strip[2])
    y1 = min(rect[1] + rect[3], strip[1] + strip[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1 - x0, y1 - y0


def rest_rect(view: CameraView, centre_px: tuple[float, float], cfg: ShotConfig) -> Rect | None:
    half = cfg.crop_px // 2
    return _clip(
        (round(centre_px[0]) - half, round(centre_px[1]) - half, cfg.crop_px, cfg.crop_px),
        view.strip,
    )


def flight_rect(view: CameraView, box: Rect, cfg: ShotConfig) -> Rect | None:
    """A tracker box (strip pixels) grown into the crop to send (full-sensor pixels)."""
    x, y, w, h = box
    y += view.strip[1]
    x += view.strip[0]
    limit = cfg.max_crop_px - 2 * cfg.crop_margin_px
    if w > limit:
        # Something besides the ball is in the box. The ball leads, so keep that end.
        if view.downrange[0] >= 0:
            x += w - limit
        w = limit
    pad_x = max(cfg.crop_margin_px, -(-(cfg.crop_px - w) // 2))
    pad_y = max(cfg.crop_margin_px, -(-(cfg.crop_px - h) // 2))
    return _clip((x - pad_x, y - pad_y, w + 2 * pad_x, h + 2 * pad_y), view.strip)


def _overlap(a: Rect, b: Rect) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _union(a: Rect, b: Rect) -> Rect:
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    return x0, y0, x1 - x0, y1 - y0


def _cut(ring: FrameRing, index: int, rect: Rect, strip: Rect) -> np.ndarray:
    image = ring.image(index)
    if image is None:
        raise RingOverrun(f"frame {index} is no longer in the ring")
    x, y, w, h = rect
    pixels = image[y - strip[1] : y - strip[1] + h, x - strip[0] : x - strip[0] + w].copy()
    if not ring.has(index):
        raise RingOverrun(f"frame {index} was overwritten while it was being copied")
    return pixels


def build_bundle(
    rings: tuple[FrameRing, FrameRing],
    views: tuple[CameraView, CameraView],
    telemetry: TelemetryLog,
    cfg: ShotConfig,
    window: ShotWindow,
    *,
    shot_id: str,
    mode: str,
    timing: Timing,
    calibration_id: str,
    meta: dict | None = None,
    stride: int = 1,
) -> ShotBundle:
    """`stride`: after impact only every Nth frame is put in the bundle (putting)."""
    builder = BundleBuilder(
        shot_id=shot_id,
        mode=mode,
        timing=timing,
        serials=tuple(view.serial for view in views),
        calibration_id=calibration_id,
        meta={"impact_frame": window.impact, **(meta or {})},
    )
    for cam, (ring, view) in enumerate(zip(rings, views, strict=True)):
        frames = {}
        for index in range(window.first, window.last + 1):
            if index > window.impact and (index - window.impact) % max(1, stride):
                continue
            info = ring.info(index)
            if info is None:
                continue  # dropped on its way from the camera
            frame_id, timestamp_ns, _ = info
            frames[index] = builder.add_frame(
                cam,
                frame_index=index,
                frame_id=frame_id,
                timestamp_ns=timestamp_ns,
                exposure_delay_us=telemetry.exposure_delay_us(index, cam),
            )

        at_rest = rest_rect(view, window.rest_px[cam], cfg)
        rects: dict[int, Rect] = {}
        for index in frames:
            if index < window.impact - cfg.rest_frames:
                continue
            if index >= window.impact and index in window.boxes[cam]:
                rect = flight_rect(view, window.boxes[cam][index], cfg)
                # The tracker does not look where the ball lay, so a ball that has
                # only just started moving is partly outside its box.
                if rect is not None and at_rest is not None and _overlap(rect, at_rest):
                    rect = _union(rect, at_rest)
            elif index <= window.impact:
                rect = at_rest
            else:
                rect = None
            if rect is not None:
                rects[index] = rect
        for index, rect in rects.items():
            x, y, _, _ = rect
            builder.add_crop(frames[index], CROP_BALL, x, y, _cut(ring, index, rect, view.strip))

        # The same ground before the shot, so the analysis can take the mat away.
        before = [i for i in frames if i < window.impact][: cfg.background_frames]
        if rects and before:
            x0 = min(r[0] for r in rects.values())
            y0 = min(r[1] for r in rects.values())
            x1 = max(r[0] + r[2] for r in rects.values())
            y1 = max(r[1] + r[3] for r in rects.values())
            union = (x0, y0, x1 - x0, y1 - y0)
            stack = [_cut(ring, i, union, view.strip) for i in before]
            average = np.rint(np.mean(stack, axis=0)).astype(np.uint8)
            builder.add_crop(frames[before[0]], CROP_BACKGROUND, x0, y0, average)
    return builder.build()
