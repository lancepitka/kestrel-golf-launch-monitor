"""Ball launch from timed 3D positions (project notes 10.9, step 5).

Over the half metre the ball is in view its path is nearly straight. The fit is a
straight line per axis after taking out the known curvature: gravity, and drag at an
assumed drag coefficient (drag changes the speed by about 0.1 % over the view, too
little to measure from these points but worth removing). The launch velocity is the
fitted velocity taken back to the moment the ball left its rest position.

A putt rolls along the mat instead: a straight line in plan, slowing at a steady
rate. The rate is measured when there are enough positions and assumed otherwise.
"""

import math
from dataclasses import dataclass, replace

import numpy as np

from .config import LaunchConfig, PuttConfig

GRAVITY_MM = np.array([0.0, 0.0, -9810.0])
_BALL_RADIUS_M = 0.021335
_BALL_MASS_KG = 0.04593
_AIR_DENSITY = 1.2


class LaunchError(ValueError):
    """Not enough good points to measure a launch."""


@dataclass(frozen=True)
class LaunchFit:
    velocity_mps: np.ndarray  # at impact, room frame
    impact_time_s: float
    rms_mm: float  # scatter of the used points about the fitted path
    used: np.ndarray  # bool mask over the input points
    # The fitted path itself: position and velocity at `t_ref_s`, and the acceleration.
    t_ref_s: float
    p_ref_mm: np.ndarray
    v_ref_mm_s: np.ndarray
    accel_mm_s2: np.ndarray
    decel_mps2: float | None = None  # a putt: how fast the roll slowed it

    def position(self, t_s: float) -> np.ndarray:
        """Where the fitted path puts the ball's centre at `t_s`, while it is in flight."""
        dt = t_s - self.t_ref_s
        return self.p_ref_mm + self.v_ref_mm_s * dt + 0.5 * self.accel_mm_s2 * dt * dt


def _acceleration(velocity_mm: np.ndarray, drag_cd: float) -> np.ndarray:
    if not drag_cd:
        return GRAVITY_MM
    k = 0.5 * _AIR_DENSITY * drag_cd * math.pi * _BALL_RADIUS_M**2 / _BALL_MASS_KG  # 1/m
    v = velocity_mm / 1000.0
    return GRAVITY_MM - k * np.linalg.norm(v) * v * 1000.0


def _fit_line(t: np.ndarray, points: np.ndarray, accel: np.ndarray):
    """Least-squares p(t) = p0 + v*t + accel*t^2/2 for p0 and v. `t` is centred."""
    straight = points - 0.5 * accel * (t**2)[:, None]
    design = np.column_stack([np.ones_like(t), t])
    (p0, v), *_ = np.linalg.lstsq(design, straight, rcond=None)
    resid = straight - design @ np.stack([p0, v])
    return p0, v, resid


def _fit_path(times_s: np.ndarray, points_mm: np.ndarray, drag_cd: float):
    """Fit the path to these points. Returns (t_ref, p0, v, accel, miss) with miss in mm."""
    t_ref = times_s.mean()
    t = times_s - t_ref
    accel = GRAVITY_MM
    for _ in range(2):  # second pass uses the fitted speed for the drag term
        p0, v, resid = _fit_line(t, points_mm, accel)
        accel = _acceleration(v, drag_cd)
    return t_ref, p0, v, accel, np.linalg.norm(resid, axis=1)


def _fit_rolling(times_s: np.ndarray, points_mm: np.ndarray, cfg: PuttConfig):
    """Fit a ball rolling in a straight line and slowing steadily. Returns as _fit_path."""
    t_ref = times_s.mean()
    t = times_s - t_ref
    p0, v, _ = _fit_line(t, points_mm, np.zeros(3))
    heading = np.array([v[0], v[1], 0.0])
    speed = float(np.linalg.norm(heading))
    if speed < 1e-6:
        raise LaunchError("the ball is not moving")
    heading /= speed
    decel = cfg.decel_mps2
    if len(t) >= cfg.decel_min_points:
        along = (points_mm - p0) @ heading
        measured = -2.0 * float(np.polyfit(t, along, 2)[0]) / 1000.0
        if 0.0 <= measured <= cfg.max_decel_mps2:
            decel = measured
    accel = -decel * 1000.0 * heading
    p0, v, resid = _fit_line(t, points_mm, accel)
    return t_ref, p0, v, accel, np.linalg.norm(resid, axis=1)


def fit_launch(
    times_s: np.ndarray, points_mm: np.ndarray, rest_mm: np.ndarray, cfg: LaunchConfig
) -> LaunchFit:
    """A ball in flight."""

    def path(times, points):
        return _fit_path(times, points, cfg.drag_cd)

    return _fit(times_s, points_mm, rest_mm, path, cfg.min_points, cfg.outlier_mm)


def fit_putt(
    times_s: np.ndarray, points_mm: np.ndarray, rest_mm: np.ndarray, cfg: PuttConfig
) -> LaunchFit:
    """A ball rolling on the mat. The launch velocity is horizontal."""

    def path(times, points):
        return _fit_rolling(times, points, cfg)

    fit = _fit(times_s, points_mm, rest_mm, path, cfg.min_points, cfg.outlier_mm)
    velocity = fit.velocity_mps.copy()
    velocity[2] = 0.0
    decel = float(np.linalg.norm(fit.accel_mm_s2[:2])) / 1000.0
    return replace(fit, velocity_mps=velocity, decel_mps2=decel)


def _fit(times_s, points_mm, rest_mm, path, min_points: int, outlier_mm: float) -> LaunchFit:
    """Fit `path` to the points, dropping outliers, and take it back to the rest position."""
    times_s = np.asarray(times_s, dtype=float)
    points_mm = np.asarray(points_mm, dtype=float)
    used = np.ones(len(times_s), dtype=bool)
    if used.sum() < min_points:
        raise LaunchError(f"only {used.sum()} ball positions; need {min_points}")

    while True:
        t_ref, p0, v, accel, miss = path(times_s[used], points_mm[used])
        if miss.max() <= outlier_mm or used.sum() <= min_points:
            break
        # One point is off the path. It is not always the one that misses by most,
        # because a bad point drags the fit toward itself; so drop the point whose
        # removal leaves the rest lying closest to a path.
        candidates = np.flatnonzero(used)
        scatter = []
        for index in candidates:
            trial = used.copy()
            trial[index] = False
            trial_miss = path(times_s[trial], points_mm[trial])[4]
            scatter.append(float(np.sum(trial_miss**2)))
        used[candidates[int(np.argmin(scatter))]] = False

    # When did the ball leave its rest position? Measure along the horizontal direction
    # of travel, then walk the velocity back to that moment.
    heading = np.array([v[0], v[1], 0.0])
    speed_along = float(np.linalg.norm(heading))
    if speed_along < 1e-6:
        raise LaunchError("the ball is not moving horizontally")
    heading /= speed_along
    travelled = float((p0 - rest_mm) @ heading)
    dt = -travelled / speed_along
    for _ in range(3):  # Newton steps on the curved path
        position = travelled + speed_along * dt + 0.5 * float(accel @ heading) * dt * dt
        dt -= position / (speed_along + float(accel @ heading) * dt)
    launch_velocity = v + accel * dt

    return LaunchFit(
        velocity_mps=launch_velocity / 1000.0,
        impact_time_s=float(t_ref + dt),
        rms_mm=float(np.sqrt(np.mean(miss**2))),
        used=used,
        t_ref_s=float(t_ref),
        p_ref_mm=p0,
        v_ref_mm_s=v,
        accel_mm_s2=accel,
    )
