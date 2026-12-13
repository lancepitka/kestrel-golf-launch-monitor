"""Cheap image checks the capture daemon runs at frame rate.

None of this measures anything: the analysis does that from the crops. These only
have to answer "is there a ball at rest", "has it been disturbed" and "roughly where
is the ball now", fast enough for 488 frames a second in Python. NumPy only.

Images here are a camera's capture strip; rows count from the strip's first row.
Returned positions are full-sensor coordinates.
"""

import math

import numpy as np

from .config import ImpactConfig, ReadyConfig
from .geometry import CameraView
from .interfaces import Rect

_SEARCH_STEP = 2  # the ball search looks at every second pixel each way


def find_ball(image: np.ndarray, view: CameraView, cfg: ReadyConfig) -> tuple[float, float] | None:
    """Centre of a ball lying near the rest point, or None.

    Looks for one compact bright patch of about the ball's size. A hand, a club or an
    empty mat gives None.
    """
    radius = view.ball_radius_px
    half = cfg.placement_mm * view.px_per_mm + 1.5 * radius
    sx, sy, sw, sh = view.strip
    cx, cy = view.rest_px[0] - sx, view.rest_px[1] - sy
    x0, x1 = max(0, int(cx - half)), min(sw, int(cx + half) + 1)
    y0, y1 = max(0, int(cy - half)), min(sh, int(cy + half) + 1)
    if x1 - x0 < 2 * radius or y1 - y0 < 2 * radius:
        return None
    roi = image[y0:y1:_SEARCH_STEP, x0:x1:_SEARCH_STEP].astype(np.int16)
    # The mat is most of the square, so its level and spread come from the medians.
    # The threshold clears the mat's own texture, however strong that turns out to be.
    level = float(np.median(roi))
    spread = 1.4826 * float(np.median(np.abs(roi - level)))
    mask = roi > level + max(cfg.min_contrast_dn, cfg.mat_sigmas * spread)
    cols = np.flatnonzero(mask.sum(axis=0) >= 3)  # stray bright pixels do not count
    rows = np.flatnonzero(mask.sum(axis=1) >= 3)
    if cols.size == 0 or rows.size == 0:
        return None
    blob = mask[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    diameter = 2 * radius / _SEARCH_STEP
    if not all(0.75 * diameter <= extent <= 1.3 * diameter for extent in blob.shape):
        return None
    expected = math.pi * radius**2 / _SEARCH_STEP**2
    if not 0.5 * expected <= int(blob.sum()) <= 1.3 * expected:
        return None
    ys, xs = np.nonzero(blob)
    u = x0 + _SEARCH_STEP * (int(cols[0]) + float(xs.mean())) + sx
    v = y0 + _SEARCH_STEP * (int(rows[0]) + float(ys.mean())) + sy
    return u, v


class RestWatch:
    """The picture of the ball at rest, and how much of it a later frame has changed."""

    def __init__(self, view: CameraView, centre_px: tuple[float, float], cfg: ImpactConfig) -> None:
        sx, sy, sw, sh = view.strip
        half = cfg.roi_scale * view.ball_radius_px
        cx, cy = centre_px[0] - sx, centre_px[1] - sy
        step = max(1, cfg.subsample)
        self._rows = slice(max(0, int(cy - half)), min(sh, int(cy + half) + 1), step)
        self._cols = slice(max(0, int(cx - half)), min(sw, int(cx + half) + 1), step)
        self._change_dn = cfg.change_dn
        self._sum: np.ndarray | None = None
        self._count = 0
        self._reference: np.ndarray | None = None

    def add_reference(self, image: np.ndarray) -> None:
        patch = image[self._rows, self._cols].astype(np.float32)
        self._sum = patch if self._sum is None else self._sum + patch
        self._count += 1

    def finish_reference(self) -> bool:
        if self._sum is None or self._sum.size == 0:
            return False
        self._reference = np.rint(self._sum / self._count).astype(np.int16)
        return True

    def changed(self, image: np.ndarray) -> float:
        """Fraction of the watched square that differs from the reference."""
        patch = image[self._rows, self._cols].astype(np.int16)
        return float((np.abs(patch - self._reference) > self._change_dn).mean())


def reduce(image: np.ndarray, scale: int) -> np.ndarray:
    """Every `scale`-th pixel each way, as int16 so frames can be subtracted."""
    return image[::scale, ::scale].astype(np.int16)


def leading_box(
    small: np.ndarray,
    background: np.ndarray,
    threshold_dn: float,
    scale: int,
    *,
    ignore: tuple[slice, slice] | None,
    forward: bool,
    ball_px: float,
    reach_px: float,
) -> Rect | None:
    """Box around the bright thing furthest downrange in a reduced frame: the ball.

    A club head follows the ball and is bright too, so the box around everything
    bright (bright_box) can be mostly club and shaft. The ball leads. This takes the
    leading edge of what is bright, keeps the rows of whatever is there (never more
    than a ball width either side of the middle of that edge, so that a club head
    touching the ball in the picture does not bring its shaft along), and reaches
    `reach_px` back along those rows: enough for both flash images of the ball, and
    no further.

    `forward`: downrange is toward higher columns. Returns (x, y, w, h) in strip
    pixels at full resolution, or None if nothing is brighter than the pre-shot frame.
    """
    mask = (small - background) > threshold_dn
    if ignore is not None:
        mask[ignore] = False
    if not forward:
        mask = mask[:, ::-1]  # work with downrange to the right
    cols = np.flatnonzero(mask.sum(axis=0) >= 2)
    if cols.size == 0:
        return None
    lead = int(cols[-1])
    ball = max(2, round(ball_px / scale))
    reach = max(ball, round(reach_px / scale))
    window = mask[:, max(0, lead - ball + 1) : lead + 1]  # one ball width behind the edge
    # The middle of the leading edge itself: the front third of that ball width.
    centre = int(np.median(np.flatnonzero(window[:, -max(2, ball // 3) :].any(axis=1))))
    low = max(0, centre - ball)
    rows = low + np.flatnonzero(window[low : centre + ball + 1].sum(axis=1) >= 2)
    if rows.size == 0:
        return None
    # The rows of the leading object: the unbroken run nearest that middle (a gap of
    # one row is allowed).
    breaks = np.flatnonzero(np.diff(rows) > 2)
    starts = rows[np.concatenate([[0], breaks + 1])]
    ends = rows[np.concatenate([breaks, [rows.size - 1]])]
    nearest = int(np.argmin(np.maximum(0, np.maximum(starts - centre, centre - ends))))
    r0, r1 = int(starts[nearest]), int(ends[nearest])
    first = max(0, lead - reach + 1)
    inside = np.flatnonzero(mask[r0 : r1 + 1, first : lead + 1].sum(axis=0) >= 2)
    c0 = first + (int(inside[0]) if inside.size else lead - first)
    c1 = lead
    if not forward:
        c0, c1 = mask.shape[1] - 1 - c1, mask.shape[1] - 1 - c0
    return c0 * scale, r0 * scale, (c1 - c0 + 1) * scale, (r1 - r0 + 1) * scale


def bright_box(
    small: np.ndarray,
    background: np.ndarray,
    threshold_dn: float,
    scale: int,
    ignore: tuple[slice, slice] | None = None,
) -> Rect | None:
    """Box around everything in a reduced frame that is brighter than the pre-shot frame.

    Returns (x, y, w, h) in strip pixels at full resolution, or None if nothing is.
    Columns and rows with a single bright pixel are ignored as noise. `ignore` is a
    (rows, columns) region of the reduced frame to leave out: where the ball lay in
    the pre-shot frame. Once it has gone, the mat there is brighter than the ball's
    dark dots and edge were, which would otherwise look like something arriving.
    """
    mask = (small - background) > threshold_dn
    if ignore is not None:
        mask[ignore] = False
    cols = np.flatnonzero(mask.sum(axis=0) >= 2)
    if cols.size == 0:
        return None
    rows = np.flatnonzero(mask[:, cols[0] : cols[-1] + 1].sum(axis=1) >= 2)
    if rows.size == 0:
        return None
    x0, x1 = int(cols[0]) * scale, (int(cols[-1]) + 1) * scale
    y0, y1 = int(rows[0]) * scale, (int(rows[-1]) + 1) * scale
    return x0, y0, x1 - x0, y1 - y0
