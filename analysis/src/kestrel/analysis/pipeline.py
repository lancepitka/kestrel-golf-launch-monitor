"""Shot bundle -> shot result (project notes 10.9).

Steps: find the ball in every crop of both cameras, pair the images between cameras
and triangulate them, work out which flash made each image, then fit the launch.
Then the spin from the marks on the ball and, beside it, the club from the frames
before impact.
"""

import logging
import math
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np

from kestrel.calibration.model import StereoRig
from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL, CROP_CLUB, MODE_PUTT, Crop
from kestrel.protocol.result import BallLaunch, ClubDelivery, ShotQuality, ShotResult

from .ball import BallImage, detect_balls
from .club import ClubFit, estimate_face, measure_club
from .config import AnalysisConfig
from .launch import LaunchError, LaunchFit, fit_launch, fit_putt
from .spin import SpinFit, measure_spin
from .stereo import match

log = logging.getLogger(__name__)

BALL_RADIUS_MM = 21.335


class ShotRejected(ValueError):
    """The bundle does not hold a measurable shot."""


@dataclass
class Observation:
    """One ball image seen by both cameras."""

    frame_index: int
    position_mm: np.ndarray
    gap_mm: float  # how nearly the two cameras' rays met
    images: tuple[BallImage, BallImage]
    flash: int | None = None
    t_s: float | None = None
    used: bool = False  # went into the launch fit


@dataclass
class Analysis:
    result: ShotResult
    observations: list[Observation]
    # Where the ball lay, or None if it was not seen at rest. From the quick edge fit:
    # good to about 1 mm along and across the mat, but only about 5 mm in height (the
    # resting ball is overexposed under two flashes, and height is the weak direction).
    rest_mm: np.ndarray | None
    fit: LaunchFit
    spin: SpinFit | None = None  # None: not looked for, or the ball has no usable marks
    club: ClubFit | None = None  # None: no club pictures, or the club could not be made out
    # (camera, frame_index) -> circles (u, v, radius) for the viewer
    overlays: dict[tuple[int, int], list[tuple[float, float, float]]] = field(default_factory=dict)


def _has_club(bundle: ShotBundle) -> bool:
    return any(
        crop.kind == CROP_CLUB
        for camera in bundle.shot.cameras
        for frame in camera.frames
        for crop in frame.crops
    )


def _under(crop: Crop, background: tuple[Crop, np.ndarray] | None) -> np.ndarray | None:
    """The part of the camera's background crop that lies under `crop`, if it covers it."""
    if background is None:
        return None
    ref, pixels = background
    x, y = crop.x - ref.x, crop.y - ref.y
    if x < 0 or y < 0 or x + crop.w > ref.w or y + crop.h > ref.h:
        return None
    return pixels[y : y + crop.h, x : x + crop.w]


def _touches(crop: Crop, circle: tuple[float, float, float], margin: float) -> bool:
    u, v, radius = circle
    reach = radius + margin
    return (
        crop.x - reach < u < crop.x + crop.w + reach
        and crop.y - reach < v < crop.y + crop.h + reach
    )


@dataclass
class _CameraPlan:
    """What to look for in one camera's crops, worked out before the fitting starts."""

    expected_radius: float
    rest: tuple[float, float, float] | None  # resting ball image: u, v, radius
    jobs: list[tuple[int, Crop, np.ndarray | None]]  # frame_index, crop, background under it


def _plan_camera(
    bundle: ShotBundle, cam_index: int, rig: StereoRig, cfg: AnalysisConfig
) -> _CameraPlan:
    cam = rig.cameras[cam_index]
    rest_room = np.array([[0.0, 0.0, BALL_RADIUS_MM]])
    expected_radius = cam.K[0, 0] * BALL_RADIUS_MM / float(cam.to_camera(rest_room)[0, 2])
    frames = bundle.shot.cameras[cam_index].frames

    background = None
    for frame in frames:
        for crop in frame.crops:
            if crop.kind == CROP_BACKGROUND:
                background = (crop, bundle.patch(crop).astype(np.float32))

    # The resting ball. The background shows it; without a background, use the
    # earliest ball crop, which was taken before impact. The quick edge fit is enough:
    # the rest position only sets where flight starts and what to keep out of the fits.
    rest = None
    ball_crops = [(f.frame_index, c) for f in frames for c in f.crops if c.kind == CROP_BALL]
    if background is not None:
        ref, pixels = background
        candidates = detect_balls(pixels, (ref.x, ref.y), expected_radius, cfg.ball, refine=False)
    elif ball_crops:
        _, first = min(ball_crops, key=lambda item: item[0])
        candidates = detect_balls(
            bundle.patch(first), (first.x, first.y), expected_radius, cfg.ball, refine=False
        )
    else:
        candidates = []
    candidates = [b for b in candidates if b.ok]
    if candidates:
        predicted = cam.project(rest_room)[0]
        nearest = min(candidates, key=lambda b: math.hypot(b.u - predicted[0], b.v - predicted[1]))
        rest = (nearest.u, nearest.v, nearest.radius_px)

    jobs = [(index, crop, _under(crop, background)) for index, crop in ball_crops]
    return _CameraPlan(expected_radius, rest, jobs)


def _thin_flight_frames(plans: list[_CameraPlan], max_frames: int) -> None:
    """Keep at most `max_frames` evenly spaced frames of the ball in flight.

    A crop that still covers the resting ball's position is not counted or dropped:
    it is before or at impact, and costs almost nothing to look at.
    """

    def in_flight(plan: _CameraPlan, job) -> bool:
        _, crop, _ = job
        if plan.rest is None:
            return True
        u, v, _ = plan.rest
        return not (crop.x <= u < crop.x + crop.w and crop.y <= v < crop.y + crop.h)

    flight = [{job[0] for job in plan.jobs if in_flight(plan, job)} for plan in plans]
    both = sorted(set.intersection(*flight))
    if len(both) <= max_frames:
        return
    picks = np.linspace(0, len(both) - 1, max_frames).round().astype(int)
    keep = {both[i] for i in picks}
    for plan in plans:
        plan.jobs = [job for job in plan.jobs if job[0] in keep or not in_flight(plan, job)]


def _job_args(bundle: ShotBundle, plan: _CameraPlan, job, cfg: AnalysisConfig):
    """Arguments for detect_balls on one crop. Plain data, so it can go to another process."""
    _, crop, back = job
    exclude = None
    if back is not None and plan.rest is not None:
        # The background has the resting ball in it; keep that area out of the fit.
        reach = plan.rest[2] * 1.15
        if _touches(crop, plan.rest, reach):
            exclude = (plan.rest[0], plan.rest[1], reach)
    return bundle.patch(crop), (crop.x, crop.y), plan.expected_radius, cfg.ball, back, exclude


def _detect_crop(args) -> list[BallImage]:
    patch, origin, expected_radius, ball_cfg, back, exclude = args
    found = detect_balls(patch, origin, expected_radius, ball_cfg, background=back, exclude=exclude)
    return [b for b in found if b.ok]


def _detect(
    bundle: ShotBundle,
    rig: StereoRig,
    cfg: AnalysisConfig,
    executor: Executor | None,
    max_frames: int,
):
    """Ball images in both cameras: ([camera] -> {frame_index: images}, [camera] -> rest)."""
    plans = [_plan_camera(bundle, cam_index, rig, cfg) for cam_index in (0, 1)]
    _thin_flight_frames(plans, max_frames)
    work = [(cam_index, job) for cam_index, plan in enumerate(plans) for job in plan.jobs]
    args = [_job_args(bundle, plans[cam_index], job, cfg) for cam_index, job in work]
    results = list(executor.map(_detect_crop, args) if executor else map(_detect_crop, args))
    flight: list[dict[int, list[BallImage]]] = [{}, {}]
    for (cam_index, job), images in zip(work, results, strict=True):
        if images:
            flight[cam_index].setdefault(job[0], []).extend(images)
    return flight, [plan.rest for plan in plans]


def _assign_flashes(observations: list[Observation], flash_times, flashes: int) -> None:
    """Set each observation's flash index and time.

    With two flashes per frame the ball appears twice, the earlier flash further
    uprange. A frame that shows only one image (the other is out of view or was
    rejected) is settled afterwards from the ball's speed.
    """
    by_frame: dict[int, list[Observation]] = {}
    for obs in observations:
        by_frame.setdefault(obs.frame_index, []).append(obs)
    unsettled: list[Observation] = []
    for frame_index, group in by_frame.items():
        times = flash_times(frame_index)
        if len(group) == flashes:
            for flash, obs in enumerate(sorted(group, key=lambda o: o.position_mm[0])):
                obs.flash, obs.t_s = flash, times[flash]
        elif len(group) < flashes:
            unsettled += group
        # More images than flashes means something else was detected; leave them out.

    settled = [o for o in observations if o.t_s is not None]
    if unsettled and len(settled) >= 2:
        t = np.array([o.t_s for o in settled])
        x = np.array([o.position_mm[0] for o in settled])
        speed, x0 = np.polyfit(t, x, 1)
        for obs in unsettled:
            times = flash_times(obs.frame_index)
            predicted = [x0 + speed * tk for tk in times]
            flash = int(np.argmin([abs(obs.position_mm[0] - p) for p in predicted]))
            obs.flash, obs.t_s = flash, times[flash]
    elif unsettled:
        _assign_by_search(unsettled, flash_times, flashes)


def _assign_by_search(observations: list[Observation], flash_times, flashes: int) -> None:
    """No frame showed every flash: try each combination and keep the straightest path."""
    if len(observations) < 3 or len(observations) > 10:
        return
    x = np.array([o.position_mm[0] for o in observations])
    best, best_cost = None, math.inf
    for code in range(flashes ** len(observations)):
        choice = [(code // flashes**i) % flashes for i in range(len(observations))]
        t = np.array(
            [flash_times(o.frame_index)[c] for o, c in zip(observations, choice, strict=True)]
        )
        if len(set(t)) < len(t):
            continue
        coeffs = np.polyfit(t, x, 1)
        cost = float(np.sum((np.polyval(coeffs, t) - x) ** 2))
        if coeffs[0] > 0 and cost < best_cost:
            best, best_cost = choice, cost
    if best is not None:
        for obs, flash in zip(observations, best, strict=True):
            obs.flash, obs.t_s = flash, flash_times(obs.frame_index)[flash]


def _club_delivery(
    fit: ClubFit | None, ball: BallLaunch, cfg: AnalysisConfig, flags: list, metrics: dict
) -> ClubDelivery | None:
    """What is reported of the club, or None with a flag saying why not."""
    if fit is None:
        flags.append("club_not_measured")
        return None
    club = cfg.club
    smash = ball.speed_mps / max(fit.speed_mps, 1e-9)
    metrics["club_steps"] = float(len(fit.steps))
    metrics["club_score"] = fit.score
    metrics["club_spread"] = fit.spread
    metrics["club_height_mm"] = fit.height_mm
    metrics["smash"] = smash
    believed = (
        fit.velocity_mps[0] > 0
        and club.min_speed_mps <= fit.speed_mps <= club.max_speed_mps
        and club.min_smash <= smash <= club.max_smash
        and fit.spread <= club.max_spread
    )
    if not believed:
        flags.append("club_unclear")
        return None
    return ClubDelivery(
        speed_mps=fit.speed_mps,
        path_deg=fit.path_deg,
        attack_deg=fit.attack_deg if len(fit.steps) >= club.attack_min_steps else None,
        face_deg=estimate_face(fit.path_deg, ball.hla_deg, club.face_share),
        face_estimated=True,
    )


def analyse(
    bundle: ShotBundle, rig: StereoRig, cfg: AnalysisConfig, executor: Executor | None = None
) -> Analysis:
    """Measure the shot in `bundle`. Raises ShotRejected if it cannot be measured.

    `executor`, if given, runs the ball fitting for the crops side by side, and then
    the spin search for the two cameras (the service passes a process pool). Without
    one they run here, one after another.
    """
    shot = bundle.shot
    if len(shot.cameras) != 2:
        raise ShotRejected(f"expected 2 cameras in the bundle, found {len(shot.cameras)}")
    flags: list[str] = []
    if shot.calibration_id and rig.calibration_id and shot.calibration_id != rig.calibration_id:
        flags.append("calibration_mismatch")
        log.warning(
            "shot %s was captured with calibration '%s' but '%s' is loaded",
            shot.shot_id, shot.calibration_id, rig.calibration_id,
        )  # fmt: skip

    # A putt rolls along the mat: other limits, another path, and no spin to find.
    putt = shot.mode == MODE_PUTT
    track = cfg.putt if putt else cfg.launch

    (flight0, flight1), (rest0, rest1) = _detect(bundle, rig, cfg, executor, track.max_frames)

    rest_mm = None
    if rest0 is not None and rest1 is not None:
        point, gap = rig.triangulate(np.array([rest0[:2]]), np.array([rest1[:2]]))
        if gap[0] <= cfg.stereo.max_ray_gap_mm:
            rest_mm = point[0]
    if rest_mm is None:
        flags.append("rest_position_assumed")
    rest_for_fit = rest_mm if rest_mm is not None else np.array([0.0, 0.0, BALL_RADIUS_MM])

    observations: list[Observation] = []
    overlays: dict[tuple[int, int], list[tuple[float, float, float]]] = {}
    for frame_index in sorted(set(flight0) & set(flight1)):
        for point in match(rig, flight0[frame_index], flight1[frame_index], cfg.stereo):
            if np.linalg.norm(point.position_mm - rest_for_fit) < track.min_move_mm:
                continue  # still on (or barely off) its rest position
            observations.append(
                Observation(frame_index, point.position_mm, point.gap_mm, point.images)
            )
            for cam_index, image in enumerate(point.images):
                overlays.setdefault((cam_index, frame_index), []).append(
                    (image.u, image.v, image.radius_px)
                )

    _assign_flashes(observations, shot.timing.flash_times_s, len(shot.timing.flash_offsets_us))
    timed = [o for o in observations if o.t_s is not None]
    if len(timed) < track.min_points:
        reason = f"only {len(timed)} usable ball positions in flight (need {track.min_points})"
        seen = [sum(len(images) for images in flight.values()) for flight in (flight0, flight1)]
        if not observations and min(seen) >= track.min_points:
            # Both cameras saw the ball, but no pair of images lines up in 3D.
            reason += (
                f"; the cameras found {seen[0]} and {seen[1]} ball images but their rays do "
                "not meet, which points to the calibration"
            )
            if "calibration_mismatch" in flags:
                reason += f" (captured with '{shot.calibration_id}', loaded '{rig.calibration_id}')"
        raise ShotRejected(reason)
    timed.sort(key=lambda o: o.t_s)
    try:
        fit = (fit_putt if putt else fit_launch)(
            np.array([o.t_s for o in timed]),
            np.array([o.position_mm for o in timed]),
            rest_for_fit,
            track,
        )
    except LaunchError as exc:
        raise ShotRejected(str(exc)) from exc
    for obs, used in zip(timed, fit.used, strict=True):
        obs.used = bool(used)

    if fit.rms_mm > track.max_rms_mm:
        flags.append("poor_fit")
    if fit.velocity_mps[0] <= 0:
        flags.append("moving_uprange")
    metrics = {
        "positions_used": float(fit.used.sum()),
        "positions_found": float(len(observations)),
        "fit_rms_mm": fit.rms_mm,
        "max_ray_gap_mm": max(o.gap_mm for o in timed),
        "impact_time_s": fit.impact_time_s,
    }
    if putt:
        metrics["roll_decel_mps2"] = fit.decel_mps2
        # Against the height of a ball lying on the mat: the measured rest height is rough.
        lift = max(o.position_mm[2] for o in timed if o.used) - BALL_RADIUS_MM
        metrics["lift_mm"] = float(lift)
        if lift > cfg.putt.max_lift_mm:
            flags.append("putt_left_the_mat")

    # The club, if the bundle has pictures of it coming in. It needs nothing from the
    # spin, so it is measured on a thread of its own while the spin is searched for.
    club_pool = club_job = None
    if cfg.club.enabled and not putt and _has_club(bundle):
        club_pool = ThreadPoolExecutor(max_workers=1)
        club_job = club_pool.submit(measure_club, bundle, rig, cfg.club, rest_for_fit)

    # Spin is reported only when the markings give a clear answer. Without it the
    # simulator output falls back to a typical spin, which is better than a wrong one.
    spin = None
    spin_rpm = None
    try:
        if cfg.spin.enabled and fit.velocity_mps[0] > 0 and not putt:
            spin = measure_spin(bundle, rig, fit, rest_for_fit, cfg.spin, executor)
        club_fit = club_job.result() if club_job is not None else None
    finally:
        if club_pool is not None:
            club_pool.shutdown(wait=True)
    if cfg.spin.enabled and fit.velocity_mps[0] > 0 and not putt:
        if spin is None:
            flags.append("spin_not_measured")
        else:
            metrics["spin_score"] = spin.score
            metrics["spin_runner_up"] = spin.runner_up
            metrics["spin_views"] = float(spin.views)
            metrics["spin_cameras"] = float(spin.cameras)
            if spin.reliable:
                spin_rpm = tuple(float(c) for c in spin.spin_rpm)
            else:
                flags.append("spin_unclear")
    ball = BallLaunch(velocity_mps=tuple(float(c) for c in fit.velocity_mps), spin_rpm=spin_rpm)
    club = None
    if club_job is not None:
        club = _club_delivery(club_fit, ball, cfg, flags, metrics)
    quality = ShotQuality(
        ok=not ({"poor_fit", "moving_uprange"} & set(flags)), flags=flags, metrics=metrics
    )
    result = ShotResult(shot_id=shot.shot_id, ball=ball, mode=shot.mode, club=club, quality=quality)
    return Analysis(
        result=result,
        observations=observations,
        rest_mm=rest_mm,
        fit=fit,
        spin=spin,
        club=club_fit,
        overlays=overlays,
    )
