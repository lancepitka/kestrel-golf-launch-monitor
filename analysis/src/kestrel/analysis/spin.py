"""Spin from the ball's markings (project notes 10.9, step 6).

The ball is a rigid sphere turning at a constant rate while it is in view. So a mark
seen at one place on the ball in one image must be at a predictable place in every
other image, given the spin vector. The spin is the vector that makes the marks in
all the images agree.

1. Views. For each ball image, the launch fit says where the ball was. Its image is
   cut out and reduced to an ink map: how much darker each pixel is than a clean ball
   would be there. "A clean ball" is a smooth shading model fitted to the image
   itself, so the ball's fall-off toward its edge is not mistaken for ink, and the
   gloss highlight is masked. Each pixel on the ball corresponds to a direction from
   the ball's centre, so the map is a picture of part of the ball's surface.

2. Score. For a candidate spin and a pair of views, the inked points of the first
   are turned by the rotation the spin gives over the time between them, and looked
   up in the second view's ink map. The score is the share that land on ink, over
   those that land where the second view can see.

3. Search. A coarse grid over spin vectors, scored on the pairs closest in time,
   where even a fast spin has turned the ball least. The best few candidates are
   then refined on pairs further and further apart in time, which sharpens the
   answer in proportion.

4. Each camera is searched on its own and the two answers are compared. They see
   nearly the same side of the ball, so this adds little information, but the two
   searches can run side by side and a disagreement exposes a wrong answer.

Limit: the ball must show some of the same surface in consecutive images. Beyond
about 120 degrees of turn between them it does not. With one flash per frame at
2.05 ms that is about 10 000 rpm; with two flashes (0.85 ms) it is out of reach.

Nothing here knows what the pattern is. Any markings without symmetry will do, and
candidate patterns can be compared in simulation before a ball is marked.

The grid is laid out in backspin, sidespin and rifle spin about the launch direction,
with limits from the config. Those limits are also what rules out aliases: the same
pair of images is matched by the true spin and by spins a whole turn per time gap
away from it, tens of thousands of rpm off, far outside any golf shot.
"""

import math
from concurrent.futures import Executor
from dataclasses import dataclass

import cv2
import numpy as np

from kestrel.calibration.model import Camera, StereoRig
from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL

from .config import SpinConfig
from .launch import LaunchFit

BALL_RADIUS_MM = 21.335
RPM_PER_RAD_S = 60.0 / (2.0 * math.pi)


@dataclass
class BallView:
    """One image of the ball, reduced to where its ink is."""

    camera: int
    frame_index: int
    t_s: float
    origin: np.ndarray  # full-sensor pixel of the map's [0, 0]
    centre: np.ndarray  # the ball centre's pixel, in map coordinates
    jacobian: np.ndarray  # (2, 3): pixels moved per unit of surface direction, room frame
    axis: np.ndarray  # unit vector from the ball centre toward the camera, room frame
    ink: np.ndarray  # (h, w) 0..1, slightly blurred
    valid: np.ndarray  # (h, w) bool: on the ball, clear of its edge, not washed out
    points: np.ndarray  # (K, 3) surface directions of inked pixels, room frame
    ink_fraction: float  # share of the valid area that is inked


@dataclass(frozen=True)
class SpinFit:
    spin_rpm: np.ndarray  # room frame, right-hand rule
    score: float  # share of ink that lands on ink at this spin: 1 is perfect
    runner_up: float  # the best score of a clearly different spin
    chance: float  # the score a wrong spin gets on average
    views: int
    span_s: float  # time from the first view used to the last
    reliable: bool
    cameras: int = 1  # how many cameras' clear answers went into it


def rotations(rotvecs: np.ndarray) -> np.ndarray:
    """Rotation matrices (M, 3, 3) for rotation vectors (M, 3): axis times angle in radians."""
    rotvecs = np.asarray(rotvecs, dtype=float)
    angle = np.linalg.norm(rotvecs, axis=1)
    safe = np.where(angle < 1e-12, 1.0, angle)
    k = rotvecs / safe[:, None]
    cross = np.zeros((len(rotvecs), 3, 3))
    cross[:, 0, 1], cross[:, 0, 2] = -k[:, 2], k[:, 1]
    cross[:, 1, 0], cross[:, 1, 2] = k[:, 2], -k[:, 0]
    cross[:, 2, 0], cross[:, 2, 1] = -k[:, 1], k[:, 0]
    sin, cos = np.sin(angle)[:, None, None], np.cos(angle)[:, None, None]
    return np.eye(3) + sin * cross + (1.0 - cos) * (cross @ cross)


# --------------------------------------------------------------------------- views


def _jacobian(cam: Camera, position_mm: np.ndarray) -> np.ndarray:
    """Pixels moved per mm moved by a point at `position_mm`, (2, 3). Includes lens distortion."""
    step = 1.0
    offsets = np.vstack([np.eye(3) * step, -np.eye(3) * step])
    px = cam.project(position_mm + offsets)
    return ((px[:3] - px[3:]) / (2 * step)).T


def make_view(
    patch: np.ndarray,
    patch_origin: tuple[int, int],
    background: np.ndarray | None,
    flashes: int,
    cam: Camera,
    camera_index: int,
    frame_index: int,
    t_s: float,
    position_mm: np.ndarray,
    cfg: SpinConfig,
    other_px: np.ndarray | None = None,
) -> BallView | None:
    """Reduce one ball image to an ink map. None if too little of the ball is in the patch.

    `patch` is a crop of the frame with its top-left pixel at `patch_origin`;
    `background` is the same region before the shot, lit by all `flashes`.
    `other_px` (N, 2) are the centres of the frame's other images of the ball: where
    one of them overlaps this image, two exposures are mixed and nothing can be read.
    """
    centre_px = cam.project(position_mm[None])[0]
    jac = _jacobian(cam, position_mm) * BALL_RADIUS_MM
    radius = float(np.sqrt(abs(np.linalg.det(jac @ jac.T))) ** 0.5)
    half = math.ceil(radius) + 2
    x0, y0 = round(centre_px[0]) - half, round(centre_px[1]) - half
    size = 2 * half + 1

    # The window around the ball, with whatever part of it the patch covers.
    px0, py0 = patch_origin
    h, w = patch.shape
    cols = np.arange(x0, x0 + size) - px0
    rows = np.arange(y0, y0 + size) - py0
    inside = ((rows >= 0) & (rows < h))[:, None] & ((cols >= 0) & (cols < w))[None, :]
    rr, cc = np.clip(rows, 0, h - 1)[:, None], np.clip(cols, 0, w - 1)[None, :]
    value = patch[rr, cc].astype(np.float32)
    saturated = value >= cfg.saturation_dn
    if background is not None:
        # Under the ball the sensor also collected the mat as the other flashes lit it.
        value = value - background[rr, cc] * ((flashes - 1) / flashes)

    # Each pixel's direction from the ball centre: the part across the line of sight
    # from the pixel offset, the part along it from the sphere.
    axis = np.cross(jac[0], jac[1])
    axis /= np.linalg.norm(axis)
    if axis @ (cam.centre - position_mm) < 0:
        axis = -axis
    us, vs = np.meshgrid(np.arange(x0, x0 + size), np.arange(y0, y0 + size))
    offset = np.stack([us - centre_px[0], vs - centre_px[1]], axis=-1)
    across = offset @ np.linalg.pinv(jac).T  # (size, size, 3)
    rho2 = np.einsum("ijk,ijk->ij", across, across)
    on_ball = rho2 < 1.0
    along = np.sqrt(np.clip(1.0 - rho2, 0.0, None))

    usable = on_ball & inside & ~saturated & (along > cfg.limb_cos)
    disc = on_ball & (along > cfg.limb_cos)
    if other_px is not None:
        for centre in other_px:
            gap = np.hypot(us - centre[0], vs - centre[1])
            usable &= gap > radius * cfg.overlap_clearance
    if usable.sum() < cfg.min_visible_fraction * disc.sum():
        return None

    if background is None and flashes > 1:
        outside = inside & (rho2 > 1.3**2)
        if outside.any():
            value = value - float(np.median(value[outside])) * ((flashes - 1) / flashes)

    # A clean ball: bright in the middle, darker toward the edge, with a ramp across
    # it for light coming from one side. Fitted to the pixels that are neither ink
    # nor highlight, found by repeating the fit.
    where = np.flatnonzero(usable)
    depth = along.ravel()[where].astype(np.float32)
    basis = np.empty((len(where), 5), dtype=np.float32)
    basis[:, 0] = 1.0
    basis[:, 1] = depth
    basis[:, 2] = depth * depth
    basis[:, 3] = offset[..., 0].ravel()[where] / radius
    basis[:, 4] = offset[..., 1].ravel()[where] / radius
    seen = value.ravel()[where]
    plain = np.ones(len(where), dtype=np.float32)
    model = np.zeros(len(where), dtype=np.float32)
    for _ in range(cfg.shading_iterations):
        if plain.sum() < 50:
            return None
        weighted = basis * plain[:, None]
        coef = np.linalg.solve(weighted.T @ basis + 1e-6 * np.eye(5), weighted.T @ seen)
        model = basis @ coef.astype(np.float32)
        resid = np.abs(seen - model)
        sigma = 1.4826 * float(np.median(resid[plain > 0])) + 0.5
        plain = (resid < cfg.shading_outlier_sigma * sigma).astype(np.float32)
    level = np.maximum(model, 1.0)
    clear = seen < level * (1.0 + cfg.highlight_excess)
    darkness = (model - seen) / level
    amount = np.clip((darkness - cfg.ink_low) / (cfg.ink_high - cfg.ink_low), 0.0, 1.0)
    valid = np.zeros(usable.shape, dtype=bool)
    valid.ravel()[where] = clear
    ink = np.zeros(usable.shape, dtype=np.float32)
    ink.ravel()[where] = np.where(clear, amount, 0.0)

    marked = valid & (ink > 0.5) & (along > cfg.point_cos)
    directions = across[marked] + along[marked][:, None] * axis
    if len(directions) > cfg.max_points:
        keep = np.linspace(0, len(directions) - 1, cfg.max_points).round().astype(int)
        directions = directions[keep]
    blurred = cv2.GaussianBlur(ink, (0, 0), cfg.blur_px) if cfg.blur_px > 0 else ink
    return BallView(
        camera=camera_index,
        frame_index=frame_index,
        t_s=t_s,
        origin=np.array([x0, y0], dtype=float),
        centre=centre_px - np.array([x0, y0]),
        jacobian=jac,
        axis=axis,
        ink=blurred,
        valid=valid,
        points=directions,
        ink_fraction=float(ink[valid].mean()) if valid.any() else 0.0,
    )


def collect_views(
    bundle: ShotBundle,
    rig: StereoRig,
    fit: LaunchFit,
    rest_mm: np.ndarray,
    cfg: SpinConfig,
    cameras: tuple[int, ...] | None = None,
) -> list[BallView]:
    """Ink maps for a run of consecutive ball images in each camera (or in `cameras`).

    The launch fit says where the ball was at each flash, so no image needs to be
    found again, and frames the launch analysis skipped can be used.
    """
    timing = bundle.shot.timing
    flashes = len(timing.flash_offsets_us)
    views: list[BallView] = []
    for cam_index, cam in enumerate(rig.cameras):
        if cameras is not None and cam_index not in cameras:
            continue
        frames = bundle.shot.cameras[cam_index].frames
        background = None
        for frame in frames:
            for crop in frame.crops:
                if crop.kind == CROP_BACKGROUND:
                    background = (crop, bundle.patch(crop).astype(np.float32))

        # Every ball image the bundle holds a crop for, in time order.
        wanted = []
        for frame in frames:
            times = timing.flash_times_s(frame.frame_index)
            positions = [fit.position(t) for t in times]
            pixels = cam.project(np.array(positions))
            for flash, (t_s, position) in enumerate(zip(times, positions, strict=True)):
                if t_s <= fit.impact_time_s:
                    continue
                if np.linalg.norm(position - rest_mm) < cfg.min_move_mm:
                    continue  # still over the place it lay, which the background shows
                u, v = pixels[flash]
                for crop in frame.crops:
                    if crop.kind == CROP_BALL and (
                        crop.x <= u < crop.x + crop.w and crop.y <= v < crop.y + crop.h
                    ):
                        others = np.array([pixels[k] for k in range(flashes) if k != flash])
                        wanted.append((t_s, frame.frame_index, crop, position, others))
                        break
        wanted.sort(key=lambda item: item[0])
        if len(wanted) > cfg.max_views:
            # A run from the middle of the flight, where the ball is best lit and
            # whole. Consecutive, because the search starts from the shortest gaps.
            start = (len(wanted) - cfg.max_views) // 2
            wanted = wanted[start : start + cfg.max_views]

        for t_s, frame_index, crop, position, others in wanted:
            back = None
            if background is not None:
                ref, ref_pixels = background
                bx, by = crop.x - ref.x, crop.y - ref.y
                if bx >= 0 and by >= 0 and bx + crop.w <= ref.w and by + crop.h <= ref.h:
                    back = ref_pixels[by : by + crop.h, bx : bx + crop.w]
            view = make_view(
                bundle.patch(crop),
                (crop.x, crop.y),
                back,
                flashes,
                cam,
                cam_index,
                frame_index,
                t_s,
                position,
                cfg,
                others if len(others) else None,
            )
            if view is not None:
                views.append(view)
    return views


# --------------------------------------------------------------------------- score


_SEEN = 1 << 20  # far more than the ink of every point of a view added together


class ViewSet:
    """The views laid out for scoring many candidate spins quickly."""

    def __init__(self, views: list[BallView], cfg: SpinConfig) -> None:
        self.views = views
        self.cfg = cfg
        count = len(views)
        # Ink maps side by side, each with a border of "cannot see" one pixel wide, so
        # that a point which lands outside a map can be sent to the border instead of
        # being tested for.
        self.height = max(view.ink.shape[0] for view in views) + 2
        self.width = max(view.ink.shape[1] for view in views) + 2
        # Each cell holds the ink, 0 to 255, plus _SEEN if the view can see there. The
        # sum over a row of looked-up cells then carries both totals at once.
        cells = np.zeros((count, self.height, self.width), dtype=np.int64)
        for k, view in enumerate(views):
            h, w = view.ink.shape
            packed = np.rint(view.ink * 255).astype(np.int64) + _SEEN
            cells[k, 1 : h + 1, 1 : w + 1] = np.where(view.valid, packed, 0)
        self.cells = cells.reshape(count, -1)
        # Rows: pixel x, pixel y, and the cosine of the angle from the line of sight,
        # each as a function of a surface direction in the room frame.
        self.project = np.array([np.vstack([view.jacobian, view.axis]) for view in views])
        # +1 for the border, +0.5 so that cutting off the fraction rounds to nearest.
        self.offset = np.array([view.centre + 1.5 for view in views], dtype=np.float32)
        self.t_s = np.array([view.t_s for view in views])
        self.camera = np.array([view.camera for view in views])
        self._points: dict[tuple[int, int | None], np.ndarray] = {}

    def _source(self, index: int, max_points: int | None) -> np.ndarray:
        """A view's inked points as a (3, K) array, thinned to at most `max_points`."""
        key = (index, max_points)
        if key not in self._points:
            points = self.views[index].points
            if max_points is not None and len(points) > max_points:
                points = points[np.linspace(0, len(points) - 1, max_points).round().astype(int)]
            self._points[key] = np.ascontiguousarray(points.T, dtype=np.float32)
        return self._points[key]

    def score(self, pairs: np.ndarray, spins: np.ndarray, max_points: int | None = None):
        """How well each candidate spin (M, 3), in rad/s, makes the views' ink agree.

        `pairs` (P, 2) index the views: the inked points of the first are turned and
        looked up in the ink map of the second.
        """
        spins = np.asarray(spins, dtype=float)
        count = len(spins)
        most = max((self._source(int(i), max_points).shape[1] for i, _ in pairs), default=0)
        if not most:
            return np.zeros(count)
        batch = max(1, self.cfg.batch_points // most)
        if count > batch:  # bounds the memory used
            return np.concatenate(
                [
                    self.score(pairs, spins[k : k + batch], max_points)
                    for k in range(0, count, batch)
                ]
            )

        packed = np.zeros(count, dtype=np.int64)
        total = 0
        turns: dict[int, np.ndarray] = {}  # by time gap: many pairs share one
        limb = self.cfg.limb_cos
        for i, j in pairs:
            points = self._source(int(i), max_points)
            if not points.shape[1]:
                continue
            total += points.shape[1]
            gap = float(self.t_s[j] - self.t_s[i])
            key = round(abs(gap) * 1e9)
            if key not in turns:
                turns[key] = rotations(spins * abs(gap))
            turn = turns[key] if gap >= 0 else turns[key].transpose(0, 2, 1)
            # One matrix per candidate takes a surface direction in the first view
            # straight to pixel x, pixel y and facing in the second.
            through = (self.project[j] @ turn).astype(np.float32).reshape(count * 3, 3)
            landed = (through @ points).reshape(count, 3, -1)
            x = landed[:, 0, :] + self.offset[j, 0]
            y = landed[:, 1, :] + self.offset[j, 1]
            np.clip(x, 0, self.width - 1, out=x)
            np.clip(y, 0, self.height - 1, out=y)
            cell = y.astype(np.intp)
            cell *= self.width
            cell += x.astype(np.intp)
            cell *= landed[:, 2, :] > limb  # facing away: send it to the border
            packed += self.cells[j].take(cell).sum(axis=1)
        hits = (packed % _SEEN) / 255.0
        seen = packed // _SEEN
        # A candidate that leaves almost nothing in view of the other image has little
        # evidence either way; the floor keeps it from scoring well on a few points.
        return hits / (seen + self.cfg.overlap_floor * total)

    def pairs_within(self, span_s: float, limit: int) -> tuple[np.ndarray, float]:
        """Each view paired, both ways, with the same camera's view furthest from it in
        time without exceeding `span_s`. Returns the pairs (P, 2) and their longest gap."""
        pairs: list[tuple[int, int]] = []
        longest = 0.0
        for camera in np.unique(self.camera):
            own = np.flatnonzero(self.camera == camera)
            chosen = []
            for i in own:
                gap = self.t_s[own] - self.t_s[i]
                later = own[(gap > 1e-9) & (gap <= span_s * 1.001)]
                if len(later):
                    chosen.append((int(i), int(later[np.argmax(self.t_s[later])])))
            if len(chosen) > limit:
                picks = np.linspace(0, len(chosen) - 1, limit).round().astype(int)
                chosen = [chosen[k] for k in picks]
            for i, j in chosen:
                pairs += [(i, j), (j, i)]
                longest = max(longest, float(self.t_s[j] - self.t_s[i]))
        return np.array(pairs, dtype=np.intp).reshape(-1, 2), longest


# --------------------------------------------------------------------------- search


def _grid(velocity: np.ndarray, step: float, cfg: SpinConfig) -> np.ndarray:
    """Candidate spin vectors (rad/s, room frame) covering the configured limits."""
    heading = np.array([velocity[0], velocity[1], 0.0])
    heading /= np.linalg.norm(heading)
    up = np.array([0.0, 0.0, 1.0])
    back_axis = -np.cross(up, heading)  # backspin turns about the axis to the right

    def axis_values(low_rpm: float, high_rpm: float) -> np.ndarray:
        low, high = low_rpm / RPM_PER_RAD_S, high_rpm / RPM_PER_RAD_S
        count = max(1, math.ceil((high - low) / step))
        return low + (np.arange(count) + 0.5) * (high - low) / count

    back = axis_values(*cfg.backspin_rpm)
    side = axis_values(*cfg.sidespin_rpm)
    rifle = axis_values(*cfg.riflespin_rpm)
    b, s, r = np.meshgrid(back, side, rifle, indexing="ij")
    return b.reshape(-1, 1) * back_axis + s.reshape(-1, 1) * up + r.reshape(-1, 1) * heading


# Moves tried from a candidate: one step either way along each axis.
_MOVES = np.vstack([np.eye(3), -np.eye(3)])


def _climb(
    views: ViewSet, pairs: np.ndarray, starts: np.ndarray, step: float, max_points: int | None
) -> tuple[np.ndarray, np.ndarray]:
    """From each start (C, 3), keep moving to the best neighbouring spin until none is better."""
    best = starts.copy()
    best_score = views.score(pairs, best, max_points)
    moving = np.ones(len(best), dtype=bool)
    for _ in range(views.cfg.climb_steps):
        if not moving.any():
            break
        trial = best[moving, None, :] + _MOVES * step  # (C', 6, 3)
        scores = views.score(pairs, trial.reshape(-1, 3), max_points).reshape(-1, len(_MOVES))
        pick = scores.argmax(axis=1)
        top = scores[np.arange(len(pick)), pick]
        better = top > best_score[moving]
        index = np.flatnonzero(moving)
        best[index[better]] = trial[better, pick[better]]
        best_score[index[better]] = top[better]
        moving[index[~better]] = False
    return best, best_score


def find_spin(views: list[BallView], velocity_mps: np.ndarray, cfg: SpinConfig) -> SpinFit | None:
    """The spin that makes the views agree. None if there is nothing to go on."""
    marked = sum(len(view.points) for view in views)
    if len(views) < 2 or marked < cfg.min_points:
        return None
    stack = ViewSet(views, cfg)
    span = float(stack.t_s.max() - stack.t_s.min())
    gaps = [
        float(gap)
        for camera in np.unique(stack.camera)
        for gap in np.diff(np.sort(stack.t_s[stack.camera == camera]))
        if gap > 1e-9
    ]
    if not gaps:
        return None

    # Coarse: the pairs closest in time, where a step in spin turns the ball least.
    pairs, gap = stack.pairs_within(min(gaps) * 1.05, cfg.coarse_pairs)
    step_angle = math.radians(cfg.coarse_step_deg)
    step = step_angle / gap
    grid = _grid(np.asarray(velocity_mps, dtype=float), step, cfg)
    # A first pass over the whole grid on a few points finds where it is worth
    # looking; the best of those are scored again on more.
    first = stack.score(pairs[: 2 * cfg.sift_pairs], grid, cfg.sift_points)
    shortlist = grid[np.argsort(first)[::-1][: cfg.sift_keep]]
    coarse = stack.score(pairs, shortlist, cfg.coarse_points)
    picked: list[int] = []
    for k in np.argsort(coarse)[::-1]:
        if all(np.linalg.norm(shortlist[k] - shortlist[n]) > 1.5 * step for n in picked):
            picked.append(int(k))
        if len(picked) == cfg.candidates:
            break
    candidates = shortlist[picked]

    # Refine on pairs further and further apart. A longer gap tolerates less spin
    # error in proportion, and the step shrinks to match. Candidates that fall well
    # behind the best are dropped on the way.
    reach = gap
    while True:
        pairs, longest = stack.pairs_within(reach, cfg.level_pairs)
        last = reach >= span
        # The last level goes on to finer steps, on every inked point.
        fractions = cfg.final_fractions if last else cfg.level_fractions
        for fraction in fractions:
            candidates, scores = _climb(
                stack,
                pairs,
                candidates,
                fraction * step_angle / longest,
                None if last else cfg.refine_points,
            )
        order = np.argsort(scores)[::-1]
        candidates, scores = candidates[order], scores[order]
        if last:
            break
        keep = scores >= cfg.keep_fraction * scores[0]
        keep[: cfg.min_candidates] = True
        candidates = candidates[keep]
        reach = min(reach * cfg.reach_growth, span)

    best = candidates[0]
    # A last polish along each axis: the peak of a parabola through three scores.
    fine = fractions[-1] * step_angle / longest
    for axis in range(3):
        delta = np.zeros(3)
        delta[axis] = fine
        low, mid, high = stack.score(pairs, np.array([best - delta, best, best + delta]))
        curve = low - 2 * mid + high
        if curve < 0:
            best = best + delta * float(np.clip(0.5 * (low - high) / curve, -1.0, 1.0))
    best_score = float(stack.score(pairs, best[None])[0])

    # How clear is it? Compare with the best candidate that ended up somewhere else,
    # with the same axis at other rates (marks near the spin axis cannot tell those
    # apart), and with what a wrong spin scores on average.
    chance = float(np.mean([view.ink_fraction for view in views]))
    apart = math.radians(cfg.distinct_deg) / min(gaps)
    rivals = [chance]
    rivals += [
        float(value)
        for value, candidate in zip(scores[1:], candidates[1:], strict=True)
        if np.linalg.norm(candidate - best) > apart
    ]
    rate = float(np.linalg.norm(best))
    if rate > 1e-9:
        other_rates = np.array([best * (1 + k * apart / rate) for k in (-3, -2, -1, 1, 2, 3)])
        rivals += [float(value) for value in stack.score(pairs, other_rates)]
    runner_up = max(rivals)
    reliable = best_score >= cfg.min_score and best_score - runner_up >= cfg.min_margin
    return SpinFit(
        spin_rpm=best * RPM_PER_RAD_S,
        score=best_score,
        runner_up=runner_up,
        chance=chance,
        views=len(views),
        span_s=span,
        reliable=bool(reliable),
    )


def _measure_camera(job) -> SpinFit | None:
    bundle, rig, fit, rest_mm, cfg, cam_index = job
    views = collect_views(bundle, rig, fit, rest_mm, cfg, cameras=(cam_index,))
    return find_spin(views, fit.velocity_mps, cfg)


def combine(fits: list[SpinFit | None], cfg: SpinConfig) -> SpinFit | None:
    """One answer from the cameras' separate ones.

    Each camera sees nearly the same side of the ball, so two clear answers should
    agree. If they do they are averaged; if they do not, neither is trusted.
    """
    found = [fit for fit in fits if fit is not None]
    if not found:
        return None
    clear = [fit for fit in found if fit.reliable]
    if not clear:
        return max(found, key=lambda fit: fit.score)
    spin = np.mean([fit.spin_rpm for fit in clear], axis=0)
    spread = max(float(np.linalg.norm(fit.spin_rpm - spin)) for fit in clear)
    agree = spread <= max(cfg.agree_rpm, cfg.agree_fraction * float(np.linalg.norm(spin)))
    return SpinFit(
        spin_rpm=spin,
        score=float(np.mean([fit.score for fit in clear])),
        runner_up=max(fit.runner_up for fit in clear),
        chance=float(np.mean([fit.chance for fit in clear])),
        views=sum(fit.views for fit in found),
        span_s=max(fit.span_s for fit in clear),
        reliable=agree,
        cameras=len(clear),
    )


def measure_spin(
    bundle: ShotBundle,
    rig: StereoRig,
    fit: LaunchFit,
    rest_mm: np.ndarray,
    cfg: SpinConfig,
    executor: Executor | None = None,
) -> SpinFit | None:
    """The ball's spin, or None if it shows no marks to measure it by.

    Each camera's images are searched on their own, side by side if an `executor` is
    given, and the answers are combined.
    """
    jobs = [(bundle, rig, fit, rest_mm, cfg, index) for index in range(len(rig.cameras))]
    fits = list(executor.map(_measure_camera, jobs) if executor else map(_measure_camera, jobs))
    return combine(fits, cfg)
