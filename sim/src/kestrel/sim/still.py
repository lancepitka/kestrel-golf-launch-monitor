"""Balls lying still on the mat, as each camera's capture strip shows them.

For the static check of a calibration (project notes section 9, step 5): a ball's
centre should read one ball radius above the mat, and two balls a measured distance
apart should read that distance.
"""

import math

import numpy as np

from kestrel.protocol.result import BallLaunch

from .bundles import SimRig
from .shot import BALL_RADIUS_MM, ShotTruth, random_orientation

_NO_LAUNCH = BallLaunch(velocity_mps=(0.0, 0.0, 0.0))


def render_still(
    sim: SimRig,
    balls_mm: list[tuple[float, float]],
    *,
    seed: int = 0,
    lift_mm: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Each camera's capture strip, Mono8, with a ball at every (x, y) in `balls_mm`.

    One flash per frame. `lift_mm` raises the balls off the mat, as a tee would.
    """
    rng = np.random.default_rng(seed)
    timing = sim.cfg.timing.timing("single")
    orientations = [random_orientation(rng) for _ in balls_mm]
    # Sensor noise differs from one image to the next, also for the same seed.
    rng = np.random.default_rng((seed, len(balls_mm)))
    strips = []
    for camera in (0, 1):
        empty, _ = sim.renderer.expose(camera, None, 0, timing)
        image = empty.copy()
        for (x, y), orientation in zip(balls_mm, orientations, strict=True):
            ball = ShotTruth(
                launch=_NO_LAUNCH,
                impact_time_s=math.inf,
                rest_mm=(x, y, BALL_RADIUS_MM + lift_mm),
                orientation=orientation,
            )
            with_ball, _ = sim.renderer.expose(camera, ball, 0, timing)
            image += with_ball - empty
        strips.append(sim.renderer.digitise(image, rng))
    return strips[0], strips[1]
