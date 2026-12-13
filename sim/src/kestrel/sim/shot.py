"""Ground-truth shot model: where the ball is and how it is turned at any instant.

Before impact the ball sits at rest. From impact it flies on a ballistic path with a
constant spin vector. Over the few milliseconds the ball is in view the path is
close to a straight line; gravity and (optionally) drag are included so the analysis
is tested against the real shape.

A putt (`roll_decel_mps2` set) instead rolls along the mat in a straight line without
slipping, slowing at a steady rate until it stops. A real putt skids before it
rolls; that is not modelled.

Time zero is the trigger edge of frame 0. Lengths are mm in the room frame.
"""

import math
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from kestrel.protocol.result import BallLaunch

BALL_DIAMETER_MM = 42.67
BALL_RADIUS_MM = BALL_DIAMETER_MM / 2
BALL_MASS_KG = 0.04593
AIR_DENSITY = 1.2  # kg/m^3
GRAVITY_MM = np.array([0.0, 0.0, -9810.0])


def rodrigues(rotvec: np.ndarray) -> np.ndarray:
    """Rotation matrix for a rotation vector (axis * angle in radians)."""
    angle = float(np.linalg.norm(rotvec))
    if angle < 1e-12:
        return np.eye(3)
    k = np.asarray(rotvec, dtype=float) / angle
    kx = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(angle) * kx + (1 - math.cos(angle)) * (kx @ kx)


def random_orientation(rng: np.random.Generator) -> np.ndarray:
    """A uniformly random rotation matrix."""
    q = rng.normal(size=4)
    w, x, y, z = q / np.linalg.norm(q)
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    )


@dataclass(frozen=True)
class ShotTruth:
    launch: BallLaunch
    impact_time_s: float = 0.0
    rest_mm: tuple[float, float, float] = (0.0, 0.0, BALL_RADIUS_MM)
    orientation: np.ndarray = field(default_factory=lambda: np.eye(3))  # body -> room at rest
    drag_cd: float = 0.0  # 0 turns drag off; about 0.25 is typical for a golf ball
    # A putt: the ball rolls on the mat, slowing at this rate until it stops. None: it flies.
    roll_decel_mps2: float | None = None
    club: Any = None  # a kestrel.sim.club.ClubTruth, drawn with the ball
    missed: bool = False  # a practice swing: the club passes and the ball stays where it is

    def with_club(self, club: Any) -> "ShotTruth":
        """This shot struck by `club`, which is put at this shot's ball and impact time."""
        if club is not None:
            club = replace(club, impact_time_s=self.impact_time_s, rest_mm=self.rest_mm)
        return replace(self, club=club)

    @property
    def _heading(self) -> np.ndarray:
        """Unit vector along a putt's path."""
        vx, vy, _ = self.launch.velocity_mps
        return np.array([vx, vy, 0.0]) / math.hypot(vx, vy)

    def _rolled_mm(self, dt: float) -> float:
        """How far a putt has rolled `dt` seconds after it was struck."""
        speed = math.hypot(*self.launch.velocity_mps[:2])
        decel = self.roll_decel_mps2
        if decel > 0:
            dt = min(dt, speed / decel)  # it has stopped by then
        return (speed * dt - 0.5 * decel * dt * dt) * 1000.0

    def stopped(self, t: float) -> bool:
        """True once a putt has rolled to a stop. A ball in flight never has."""
        if self.missed:
            return True
        decel = self.roll_decel_mps2
        if not decel:
            return False
        return t - self.impact_time_s >= math.hypot(*self.launch.velocity_mps[:2]) / decel

    @property
    def _velocity_mm(self) -> np.ndarray:
        return np.array(self.launch.velocity_mps) * 1000.0

    @property
    def _accel_mm(self) -> np.ndarray:
        accel = GRAVITY_MM.copy()
        if self.drag_cd:
            area = math.pi * (BALL_RADIUS_MM / 1000) ** 2
            k = 0.5 * AIR_DENSITY * self.drag_cd * area / BALL_MASS_KG  # 1/m
            v = np.array(self.launch.velocity_mps)
            # Speed changes by a fraction of a percent while the ball is in view, so
            # the drag deceleration is taken as constant.
            accel = accel - k * np.linalg.norm(v) * v * 1000.0
        return accel

    def position(self, t: float) -> np.ndarray:
        """Ball centre at time t."""
        dt = t - self.impact_time_s
        rest = np.array(self.rest_mm)
        if dt <= 0 or self.missed:
            return rest
        if self.roll_decel_mps2 is not None:
            return rest + self._heading * self._rolled_mm(dt)
        return rest + self._velocity_mm * dt + 0.5 * self._accel_mm * dt * dt

    def rotation(self, t: float) -> np.ndarray:
        """Body -> room rotation at time t."""
        dt = t - self.impact_time_s
        if self.missed:
            return self.orientation
        if dt > 0 and self.roll_decel_mps2 is not None:
            # Rolling without slipping: the ball turns by distance / radius about the
            # horizontal axis square to its path (topspin).
            axis = np.cross([0.0, 0.0, 1.0], self._heading)
            return rodrigues(axis * self._rolled_mm(dt) / BALL_RADIUS_MM) @ self.orientation
        if dt <= 0 or self.launch.spin_rpm is None:
            return self.orientation
        omega = np.array(self.launch.spin_rpm) * (2 * math.pi / 60)  # rad/s
        return rodrigues(omega * dt) @ self.orientation

    def to_meta(self) -> dict[str, Any]:
        ball = self.launch
        return {
            "velocity_mps": list(ball.velocity_mps),
            "spin_rpm": None if ball.spin_rpm is None else list(ball.spin_rpm),
            "speed_mps": ball.speed_mps,
            "vla_deg": ball.vla_deg,
            "hla_deg": ball.hla_deg,
            "total_spin_rpm": ball.total_spin_rpm,
            "spin_axis_deg": ball.spin_axis_deg,
            "impact_time_s": self.impact_time_s,
            "rest_mm": list(self.rest_mm),
            "drag_cd": self.drag_cd,
            "roll_decel_mps2": self.roll_decel_mps2,
            "club": None if self.club is None else self.club.to_meta(),
        }
