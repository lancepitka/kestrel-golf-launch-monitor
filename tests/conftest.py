"""Shared fixtures for the end-to-end tests: one simulated rig, rendered shots."""

import functools

import numpy as np
import pytest

from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.result import BallLaunch
from kestrel.sim.bundles import SimRig, make_bundle
from kestrel.sim.config import SimConfig
from kestrel.sim.shot import ShotTruth, random_orientation


@pytest.fixture(scope="session")
def sim() -> SimRig:
    return SimRig.build(SimConfig())


def _render(
    sim: SimRig, *, speed=70.0, vla=12.0, hla=2.0, mode="double", seed=1
) -> tuple[ShotBundle, BallLaunch]:
    rng = np.random.default_rng(seed)
    launch = BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=hla, total_spin_rpm=2800.0, spin_axis_deg=5.0
    )
    shot = ShotTruth(
        launch=launch,
        impact_time_s=float(rng.uniform(0, sim.cfg.timing.period_us * 1e-6)),
        orientation=random_orientation(rng),
        drag_cd=0.25,
    )
    return make_bundle(sim, shot, mode=mode, seed=seed, shot_id=f"test-{seed}"), launch


@pytest.fixture(scope="session")
def render_shot(sim):
    """render_shot(speed=, vla=, hla=, mode=, seed=) -> (shot bundle, the launch it shows)."""
    return functools.partial(_render, sim)


@pytest.fixture(scope="session")
def driver(render_shot) -> tuple[ShotBundle, BallLaunch]:
    """One full-speed shot, rendered once and shared (rendering takes a few seconds)."""
    return render_shot(speed=70.0, vla=12.0, hla=2.0, seed=1)
