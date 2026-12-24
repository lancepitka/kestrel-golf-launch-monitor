"""Cuts one shot out of the ring buffers into the bundle sent to the PC (project notes 10.7).

Per camera the bundle holds: a few crops of the ball at rest, a crop around the ball
in every frame it was seen flying, and one background crop covering all of those as
the mat looked before the shot. For club data it also holds the ground the club
head comes through on its way to the ball, in the last frames before impact and as
it was before the swing, reduced.
"""

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from kestrel.protocol.bundle import BundleBuilder, ShotBundle
from kestrel.protocol.messages import (
    CROP_BACKGROUND,
    CROP_BALL,
    CROP_CLUB,
    CROP_CLUB_BACKGROUND,
    MODE_PUTT,
    Frame,
    Timing,
)

from .config import ClubCropConfig, ShotConfig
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


def reduce_block(image: np.ndarray, scale: int) -> np.ndarray:
    """The picture reduced by `scale` each way: every block of pixels becomes its mean."""
    if scale <= 1:
        return image.copy()
    h, w = (image.shape[0] // scale) * scale, (image.shape[1] // scale) * scale
    # Adding up whole pictures is several times faster on the Pi than a sum over blocks.
    # 16 bits hold the sum of 16 x 16 pixels.
    total = np.zeros((h // scale, w // scale), dtype=np.uint16 if scale <= 16 else np.uint32)
    for row in range(scale):
        for col in range(scale):
            total += image[row:h:scale, col:w:scale]
    return (total // (scale * scale)).astype(np.uint8)


def club_rect(
    strip: Rect,
    centre_px: tuple[float, float],
    px_per_mm: float,
    forward: bool,
    cfg: ClubCropConfig,
) -> Rect | None:
    """The ground the club head comes through on its way to the ball, full-sensor pixels.

    `centre_px` is the ball at rest; `forward`: downrange is toward higher columns.
    The sides are whole multiples of the reduction.
    """
    behind, ahead = cfg.reach_mm * px_per_mm, cfg.ahead_mm * px_per_mm
    x0 = centre_px[0] - (behind if forward else ahead)
    x1 = centre_px[0] + (ahead if forward else behind)
    half = cfg.half_width_mm * px_per_mm
    y0, y1 = centre_px[1] - half, centre_px[1] + half
    rect = _clip((round(x0), round(y0), round(x1) - round(x0), round(y1) - round(y0)), strip)
    if rect is None:
        return None
    x, y, w, h = rect
    step = max(1, cfg.scale)
    w, h = w - w % step, h - h % step
    return (x, y, w, h) if w > 0 and h > 0 else None


@dataclass
class ClubLook:
    """One camera's view of the club coming in, before it is decided which frames to send."""

    frames: dict[int, Frame]  # the bundle's frames of this camera
    rect: Rect
    ground: np.ndarray  # the same area before the swing, reduced
    seen: dict[int, np.ndarray]  # frame -> reduced picture, for the frames showing the club


def look_for_club(
    frames: dict[int, Frame],
    rect: Rect,
    cfg: ClubCropConfig,
    *,
    impact: int,
    period_us: float,
    pixels: Callable[[int], np.ndarray | None],
) -> ClubLook | None:
    """The frames before impact in which one camera shows the club, or None.

    `pixels(index)` gives `rect` of a frame at full size, or None if the frame is not
    to be had. The ground before the swing comes from frames well before impact,
    which need not be among the bundle's own. A frame in which nothing differs from
    that shows no club.
    """

    def changed(a: np.ndarray, b: np.ndarray) -> bool:
        differs = np.abs(a.astype(np.int16) - b) > cfg.threshold_dn
        return int(differs.sum()) >= cfg.min_changed_px

    back = max(cfg.frames + 1, round(cfg.ground_ms * 1000.0 / period_us))
    stack = []
    for index in range(impact - back, impact - back + max(1, cfg.ground_frames)):
        full = pixels(index)
        if full is not None:
            stack.append(reduce_block(full, cfg.scale))
    if not stack or not frames:
        return None
    if changed(stack[0], stack[-1]):
        return None  # something was already moving there: no picture of the ground alone
    ground = np.rint(np.mean(stack, axis=0)).astype(np.uint8)
    seen = {}
    for index in range(impact - cfg.frames, impact):
        full = pixels(index) if index in frames else None
        if full is None:
            continue
        small = reduce_block(full, cfg.scale)
        if changed(small, ground):
            seen[index] = small
    return ClubLook(frames, rect, ground, seen) if seen else None


def add_club_crops(
    builder: BundleBuilder, looks: list[ClubLook | None], cfg: ClubCropConfig
) -> list[int]:
    """Put the club's approach into a bundle. Returns the frames that went in.

    Only frames in which both cameras show the club are of use, and both cameras get
    the same ones. A slow club is in many frames: then only `max_sent` go in, spread
    from the earliest to the last before impact, which is what the measurement gains
    most from. With fewer than two there is nothing to measure and nothing is added.
    """
    if len(looks) != 2 or looks[0] is None or looks[1] is None:
        return []
    keep = sorted(set(looks[0].seen) & set(looks[1].seen))
    limit = max(2, cfg.max_sent)
    if len(keep) > limit:
        picks = np.linspace(0, len(keep) - 1, limit).round().astype(int)
        keep = [keep[i] for i in picks]
    if len(keep) < 2:
        return []
    for look in looks:
        x, y, _, _ = look.rect
        for index in keep:
            builder.add_crop(look.frames[index], CROP_CLUB, x, y, look.seen[index], scale=cfg.scale)
        # It goes on the bundle's first frame, though it was taken before that.
        first = look.frames[min(look.frames)]
        builder.add_crop(first, CROP_CLUB_BACKGROUND, x, y, look.ground, scale=cfg.scale)
    return keep


def _overlap(a: Rect, b: Rect) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _union(a: Rect, b: Rect) -> Rect:
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    return x0, y0, x1 - x0, y1 - y0


def _cut_if_there(ring: FrameRing, index: int, rect: Rect, strip: Rect) -> np.ndarray | None:
    """As _cut, for a frame the shot can do without."""
    try:
        return _cut(ring, index, rect, strip)
    except RingOverrun:
        return None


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
    club: ClubCropConfig | None = None,
) -> ShotBundle:
    """`stride`: after impact only every Nth frame is put in the bundle (putting).

    `club`: also put in the club's approach, for club data. Not for a putt: a putter
    is in view from address on, so there is no picture of the ground without it.
    """
    builder = BundleBuilder(
        shot_id=shot_id,
        mode=mode,
        timing=timing,
        serials=tuple(view.serial for view in views),
        calibration_id=calibration_id,
        meta={"impact_frame": window.impact, **(meta or {})},
    )
    looks: list[ClubLook | None] = []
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

        if club is not None and club.enabled and mode != MODE_PUTT:
            area = club_rect(
                view.strip, window.rest_px[cam], view.px_per_mm, view.downrange[0] >= 0, club
            )
            if area is not None:
                looks.append(
                    look_for_club(
                        frames,
                        area,
                        club,
                        impact=window.impact,
                        period_us=timing.period_us,
                        pixels=lambda i, ring=ring, area=area, view=view: _cut_if_there(
                            ring, i, area, view.strip
                        ),
                    )
                )
    if club is not None:
        add_club_crops(builder, looks, club)
    return builder.build()
