"""Simulated shot -> spin, compared with the simulator's ground truth.

The target is the initial one in project notes 10.12: spin rate within 5 %.
"""

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig, OpenGolfSimConfig
from kestrel.analysis.pipeline import analyse
from kestrel.analysis.sinks.opengolfsim import shot_message
from kestrel.protocol.result import BallLaunch
from kestrel.sim.bundles import SimRig, make_bundle
from kestrel.sim.config import SimConfig
from kestrel.sim.shot import ShotTruth, random_orientation

CFG = AnalysisConfig()


def assert_spin_on_target(result, launch: BallLaunch, axis_deg: float = 2.0) -> None:
    ball = result.ball
    assert ball.spin_rpm is not None, result.quality.flags
    assert ball.total_spin_rpm == pytest.approx(launch.total_spin_rpm, rel=0.05)
    assert ball.spin_axis_deg == pytest.approx(launch.spin_axis_deg, abs=axis_deg)
    assert ball.backspin_rpm > 0
    assert "spin_unclear" not in result.quality.flags


def test_driver_spin_two_flashes(sim, driver):
    bundle, launch = driver  # 2800 rpm, axis tilted 5 degrees (curving left)
    analysis = analyse(bundle, sim.truth, CFG)
    assert_spin_on_target(analysis.result, launch)
    fit = analysis.spin
    assert fit.reliable and fit.score > 0.4 and fit.score - fit.runner_up > 0.2
    assert fit.views >= 8 and 0.004 < fit.span_s < 0.012
    assert analysis.result.quality.metrics["spin_score"] == pytest.approx(fit.score)
    # The whole vector, which includes spin about the direction of travel.
    assert np.linalg.norm(np.array(analysis.result.ball.spin_rpm) - launch.spin_rpm) < 150

    # It reaches the simulator with OpenGolfSim's signs: axis positive = curving right.
    sent = shot_message(analysis.result, OpenGolfSimConfig())["shot"]
    assert sent["spinSpeed"] == pytest.approx(2800, rel=0.05)
    assert sent["spinAxis"] == pytest.approx(-5.0, abs=2.0)


def shot(sim, *, speed, vla, spin, axis, mode, seed, hla=0.0):
    rng = np.random.default_rng(seed)
    launch = BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=hla, total_spin_rpm=spin, spin_axis_deg=axis
    )
    truth = ShotTruth(
        launch=launch,
        impact_time_s=float(rng.uniform(0, 0.002)),
        orientation=random_orientation(rng),
        drag_cd=0.25,
    )
    return make_bundle(sim, truth, mode=mode, seed=seed, shot_id=f"spin-{seed}"), launch


def test_wedge_spin_one_flash(sim):
    bundle, launch = shot(
        sim, speed=28.0, vla=30.0, spin=8500.0, axis=-12.0, mode="single", seed=21
    )
    analysis = analyse(bundle, sim.truth, CFG)
    assert_spin_on_target(analysis.result, launch)
    assert analysis.result.ball.sidespin_rpm < 0  # curving right


def test_spin_where_the_two_flash_images_overlap(sim):
    # 40 m/s rising steeply: the frame's two images of the ball overlap. Only the
    # part of each that is clear of the other can be read.
    bundle, launch = shot(
        sim, speed=40.0, vla=28.0, spin=9500.0, axis=-20.0, mode="double", seed=22
    )
    analysis = analyse(bundle, sim.truth, CFG)
    assert_spin_on_target(analysis.result, launch)


def test_spin_can_be_turned_off(sim, driver):
    bundle, launch = driver
    cfg = AnalysisConfig()
    cfg.spin.enabled = False
    analysis = analyse(bundle, sim.truth, cfg)
    assert analysis.spin is None and analysis.result.ball.spin_rpm is None
    assert analysis.result.quality.flags == []


@pytest.fixture(scope="module")
def unmarked_sim() -> SimRig:
    cfg = SimConfig()
    cfg.pattern = "blank"
    return SimRig.build(cfg)


def test_an_unmarked_ball_is_measured_without_spin(unmarked_sim):
    bundle, launch = shot(
        unmarked_sim, speed=65.0, vla=13.0, spin=3000.0, axis=0.0, mode="double", seed=23
    )
    analysis = analyse(bundle, unmarked_sim.truth, CFG)
    result = analysis.result
    assert result.quality.ok and result.ball.spin_rpm is None
    assert "spin_not_measured" in result.quality.flags
    assert result.ball.speed_mps == pytest.approx(launch.speed_mps, rel=0.005)
    # The simulator is sent a typical spin instead.
    sent = shot_message(result, OpenGolfSimConfig())["shot"]
    assert sent["spinSpeed"] == OpenGolfSimConfig().fallback_spin_rpm and sent["spinAxis"] == 0.0


@pytest.mark.parametrize("pattern", ["dots12", "dots40"])
def test_other_markings_work_without_being_told_what_they_are(pattern):
    cfg = SimConfig()
    cfg.pattern = pattern
    marked = SimRig.build(cfg)
    bundle, launch = shot(
        marked, speed=62.0, vla=15.0, spin=4200.0, axis=8.0, mode="double", seed=24
    )
    analysis = analyse(bundle, marked.truth, CFG)
    assert_spin_on_target(analysis.result, launch, axis_deg=3.0)
