"""Ball marker patterns.

A pattern says how much ink covers each point of the ball's surface, given as unit
vectors in the ball's own frame. The spin solver does not need to know the pattern,
so new candidates can be added here and compared in simulation before any ball is
marked (the choice is an open item in the project notes).
"""

from dataclasses import dataclass
from typing import Protocol

import numpy as np

from .shot import BALL_RADIUS_MM

# Ink edges are softened over this many mm so the renderer's supersampling has less to do.
_EDGE_MM = 0.15


class Pattern(Protocol):
    name: str

    def ink(self, directions: np.ndarray) -> np.ndarray:
        """Ink coverage, 0 (bare ball) to 1, for unit vectors (N, 3) in the ball's frame."""
        ...


def _soft_step(distance_mm: np.ndarray) -> np.ndarray:
    """1 inside a shape, 0 outside, with a short ramp. `distance_mm` is negative inside."""
    return np.clip(0.5 - distance_mm / (2 * _EDGE_MM), 0.0, 1.0)


@dataclass(frozen=True)
class Blank:
    name: str = "blank"

    def ink(self, directions: np.ndarray) -> np.ndarray:
        return np.zeros(len(directions))


@dataclass(frozen=True)
class Dots:
    """Round dots, as made with a marker pen."""

    name: str
    centres: np.ndarray  # (M, 3) unit vectors
    diameter_mm: float

    def ink(self, directions: np.ndarray) -> np.ndarray:
        cos_nearest = np.max(directions @ self.centres.T, axis=1)
        arc_mm = np.arccos(np.clip(cos_nearest, -1.0, 1.0)) * BALL_RADIUS_MM
        return _soft_step(arc_mm - self.diameter_mm / 2)


@dataclass(frozen=True)
class GreatCircles:
    """Lines drawn right round the ball, like alignment lines."""

    name: str
    normals: np.ndarray  # (K, 3) unit vectors, one per line
    width_mm: float

    def ink(self, directions: np.ndarray) -> np.ndarray:
        off_plane = np.min(np.abs(directions @ self.normals.T), axis=1)
        arc_mm = np.arcsin(np.clip(off_plane, 0.0, 1.0)) * BALL_RADIUS_MM
        return _soft_step(arc_mm - self.width_mm / 2)


def scattered_dots(count: int, diameter_mm: float, *, seed: int = 1, name: str = "") -> Dots:
    """Dots spread evenly over the ball, then nudged at random so no two views look alike."""
    rng = np.random.default_rng(seed)
    i = np.arange(count) + 0.5
    polar = np.arccos(1 - 2 * i / count)
    azimuth = np.pi * (1 + 5**0.5) * i  # golden-angle spiral
    centres = np.column_stack(
        [np.sin(polar) * np.cos(azimuth), np.sin(polar) * np.sin(azimuth), np.cos(polar)]
    )
    spacing = np.sqrt(4 * np.pi / count)  # typical angle between neighbours
    centres += rng.normal(0, 0.2 * spacing, centres.shape)
    centres /= np.linalg.norm(centres, axis=1, keepdims=True)
    return Dots(name=name or f"dots{count}", centres=centres, diameter_mm=diameter_mm)


def _lines3() -> GreatCircles:
    # Three lines, deliberately not at right angles, so the pattern has no symmetry
    # that would let two different rotations look the same.
    normals = np.array([[1.0, 0.0, 0.0], [0.3, 1.0, 0.0], [0.2, 0.5, 1.0]])
    normals /= np.linalg.norm(normals, axis=1, keepdims=True)
    return GreatCircles(name="lines3", normals=normals, width_mm=2.5)


PATTERNS = {
    "blank": Blank,
    "dots12": lambda: scattered_dots(12, 5.0),
    "dots24": lambda: scattered_dots(24, 4.0),
    "dots40": lambda: scattered_dots(40, 3.0),
    "lines3": _lines3,
}


def make_pattern(name: str) -> Pattern:
    try:
        return PATTERNS[name]()
    except KeyError:
        raise ValueError(f"unknown pattern {name!r}; choose from {sorted(PATTERNS)}") from None
