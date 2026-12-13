"""Find ball images in a crop and locate each one's centre (project notes 10.9, step 2).

Three stages:

1. Blobs. Threshold between the mat level and the brightest pixels; each connected
   bright region of about the right size is a candidate. A region that is too big or
   not round is two overlapping flash images and is reported as "merged".

2. Edge fit. Along many radial lines, find the steepest drop in brightness near the
   ball's edge and fit a circle to those points, discarding the ones disturbed by
   marker dots. This gives a starting point and a roundness check.

3. Disc fit. Fit a shaded-disc model to every pixel of the ball image by least
   squares. The edge fit alone is not good enough: the strobe sits to one side of
   each lens, so one side of the ball is brighter, and an edge found from brightness
   is pulled toward the light, in opposite directions in the two cameras. The mat's
   texture just outside the ball disturbs it too. The model has terms for exactly
   those effects (a brightness ramp across the ball, a free mat level), so they stop
   leaking into the centre.

The model inside the disc is

    a0 + a1*s + a2*s^2 + (ax*x + ay*y)/r        s = sqrt(1 - rho^2)

which covers a matte ball lit from any nearby direction (the ax, ay ramp), with some
freedom in how fast it darkens toward the edge (a2). Marker dots, the gloss highlight
and saturated pixels do not fit the model and are dropped as outliers.

If the crop comes with a background (the same region before the shot), the fit is
made to (frame - background). That removes the mat's texture, which otherwise shows
both around the ball and, in double-flash mode, through it. In simulation the
background cuts the centre scatter from about 0.7 px to about 0.15 px.

Known limit: where the strobe's beam is stronger on one side of the ball than the
other, the centre is pulled toward the bright side, by up to about 0.5 px at the ends
of the view in simulation. It varies smoothly along the flight path, so it changes
the measured speed by under 0.1 %. Adding terms for it (x*s, y*s) was tried and made
things worse: across the middle of the ball a shift looks just like those terms, so
the fit can no longer tell them apart. The proper fix is a flat-field image of the
strobe's beam, which the lighting check in the build plan would provide.
"""

import math
from dataclasses import dataclass

import cv2
import numpy as np

from .config import BallDetectConfig


@dataclass(frozen=True)
class BallImage:
    u: float  # centre, full-sensor pixel coordinates
    v: float
    radius_px: float
    rms_px: float  # scatter of the edge points about the edge-fit circle
    inlier_fraction: float  # share of radial lines that agreed with that circle
    clipped: bool  # part of the ball is outside the crop
    merged: bool  # two overlapping images, or not round enough to trust
    fit_rms_dn: float = float("nan")  # disc-model residual, in 8-bit counts

    @property
    def ok(self) -> bool:
        return not (self.clipped or self.merged)


# --------------------------------------------------------------------------- edge fit


def fit_circle(x: np.ndarray, y: np.ndarray, refine: int = 2) -> tuple[float, float, float]:
    """Least-squares circle through points: algebraic start, then geometric refinement."""
    mx, my = x.mean(), y.mean()
    dx, dy = x - mx, y - my
    design = np.column_stack([dx, dy, np.ones_like(dx)])
    a, b, c = np.linalg.solve(design.T @ design, design.T @ (dx * dx + dy * dy))
    cx, cy = a / 2, b / 2
    r = np.sqrt(max(c + cx * cx + cy * cy, 1e-12))
    for _ in range(refine):  # Gauss-Newton on the true distance residual
        ex, ey = dx - cx, dy - cy
        dist = np.maximum(np.hypot(ex, ey), 1e-9)
        jac = np.column_stack([-ex / dist, -ey / dist, -np.ones_like(dist)])
        step = np.linalg.solve(jac.T @ jac, jac.T @ (r - dist))
        cx, cy, r = cx + step[0], cy + step[1], r + step[2]
    return float(cx + mx), float(cy + my), float(r)


def _edge_points(
    image: np.ndarray, cx: float, cy: float, radius: float, cfg: BallDetectConfig, outer: float
):
    """Steepest brightness drop along each radial line, out to `outer` times `radius`.

    Returns (x, y, visible, limb): edge points for the lines that lie inside the image,
    the fraction of lines that do, and the radius at which the ball's brightness has
    all but run out (None if that is unclear). A ball lit from near the camera fades
    toward its edge, so the steepest drop lies a pixel or two inside the true edge;
    `limb` is the better starting radius for the disc fit.
    """
    angles = np.linspace(0, 2 * np.pi, cfg.rays, endpoint=False)
    radii = np.arange(cfg.search_inner * radius, outer * radius, cfg.step_px)
    if len(radii) < 8:
        return np.empty(0), np.empty(0), 0.0, None
    cos, sin = np.cos(angles)[:, None], np.sin(angles)[:, None]
    map_x = (cx + radii[None, :] * cos).astype(np.float32)
    map_y = (cy + radii[None, :] * sin).astype(np.float32)
    h, w = image.shape
    inside = ((map_x >= 0) & (map_x <= w - 1) & (map_y >= 0) & (map_y <= h - 1)).all(axis=1)
    profiles = cv2.remap(image, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

    # Derivative along each line, smoothed over about one pixel.
    sigma = 1.0 / cfg.step_px
    smooth = cv2.GaussianBlur(profiles, (0, 0), sigmaX=sigma, sigmaY=1e-3)
    grad = np.gradient(smooth, axis=1)
    idx = np.clip(np.argmin(grad, axis=1), 1, len(radii) - 2)
    rows = np.arange(len(angles))
    g0, g1, g2 = grad[rows, idx - 1], grad[rows, idx], grad[rows, idx + 1]
    curvature = g0 - 2 * g1 + g2
    flat = np.abs(curvature) < 1e-9
    offset = np.where(flat, 0.0, 0.5 * (g0 - g2) / np.where(flat, 1.0, curvature))
    edge_r = radii[idx] + np.clip(offset, -1, 1) * cfg.step_px

    # A line whose steepest drop is at the end of the window found no edge.
    found = inside & (idx > 1) & (idx < len(radii) - 2) & (g1 < 0)
    x = cx + edge_r * np.cos(angles)
    y = cy + edge_r * np.sin(angles)

    limb = None
    if inside.any():
        profile = np.median(smooth[inside], axis=0)  # the median ignores dots
        inner, outer = float(profile[:4].mean()), float(profile[-4:].mean())
        low = np.flatnonzero(profile < outer + cfg.limb_fraction * (inner - outer))
        if inner > outer and len(low) and low[0] > 0:
            limb = float(radii[low[0]])
    return x[found], y[found], float(inside.mean()), limb


def _robust_circle(x: np.ndarray, y: np.ndarray, cfg: BallDetectConfig):
    """Circle fit that drops edge points pulled off by marker dots. Returns (cx, cy, r, keep)."""
    keep = np.ones(len(x), dtype=bool)
    cx, cy, r = fit_circle(x, y, refine=0)
    for _ in range(4):
        resid = np.hypot(x - cx, y - cy) - r
        centre = np.median(resid[keep])
        spread = 1.4826 * np.median(np.abs(resid[keep] - centre))
        limit = min(cfg.outlier_px, max(2.5 * spread, 0.1))
        new_keep = np.abs(resid - centre) < limit
        if new_keep.sum() < 12 or np.array_equal(new_keep, keep):
            break
        keep = new_keep
        cx, cy, r = fit_circle(x[keep], y[keep], refine=0)
    cx, cy, r = fit_circle(x[keep], y[keep])
    return cx, cy, r, keep


# --------------------------------------------------------------------------- disc fit


_TABLE_STEP_PX = 0.1  # spacing of the tabulated radial profiles
_LOOKUP_PER_STEP = 5  # the lookup table is this many times finer (by interpolation)


def _radial_profiles(d: np.ndarray, r: float, blur_px: float) -> np.ndarray:
    """The disc's two edge shapes, and their slopes, at distances `d` from its centre.

    Returns (4, len(d)): cover, d(cover)/dd, shade, d(shade)/dd, where cover is 1 inside
    the disc and 0 outside, and shade is sqrt(1 - (d/r)^2), the brightness of a matte
    ball lit from the camera. Both are smoothed by the lens blur. They depend only on
    the distance from the centre, so they are worked out once on a 1D table and looked
    up for each pixel (nearest entry of a finer copy of the table), which is far
    quicker than blurring images.
    """
    step = _TABLE_STEP_PX
    pad = 8.0 * blur_px + 1.0
    grid = np.arange(-pad, float(d.max()) + pad, step)  # the part below zero mirrors
    dist = np.abs(grid)
    shade = np.sqrt(np.clip(1.0 - (dist / r) ** 2, 0.0, None))
    if blur_px > 0:
        offsets = np.arange(-4.0 * blur_px, 4.0 * blur_px + step / 2, step)
        kernel = np.exp(-0.5 * (offsets / blur_px) ** 2)
        kernel /= kernel.sum()
        cover = np.convolve((dist < r).astype(float), kernel, mode="same")
        shade = np.convolve(shade, kernel, mode="same")
    else:
        cover = np.clip(r - dist + 0.5, 0.0, 1.0)  # a pixel on the edge is part covered
    fine_step = step / _LOOKUP_PER_STEP
    fine = np.arange(grid[0], grid[-1], fine_step)
    tables = np.stack(
        [np.interp(fine, grid, t) for t in (cover, _slope(cover), shade, _slope(shade))]
    )
    index = np.rint((d - fine[0]) / fine_step).astype(np.intp)
    return np.take(tables, np.minimum(index, len(fine) - 1), axis=1)


def _slope(table: np.ndarray) -> np.ndarray:
    """Slope of a tabulated profile, taken across two pixels rather than at a point.

    The shading profile is a square root at the ball's edge, far from a straight line
    over the half pixel or so that a step may need to cover. The exact slope there is
    much steeper than the average slope, and steps worked out from it fall well
    short; the fit then creeps instead of converging. The slope across two pixels is
    what a difference between neighbouring pixels of the model image would give.
    """
    half = round(1.0 / _TABLE_STEP_PX)
    padded = np.pad(table, half, mode="edge")
    return (padded[2 * half :] - padded[: -2 * half]) / (2 * half * _TABLE_STEP_PX)


def _solve(rows: np.ndarray, target: np.ndarray, weight: np.ndarray) -> np.ndarray:
    """Weighted least squares for a handful of unknowns: rows is (unknowns, pixels).

    Pixels to leave out carry zero weight, which is much quicker than copying the
    rest out. Solved through the normal equations.
    """
    weighted = rows * weight
    solution, *_ = np.linalg.lstsq(weighted @ rows.T, weighted @ target, rcond=1e-12)
    return solution


def _within_limits(resid, inside, sample, sigma: float) -> np.ndarray:
    """Which residuals are no more than `sigma` robust deviations out, judged separately
    inside and outside the disc. `sample` marks the pixels the spread is taken from."""
    limit = np.empty_like(resid)
    for region in (inside, ~inside):
        values = np.abs(resid[region & sample])
        spread = 1.4826 * float(np.median(values)) if values.size else 1.0
        limit[region] = sigma * max(spread, 1.0)
    return np.abs(resid) < limit


def refine_disc(
    image: np.ndarray,
    cx: float,
    cy: float,
    r: float,
    cfg: BallDetectConfig,
    background: np.ndarray | None = None,
    exclude: tuple[float, float, float] | None = None,
) -> tuple[float, float, float, float] | None:
    """Fit the shaded-disc model, starting from (cx, cy, r). Returns (cx, cy, r, rms_dn).

    `image` is the raw crop. `background`, if given, is the same region before the
    shot. `exclude` is a circle (x, y, r) to leave out: where the resting ball sits
    in the background.
    """
    h, w = image.shape
    reach = cfg.model_window * r + 3.0  # room for the centre and radius to move
    x0, x1 = max(0, int(cx - reach)), min(w, int(cx + reach) + 2)
    y0, y1 = max(0, int(cy - reach)), min(h, int(cy + reach) + 2)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    ys, xs = np.mgrid[y0:y1, x0:x1]
    pixels = image[y0:y1, x0:x1]
    pick = (np.hypot(xs - cx, ys - cy) < reach) & (pixels < cfg.saturation_dn)
    if exclude is not None:
        pick &= np.hypot(xs - exclude[0], ys - exclude[1]) > exclude[2]
    if np.count_nonzero(pick) < 200:
        return None
    # From here on, only the picked pixels, as flat arrays.
    xs, ys = xs[pick].astype(np.float64), ys[pick].astype(np.float64)
    target = pixels[pick].astype(np.float64)
    backdrop = None
    if background is not None:
        backdrop = background[y0:y1, x0:x1][pick].astype(np.float64)
        target -= backdrop

    joint = np.empty((9, len(target)))  # rows: d/d(cx), d/d(cy), d/d(r), then the six terms
    terms = joint[3:]
    fits = None  # per pixel: False where a dot or the gloss highlight is
    amps = None
    rms = float("nan")
    for _ in range(cfg.model_iterations):
        dx, dy = xs - cx, ys - cy
        d = np.hypot(dx, dy)
        cover, cover_slope, shade, shade_slope = _radial_profiles(d, r, cfg.model_blur_px)
        inside = d < r
        terms[0] = cover  # constant inside
        terms[1] = shade  # matte shading, light on the axis
        terms[2] = np.clip(1.0 - (d / r) ** 2, 0.0, None)  # darkens faster or slower
        terms[3] = dx / r * cover  # light off to one side: a ramp across the disc
        terms[4] = dy / r * cover
        # With a background the target is zero outside the ball, and inside it a share
        # of the mat's light is missing. Without one, the mat is a free constant.
        terms[5] = (1.0 - cover) if backdrop is None else cover * backdrop
        weight = np.where(inside, 1.0, cfg.outside_weight) * (d < cfg.model_window * r)
        if amps is None:
            # First pass: brightness terms only, to find the pixels that do not fit
            # (dots, gloss). Pixels near the edge are kept whatever they look like:
            # there the misfit is the error in the starting position, which is the
            # very thing the steps below have to see.
            amps = _solve(terms, target, weight)
            fits = _within_limits(
                target - amps @ terms, inside, weight > 0, cfg.model_outlier_sigma
            )
            fits |= np.abs(d - r) < cfg.model_edge_guard_px
        weight *= fits
        if np.count_nonzero(weight) < 200:
            return None

        # A Gauss-Newton step for centre and radius, solved together with the
        # brightness terms. Moving the disc moves the model the other way, so the
        # sensitivity to the centre is minus the model's own gradient. The mat's
        # texture (the backdrop) stays put; only the disc's outline moves across it.
        outline = amps[0] + (amps[3] * dx + amps[4] * dy) / r
        outline += -amps[5] if backdrop is None else amps[5] * backdrop
        radial = outline * cover_slope + amps[1] * shade_slope
        radial -= amps[2] * np.where(inside, 2.0 * d / r**2, 0.0)
        radial /= np.maximum(d, 1e-6)
        grad_x = radial * dx + amps[3] / r * cover
        grad_y = radial * dy + amps[4] / r * cover
        joint[0] = -grad_x
        joint[1] = -grad_y
        joint[2] = -(dx * grad_x + dy * grad_y) / r
        solution = _solve(joint, target, weight)
        step = np.clip(solution[:3], -1.5, 1.5)
        amps = solution[3:]
        cx, cy, r = cx + step[0], cy + step[1], r + step[2]

        resid = target - solution @ joint
        used = weight > 0
        if (used & inside).any():
            rms = float(np.sqrt(np.mean(resid[used & inside] ** 2)))
        fits = _within_limits(resid, inside, used, cfg.model_outlier_sigma)
        if np.abs(step).max() < cfg.model_converged_px:
            break
    return float(cx), float(cy), float(r), rms


# --------------------------------------------------------------------------- detection


def detect_balls(
    patch: np.ndarray,
    origin: tuple[int, int],
    expected_radius_px: float,
    cfg: BallDetectConfig,
    *,
    background: np.ndarray | None = None,
    exclude: tuple[float, float, float] | None = None,
    refine: bool = True,
) -> list[BallImage]:
    """Ball images in one crop, left to right.

    `origin` is the crop's top-left in full-sensor coordinates; the results are in
    full-sensor coordinates too. `expected_radius_px` is a ball at mat level.

    `background` is the same region before the shot (same shape as `patch`). With it,
    only things that have changed since then are found, so a ball still at rest is
    not. `exclude` is the resting ball as (u, v, radius) in full-sensor coordinates.

    `refine=False` stops after the edge fit, which is several times quicker and good
    to about half a pixel: enough for the resting ball.
    """
    image = patch.astype(np.float32)
    if background is not None:
        background = background.astype(np.float32)
    if exclude is not None:
        exclude = (exclude[0] - origin[0], exclude[1] - origin[1], exclude[2])
    changed = image if background is None else image - background
    blobs = cv2.GaussianBlur(changed, (0, 0), cfg.blob_sigma_px)
    mat = float(np.median(blobs))
    peak = float(np.percentile(blobs, 99.5))
    if peak - mat < cfg.min_contrast_dn:
        return []
    mask = (blobs > mat + cfg.threshold_fraction * (peak - mat)).astype(np.uint8)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    edges = cv2.GaussianBlur(changed, (0, 0), cfg.edge_sigma_px)

    r_min = cfg.radius_min_ratio * expected_radius_px
    r_max = cfg.radius_max_ratio * expected_radius_px
    found: list[BallImage] = []
    for contour in contours:
        moments = cv2.moments(contour)
        area = moments["m00"]
        if area <= 0:
            continue
        radius = float(np.sqrt(area / np.pi))
        if radius < r_min:
            continue  # speck of mat texture or a sliver at the crop's edge
        cx, cy = moments["m10"] / area, moments["m01"] / area
        _, (side_a, side_b), _ = cv2.minAreaRect(contour)
        aspect = max(side_a, side_b) / max(min(side_a, side_b), 1e-6)
        if radius > r_max or aspect > cfg.max_aspect:
            # Not round: two images run together, or a ball cut off by the crop's edge.
            bx, by, bw, bh = cv2.boundingRect(contour)
            cut = bx == 0 or by == 0 or bx + bw == image.shape[1] or by + bh == image.shape[0]
            found.append(_reject(cx, cy, radius, origin, merged=not cut, clipped=cut))
            continue

        edge_fit = None
        visible = 0.0
        limb = None
        # The first search starts from the blob, which is always smaller than the ball
        # (by more when a bright highlight raises the threshold), so it looks further out.
        for outer in (cfg.search_outer_first, cfg.search_outer):
            x, y, visible, limb = _edge_points(edges, cx, cy, radius, cfg, outer)
            if len(x) < cfg.rays * 0.3:
                break
            fx, fy, fr, keep = _robust_circle(x, y, cfg)
            resid = np.hypot(x[keep] - fx, y[keep] - fy) - fr
            edge_fit = (float(np.sqrt(np.mean(resid**2))), keep.sum() / cfg.rays)
            settled = math.hypot(fx - cx, fy - cy) < 1.0 and abs(fr - radius) < 0.06 * radius
            cx, cy, radius = fx, fy, fr
            if settled:
                break  # the search window was already well placed
        clipped = visible < cfg.min_visible_fraction
        if edge_fit is None:
            found.append(_reject(cx, cy, radius, origin, merged=not clipped, clipped=clipped))
            continue
        rms, inliers = edge_fit
        poor = rms > cfg.max_rms_px or inliers < cfg.min_inlier_fraction * visible

        fit_rms = float("nan")
        if refine and not (poor or clipped):
            # Start from the limb if the search found a believable one: it is never
            # inside the steepest drop, nor far outside it.
            start = limb if limb is not None and radius <= limb <= radius + 4.0 else radius
            refined = refine_disc(image, cx, cy, start, cfg, background, exclude)
            if refined is None:
                poor = True
            else:
                cx, cy, radius, fit_rms = refined
        found.append(
            BallImage(
                u=cx + origin[0],
                v=cy + origin[1],
                radius_px=radius,
                rms_px=rms,
                inlier_fraction=float(inliers),
                clipped=clipped,
                merged=poor and not clipped,
                fit_rms_dn=fit_rms,
            )
        )
    return sorted(found, key=lambda b: b.u)


def _reject(cx, cy, radius, origin, *, merged=False, clipped=False) -> BallImage:
    return BallImage(
        u=cx + origin[0],
        v=cy + origin[1],
        radius_px=radius,
        rms_px=float("nan"),
        inlier_fraction=0.0,
        clipped=clipped,
        merged=merged,
    )
