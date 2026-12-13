"""A club head for the simulator: something that arrives behind the ball and follows it.

Deliberately crude. Nobody knows yet what a club looks like under the 850 nm strobe,
so this is a flat plate (the head seen from above), a strip for the shaft and dot
stickers along the top line. It is there so that the capture daemon and the analysis
meet a second moving object in simulated shots, as they will in every real one, and
so that club measurements have something with a known answer to be tested on.

The head moves in a straight line at a steady speed up to impact and at a fraction
of that speed afterwards. Angles follow kestrel.protocol.result: path and face are
positive to the left, attack is positive when the head is moving up.
"""

import math
from dataclasses import dataclass

import numpy as np

from .config import ClubConfig
from .shot import BALL_RADIUS_MM

UP = np.array([0.0, 0.0, 1.0])
_SHAFT_LENGTH_MM = 700.0
_DOT_SIDES = 16


@dataclass(frozen=True)
class ClubTruth:
    shape: ClubConfig
    speed_mps: float  # head speed just before impact
    impact_time_s: float = 0.0
    rest_mm: tuple[float, float, float] = (0.0, 0.0, BALL_RADIUS_MM)  # the ball it strikes
    path_deg: float = 0.0
    attack_deg: float = 0.0
    face_deg: float = 0.0
    follow_fraction: float = 0.7  # speed after impact, as a fraction of the speed before
    follow_mm: float | None = None  # the head stops this far past impact; None: it carries on
    offset_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)  # moved off the ball: a practice swing

    @property
    def velocity_mm(self) -> np.ndarray:
        """Head velocity before impact, mm/s."""
        path, attack = math.radians(self.path_deg), math.radians(self.attack_deg)
        direction = np.array(
            [
                math.cos(attack) * math.cos(path),
                math.cos(attack) * math.sin(path),
                math.sin(attack),
            ]
        )
        return self.speed_mps * 1000.0 * direction

    @property
    def face_normal(self) -> np.ndarray:
        """Where the face points, in plan."""
        face = math.radians(self.face_deg)
        return np.array([math.cos(face), math.sin(face), 0.0])

    @property
    def toe_to_heel(self) -> np.ndarray:
        """Along the top line, toward the golfer."""
        side = np.cross(UP, self.face_normal)  # to the left of where the face points
        return side if self.shape.handed == "right" else -side

    def stopped(self, t: float) -> bool:
        if self.follow_mm is None:
            return False
        after = self.speed_mps * 1000.0 * self.follow_fraction
        return after <= 0 or t - self.impact_time_s >= self.follow_mm / after

    def top_line(self, t: float) -> np.ndarray:
        """The middle of the top edge of the face at time `t`."""
        heading = self.velocity_mm[:2] / np.linalg.norm(self.velocity_mm[:2])
        at_impact = np.array(
            [
                self.rest_mm[0] - BALL_RADIUS_MM * heading[0],
                self.rest_mm[1] - BALL_RADIUS_MM * heading[1],
                self.shape.top_mm,
            ]
        ) + np.array(self.offset_mm)
        dt = t - self.impact_time_s
        if dt <= 0:
            return at_impact + self.velocity_mm * dt
        after = self.velocity_mm * self.follow_fraction
        if self.follow_mm is not None:
            dt = min(dt, self.follow_mm / max(float(np.linalg.norm(after)), 1e-9))
        return at_impact + after * dt

    def dots(self, t: float) -> np.ndarray:
        """Centres of the dot stickers, (N, 3), from the toe end to the heel end."""
        shape = self.shape
        if shape.dots < 1:
            return np.zeros((0, 3))
        along = (np.arange(shape.dots) - (shape.dots - 1) / 2) * shape.dot_spacing_mm
        origin = self.top_line(t) - self.face_normal * shape.dot_setback_mm
        return origin + along[:, None] * self.toe_to_heel

    def polygons(self, t: float) -> list[tuple[np.ndarray, float]]:
        """What to draw, back to front: (corners (N, 3) of a flat convex patch, albedo)."""
        shape = self.shape
        origin = self.top_line(t)
        back = -self.face_normal
        side = self.toe_to_heel
        half = shape.length_mm / 2
        out = []
        if shape.shaft_mm > 0:
            lie = math.radians(shape.lie_deg)
            along = side * math.cos(lie) + UP * math.sin(lie)
            foot = origin + side * (half - shape.shaft_mm) + back * (shape.depth_mm / 3)
            across = back * shape.shaft_mm
            out.append(
                (
                    np.array(
                        [
                            foot,
                            foot + across,
                            foot + across + along * _SHAFT_LENGTH_MM,
                            foot + along * _SHAFT_LENGTH_MM,
                        ]
                    ),
                    shape.shaft_albedo,
                )
            )
        out.append(
            (
                np.array(
                    [
                        origin - side * half,
                        origin + side * half,
                        origin + side * half + back * shape.depth_mm,
                        origin - side * half + back * shape.depth_mm,
                    ]
                ),
                shape.albedo,
            )
        )
        angles = np.linspace(0.0, 2 * math.pi, _DOT_SIDES, endpoint=False)
        ring = np.outer(np.cos(angles), side) + np.outer(np.sin(angles), back)
        for centre in self.dots(t):
            # A hair above the plate, so the order they are drawn in is the order seen.
            out.append((centre + 0.2 * UP + ring * (shape.dot_mm / 2), shape.dot_albedo))
        return out

    def to_meta(self) -> dict:
        return {
            "speed_mps": self.speed_mps,
            "path_deg": self.path_deg,
            "attack_deg": self.attack_deg,
            "face_deg": self.face_deg,
            "follow_fraction": self.follow_fraction,
            "follow_mm": self.follow_mm,
            "dot_spacing_mm": self.shape.dot_spacing_mm,
            "dots": self.shape.dots,
        }


def club_for(
    shape: ClubConfig,
    ball_speed_mps: float,
    *,
    putt: bool = False,
    impact_time_s: float = 0.0,
    rest_mm: tuple[float, float, float] = (0.0, 0.0, BALL_RADIUS_MM),
    path_deg: float = 0.0,
    attack_deg: float = 0.0,
    face_deg: float = 0.0,
) -> ClubTruth:
    """A club that would send the ball off at `ball_speed_mps`, by the config's smash factors."""
    return ClubTruth(
        shape=shape,
        speed_mps=ball_speed_mps / (shape.putt_smash if putt else shape.smash),
        impact_time_s=impact_time_s,
        rest_mm=rest_mm,
        path_deg=path_deg,
        attack_deg=attack_deg,
        face_deg=face_deg,
        follow_fraction=shape.putt_follow_fraction if putt else shape.follow_fraction,
        follow_mm=shape.putt_follow_mm if putt else None,
    )
