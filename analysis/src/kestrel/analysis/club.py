"""Club head speed and path from the frames just before impact (project notes 10.9, step 7).

No stickers are needed. For each camera the capture unit sends the ground the club
head comes through, in the last few frames before impact, with a picture of the same
ground before the swing. Taking that picture away leaves the club alone: once per
flash, so twice in a double-flash frame.

What is measured is how far the picture of the head moves from one frame to the
next, by sliding one frame's over the next's until they agree best:

1. In each frame the club is whatever differs from the pre-swing picture. Only the
   head is kept: what is as thin as a shaft is dropped, because the shaft is higher
   up, so it crosses the picture faster than the head does (and on a real club it
   also turns about the hands). The head's leading edge gives a first, rough step
   from one frame to another. That settles which flash image is which: in a
   double-flash frame the pattern also matches itself one flash out of step, and the
   rough step is what keeps the fine match away from that.
2. Around the rough step, the best match, to a fraction of a pixel. Every earlier
   frame is matched to the last one before impact: the longer the step, the less a
   fraction of a pixel matters.
3. The same match from one camera to the other, in that last frame, gives the head's
   height, and with it how many millimetres a pixel is at the head. The last frame,
   because there the whole head is in both cameras' view; earlier it may be half
   outside one of them, and half a plain shape cannot be placed.
4. The two cameras' steps together give the head's movement in the room over the
   time between the frames: its velocity, and from that speed, path and angle of
   attack. With several steps the velocity is the one that fits them all best.

The head's height changes little from frame to frame and the cameras look straight
down, so the angle of attack is the weakest of the three.

One thing has to be put right first. Where the club covered the mat during a
flash, the mat's own grain is missing from the frame, so taking the pre-swing
picture away puts that grain into the club's picture, upside down. It does not
move with the club, and between the cameras it lines up at the height of the mat,
not of the head, which pulls the head's measured height down and its speed up. So
inside the club's outline the mat's grain is added back (`_club_alone`).

The face angle is not seen. `estimate_face` works it out from the path and the
direction the ball started in, which lies between the two and closer to the face.

Tested only on the simulator's club, which is a flat plate. What a real club head
looks like under the strobe is not known yet.
"""

import logging
import math
from dataclasses import dataclass, field

import cv2
import numpy as np

from kestrel.calibration.model import Camera, StereoRig
from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.messages import CROP_CLUB, CROP_CLUB_BACKGROUND

from .config import ClubConfig

log = logging.getLogger(__name__)

BALL_RADIUS_MM = 21.335


@dataclass
class ClubStep:
    """The head's movement between two frames, as both cameras saw it."""

    frames: tuple[int, int]
    velocity_mps: np.ndarray
    position_mm: np.ndarray  # where the head was in the later frame
    score: float  # the worst of the matches behind it, 0..1


@dataclass
class ClubFit:
    velocity_mps: np.ndarray  # the head just before impact, room frame
    steps: list[ClubStep] = field(default_factory=list)

    @property
    def speed_mps(self) -> float:
        return float(np.linalg.norm(self.velocity_mps))

    @property
    def path_deg(self) -> float:
        """Direction of travel in plan; positive = to the left."""
        return math.degrees(math.atan2(self.velocity_mps[1], self.velocity_mps[0]))

    @property
    def attack_deg(self) -> float:
        """Positive = the head is moving up."""
        vx, vy, vz = self.velocity_mps
        return math.degrees(math.atan2(vz, math.hypot(vx, vy)))

    @property
    def score(self) -> float:
        return min(step.score for step in self.steps)

    @property
    def spread(self) -> float:
        """The largest disagreement between steps, as a fraction of the speed.

        Along and across the mat only: the cameras look down, so the upward part of a
        single step is too rough to judge the others by.
        """
        if len(self.steps) < 2:
            return 0.0
        off = [np.linalg.norm((step.velocity_mps - self.velocity_mps)[:2]) for step in self.steps]
        return float(max(off)) / max(self.speed_mps, 1e-9)

    @property
    def height_mm(self) -> float:
        """Height of what was matched, in the last frame: about the top of the head."""
        return float(self.steps[0].position_mm[2])


def estimate_face(path_deg: float, ball_hla_deg: float, face_share: float) -> float:
    """The face angle that would start the ball in direction `ball_hla_deg`.

    A ball starts between the club's path and where the face points, `face_share` of
    the way from the path to the face (about 0.85 for a driver, 0.75 for an iron).
    """
    return path_deg + (ball_hla_deg - path_deg) / face_share


@dataclass
class _View:
    """One camera's pictures of the club coming in, with the pre-swing ground taken away."""

    camera: Camera
    x: int  # the crops' top left corner on the sensor
    y: int
    scale: int  # sensor pixels per crop pixel
    forward: bool  # downrange is toward higher columns
    rows: dict[int, tuple[int, int]]  # frame -> the rows the head is looked for in
    diffs: dict[int, np.ndarray]  # frame -> difference picture, the head only
    lead: dict[int, int]  # frame -> column of the head's leading edge
    span: dict[int, tuple[int, int]]  # frame -> the columns the head covers

    def sensor(self, col: float, row: float) -> np.ndarray:
        """Full-sensor pixel coordinates of a position in the crop."""
        return np.array(
            [
                self.x + (col + 0.5) * self.scale - 0.5,
                self.y + (row + 0.5) * self.scale - 0.5,
            ]
        )

    def crop(self, pixel: np.ndarray) -> np.ndarray:
        """The other way: a full-sensor pixel as (col, row) in the crop."""
        return np.array(
            [
                (pixel[0] + 0.5 - self.x) / self.scale - 0.5,
                (pixel[1] + 0.5 - self.y) / self.scale - 0.5,
            ]
        )

    def template(self, frame: int, margin: int = 2) -> tuple[np.ndarray, tuple[int, int]]:
        """The head in `frame`: its difference picture inside the band, and its top left."""
        c0, c1 = self.span[frame]
        c0 = max(0, c0 - margin)
        c1 = min(self.diffs[frame].shape[1], c1 + margin)
        r0, r1 = self.rows[frame]
        return self.diffs[frame][r0:r1, c0:c1], (c0, r0)


def _load_view(
    bundle: ShotBundle, cam_index: int, rig: StereoRig, cfg: ClubConfig, rest_mm: np.ndarray
) -> _View | None:
    camera = rig.cameras[cam_index]
    ground = None
    crops = {}
    for frame in bundle.shot.cameras[cam_index].frames:
        for crop in frame.crops:
            if crop.kind == CROP_CLUB_BACKGROUND:
                ground = crop
            elif crop.kind == CROP_CLUB:
                crops[frame.frame_index] = crop
    if ground is None or not crops:
        return None
    place = (ground.x, ground.y, ground.w, ground.h, ground.scale)
    if any((c.x, c.y, c.w, c.h, c.scale) != place for c in crops.values()):
        log.warning("club crops of camera %d do not all cover the same area", cam_index)
        return None
    scale = ground.scale

    at_rest, ahead = camera.project(np.array([rest_mm, rest_mm + [100.0, 0.0, 0.0]]))
    along = ahead - at_rest
    if abs(along[0]) < abs(along[1]):
        log.warning("camera %d does not have the target line along its rows", cam_index)
        return None
    px_per_mm = float(np.linalg.norm(along)) / 100.0 / scale  # crop pixels per mm on the mat
    depth = float(camera.to_camera(rest_mm)[0, 2])
    ball_px = camera.K[0, 0] * BALL_RADIUS_MM / depth / scale

    view = _View(
        camera=camera,
        x=ground.x,
        y=ground.y,
        scale=scale,
        forward=bool(along[0] > 0),
        rows={},
        diffs={},
        lead={},
        span={},
    )
    ball_col, ball_row = view.crop(at_rest)
    half = cfg.band_mm * px_per_mm
    slope = math.tan(math.radians(cfg.max_path_deg))
    # Anything narrower than this is shaft, not head.
    thin = max(3, round(cfg.shaft_mm * px_per_mm)) | 1
    wide = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (thin, thin))
    room_px = np.ones((5, 5), np.uint8)

    # The ball lies still, so it is in the pre-swing picture and vanishes with it. What
    # is left there is only noise from its bright pixels; blank it.
    cols, rows = np.meshgrid(np.arange(ground.w), np.arange(ground.h))
    on_ball = np.hypot(cols - ball_col, rows - ball_row) < 1.25 * ball_px

    before = bundle.patch(ground)
    flashes = max(1, len(bundle.shot.timing.flash_offsets_us))
    # The mat's grain: what the pre-swing picture has that its own surroundings do not.
    # A median, so that the ball lying there does not spread into the mat around it.
    size = max(3, cfg.grain_px) | 1
    grain = before.astype(np.float32) - cv2.medianBlur(before, size).astype(np.float32)
    for index, crop in crops.items():
        diff = _club_alone(bundle.patch(crop), before, grain / flashes, cfg)
        diff[on_ball] = 0.0
        club = (np.abs(diff) > cfg.threshold_dn).astype(np.uint8)
        head = _head(club, wide, cfg)
        if int(head.sum()) < cfg.min_area_px:
            continue
        columns = np.flatnonzero(head.sum(axis=0) >= cfg.min_column_px)
        rows = np.flatnonzero(head.any(axis=1))
        if len(columns) == 0:
            continue
        top, bottom = int(rows.min()), int(rows.max())
        # The head comes to the ball. Further back it may be off to one side of the
        # ball's line, by as much as the steepest path allows; more than that is not it.
        lead = int(columns.max() if view.forward else columns.min())
        if abs((top + bottom) / 2 - ball_row) > half + slope * abs(lead - ball_col):
            continue
        # A little room, so that the head's own soft edges stay in.
        diff *= cv2.dilate(head, room_px)
        r0, r1 = max(0, top - 2), min(ground.h, bottom + 3)
        view.rows[index] = (r0, r1)
        view.diffs[index] = diff
        view.lead[index] = int(columns.max() if view.forward else columns.min())
        view.span[index] = (int(columns.min()), int(columns.max()) + 1)
    return view if view.diffs else None


def _head(club: np.ndarray, wide: np.ndarray, cfg: ClubConfig) -> np.ndarray:
    """The head in a mask of the club: 1 where the head is, 0 elsewhere.

    Thin things go first (a shaft is thinner than any head). Of what is left, the
    biggest piece is the head, or with two flashes well apart the two biggest, much the
    same size; anything much smaller is a bit of shaft that outlived the thinning.
    Each piece is then cut down to the rows where it is deepest along the target line,
    which takes off the stub of shaft where it joins the head. Piece by piece, so that
    two flash images side by side, a little out of line, are each kept whole.
    """
    solid = cv2.morphologyEx(club, cv2.MORPH_OPEN, wide)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(solid, connectivity=8)
    head = np.zeros_like(solid)
    if count < 2:
        return head
    areas = stats[1:, cv2.CC_STAT_AREA]
    for label in np.flatnonzero(areas >= cfg.part_fraction * areas.max()) + 1:
        x, y, w, h = stats[label, :4]
        piece = labels[y : y + h, x : x + w] == label
        depth = piece.sum(axis=1)
        deep = depth >= cfg.row_fraction * depth.max()
        top = bottom = int(np.argmax(depth))
        while top > 0 and deep[top - 1]:
            top -= 1
        while bottom < h - 1 and deep[bottom + 1]:
            bottom += 1
        head[y + top : y + bottom + 1, x : x + w] |= piece[top : bottom + 1].astype(np.uint8)
    return head


def _club_alone(
    frame: np.ndarray, before: np.ndarray, grain: np.ndarray, cfg: ClubConfig
) -> np.ndarray:
    """A frame with the pre-swing ground taken away: the club, once per flash.

    `grain` is the mat's grain as one flash shows it. Where the club is, one flash's
    worth of it is added back: the club hid it there, and the subtraction put it in.
    (Where two flash images of the club overlap, two flashes' worth is missing; only
    one is put back, since how many cover a pixel cannot be told from a real club.)
    """
    diff = frame.astype(np.float32) - before.astype(np.float32)
    if cfg.grain_px > 0:
        # The club's outline: where the frame differs, with the holes the grain
        # itself makes in that closed up.
        rough = cv2.GaussianBlur(diff, (0, 0), max(cfg.blur_px, 1.5))
        outline = (np.abs(rough) > cfg.threshold_dn).astype(np.uint8)
        outline = cv2.morphologyEx(outline, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        diff += outline * grain
    if cfg.blur_px > 0:
        diff = cv2.GaussianBlur(diff, (0, 0), cfg.blur_px)
    return diff


def _peak(scores: np.ndarray, j: int, i: int) -> tuple[float, float]:
    """Sub-pixel position of a maximum at [j, i], from a parabola through its neighbours."""

    def offset(before: float, at: float, after: float) -> float:
        curve = before - 2 * at + after
        return 0.0 if curve >= 0 else float(np.clip(0.5 * (before - after) / curve, -0.5, 0.5))

    return (
        offset(scores[j, i - 1], scores[j, i], scores[j, i + 1]),
        offset(scores[j - 1, i], scores[j, i], scores[j + 1, i]),
    )


def _match(
    template: np.ndarray,
    corner: tuple[int, int],
    image: np.ndarray,
    guess: tuple[float, float],
    reach: tuple[int, int],
) -> tuple[float, float, float] | None:
    """Where `template` fits best in `image`: (columns, rows, score), or None.

    `corner` is where the template was cut from its own picture (column, row). The
    answer is how far it has to be moved from there to fit, looked for within `reach`
    of `guess`. A best fit on the edge of that search is no answer: the real one may
    lie outside it.
    """
    th, tw = template.shape
    if th < 4 or tw < 4 or not np.any(template):
        return None
    gx, gy = round(guess[0]), round(guess[1])
    rx, ry = max(1, reach[0]), max(1, reach[1])
    x0, y0 = corner[0] + gx - rx, corner[1] + gy - ry
    x1, y1 = x0 + tw + 2 * rx, y0 + th + 2 * ry
    left, top = max(0, -x0), max(0, -y0)
    right, bottom = max(0, x1 - image.shape[1]), max(0, y1 - image.shape[0])
    if left or top or right or bottom:
        # Past the edge of the picture there is no club that could be seen: nothing.
        image = cv2.copyMakeBorder(image, top, bottom, left, right, cv2.BORDER_CONSTANT, value=0)
        x0, x1, y0, y1 = x0 + left, x1 + left, y0 + top, y1 + top
    scores = cv2.matchTemplate(
        np.ascontiguousarray(image[y0:y1, x0:x1]), template, cv2.TM_CCORR_NORMED
    )
    scores = np.nan_to_num(scores, nan=0.0, posinf=0.0, neginf=0.0)
    j, i = np.unravel_index(int(np.argmax(scores)), scores.shape)
    if i in (0, 2 * rx) or j in (0, 2 * ry):
        return None
    dx, dy = _peak(scores, j, i)
    return gx + i - rx + dx, gy + j - ry + dy, float(scores[j, i])


def _step_in_view(view: _View, first: int, second: int, cfg: ClubConfig):
    """How far the head's picture moved from frame `first` to `second` in one camera."""
    rough = view.lead[second] - view.lead[first]
    if (rough if view.forward else -rough) < 1:
        return None  # not coming toward the ball
    # Along the target line the rough step is good to a few pixels however long it
    # is, and the pattern's false match lies a fixed share of one frame's movement
    # away. Across it nothing is known yet: as far as the steepest path allows.
    per_frame = abs(rough) / (second - first)
    along = max(cfg.search_px, math.ceil(cfg.search_fraction * per_frame))
    across = max(cfg.search_px, math.ceil(math.tan(math.radians(cfg.max_path_deg)) * abs(rough)))
    template, corner = view.template(first)
    if template.shape[1] < cfg.min_span_px:
        return None  # only a sliver of the head is in view yet
    return _match(template, corner, view.diffs[second], (rough, 0.0), (along, across))


def _across(views: tuple[_View, _View], frame: int, cfg: ClubConfig):
    """Where the head of camera 0's picture of `frame` is in camera 1's.

    Returns (the head's middle in camera 0's crop, the same in camera 1's, score).
    Where to look follows from the geometry: the head's top is somewhere between the
    two heights in the config, which puts it on a short line in the other camera.
    """
    a, b = views
    template, corner = a.template(frame)
    middle = np.array([corner[0] + template.shape[1] / 2, corner[1] + template.shape[0] / 2])
    origin = a.camera.centre
    ray = a.camera.rays(a.sensor(*middle)[None])[0]
    there = []
    for height in cfg.heights_mm:
        point = origin + ray * (height - origin[2]) / ray[2]
        there.append(b.crop(b.camera.project(point[None])[0]) - middle)
    there = np.array(there)
    guess = there.mean(axis=0)
    reach = np.ceil(np.abs(there[0] - there[1]) / 2).astype(int) + cfg.stereo_slack_px
    found = _match(template, corner, b.diffs[frame], (guess[0], guess[1]), (reach[0], reach[1]))
    if found is None:
        return None
    return middle, middle + found[:2], found[2]


def measure_club(
    bundle: ShotBundle, rig: StereoRig, cfg: ClubConfig, rest_mm: np.ndarray
) -> ClubFit | None:
    """The club head's velocity just before impact, or None if it cannot be made out.

    `rest_mm` is where the ball lay. None also when the bundle has no club crops.
    """
    loaded = [_load_view(bundle, cam_index, rig, cfg, rest_mm) for cam_index in (0, 1)]
    if loaded[0] is None or loaded[1] is None:
        return None
    views = (loaded[0], loaded[1])
    period_s = bundle.shot.timing.period_us * 1e-6
    common = sorted(set(views[0].diffs) & set(views[1].diffs))

    # Every earlier frame against the last one. If nothing can be matched to the last
    # (the head is partly behind the ball there, say), the one before it is tried.
    steps: list[ClubStep] = []
    for last in reversed(common[1:]):
        steps = _steps_to(views, rig, cfg, [f for f in common if f < last], last, period_s)
        if steps:
            break
    if not steps:
        return None
    # The velocity that fits all the steps best: each says the head went
    # velocity * time, and a long step says it more exactly than a short one.
    spans = np.array([step.frames[1] - step.frames[0] for step in steps], dtype=float)
    moved = np.array([step.velocity_mps for step in steps]) * spans[:, None]
    velocity = (moved * spans[:, None]).sum(axis=0) / float((spans**2).sum())
    return ClubFit(velocity_mps=velocity, steps=steps)


def _steps_to(
    views: tuple[_View, _View],
    rig: StereoRig,
    cfg: ClubConfig,
    earlier: list[int],
    second: int,
    period_s: float,
) -> list[ClubStep]:
    """The head's steps from each of the `earlier` frames to frame `second`."""
    across = _across(views, second, cfg)
    if across is None or across[2] < cfg.min_score:
        return []
    in0, in1, across_score = across
    end, end_gap = rig.triangulate(views[0].sensor(*in0), views[1].sensor(*in1))
    if end_gap[0] > cfg.max_ray_gap_mm:
        return []  # the two cameras did not match the same thing
    steps = []
    for first in earlier:
        moved = [_step_in_view(view, first, second, cfg) for view in views]
        if moved[0] is None or moved[1] is None:
            continue
        score = min(moved[0][2], moved[1][2], across_score)
        if score < cfg.min_score:
            continue
        # Where the same part of the head was in the earlier frame, in each camera.
        start, start_gap = rig.triangulate(
            views[0].sensor(in0[0] - moved[0][0], in0[1] - moved[0][1]),
            views[1].sensor(in1[0] - moved[1][0], in1[1] - moved[1][1]),
        )
        if start_gap[0] > cfg.max_ray_gap_mm:
            continue
        velocity = (end[0] - start[0]) / ((second - first) * period_s) / 1000.0
        steps.append(
            ClubStep(frames=(first, second), velocity_mps=velocity, position_mm=end[0], score=score)
        )
    return steps
