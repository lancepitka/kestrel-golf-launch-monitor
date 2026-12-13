"""Club data end to end: simulated swings, measured from the shot bundle, against the truth.

The simulated head is a plain slab with a shaft. What a real club looks like under
the strobe is not known yet, so these numbers say the method works, not how well it
will do on a real club.
"""

import numpy as np
import pytest

from kestrel.analysis.club import estimate_face, measure_club
from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.pipeline import analyse
from kestrel.capture.config import ClubCropConfig
from kestrel.protocol.messages import CROP_CLUB, CROP_CLUB_BACKGROUND
from kestrel.protocol.result import BallLaunch
from kestrel.sim.bundles import SimRig, make_bundle
from kestrel.sim.club import club_for
from kestrel.sim.config import SimConfig
from kestrel.sim.shot import ShotTruth

REST = np.array([0.0, 0.0, 21.335])
PERIOD_S = 2050e-6

SWINGS = {
    # ball m/s, launch angle, club path, attack, face; part of a frame at which impact falls
    "driver": (70.0, 11.0, 4.0, 3.0, 2.0, 0.33),
    "iron": (45.0, 24.0, 3.0, -5.0, 2.0, 0.33),
    "chip": (20.0, 35.0, 5.0, -3.0, 3.0, 0.0),
}


def swing(sim: SimRig, name: str, seed: int = 5, **options):
    speed, vla, path, attack, face, phase = SWINGS[name]
    launch = BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=0.8 * face + 0.2 * path, total_spin_rpm=3000.0
    )
    at = 0.05 + phase * PERIOD_S
    club = club_for(
        sim.cfg.club, speed, impact_time_s=at, path_deg=path, attack_deg=attack, face_deg=face
    )
    shot = ShotTruth(launch=launch, impact_time_s=at).with_club(club)
    return make_bundle(sim, shot, seed=seed, **options), club, launch


@pytest.fixture(scope="module")
def bare() -> SimRig:
    """The rig with a club that has no stickers on it."""
    cfg = SimConfig()
    cfg.club.dots = 0
    return SimRig.build(cfg)


@pytest.fixture(scope="module")
def bare_swings(bare):
    return {name: swing(bare, name) for name in SWINGS}


def kinds(bundle) -> list[str]:
    return [c.kind for cam in bundle.shot.cameras for f in cam.frames for c in f.crops]


@pytest.mark.parametrize("name", list(SWINGS))
def test_a_bare_head_gives_speed_and_path(bare, bare_swings, name):
    bundle, club, _ = bare_swings[name]
    assert kinds(bundle).count(CROP_CLUB_BACKGROUND) == 2
    fit = measure_club(bundle, bare.truth, AnalysisConfig().club, REST)
    assert fit is not None
    assert fit.speed_mps == pytest.approx(club.speed_mps, rel=0.015)
    assert fit.path_deg == pytest.approx(club.path_deg, abs=0.8)
    # The head is found where it is: its top is some tens of mm above the mat.
    assert 20.0 < fit.height_mm < 70.0
    assert fit.score > 0.9
    if len(fit.steps) >= 2:
        assert fit.attack_deg == pytest.approx(club.attack_deg, abs=2.5)
        assert fit.spread < 0.05


@pytest.mark.parametrize("name", list(SWINGS))
def test_dots_on_the_head_make_it_closer(sim, name):
    bundle, club, _ = swing(sim, name)
    assert sim.cfg.club.dots == 2
    fit = measure_club(bundle, sim.truth, AnalysisConfig().club, REST)
    assert fit is not None
    assert fit.speed_mps == pytest.approx(club.speed_mps, rel=0.008)
    assert fit.path_deg == pytest.approx(club.path_deg, abs=0.25)
    assert fit.attack_deg == pytest.approx(club.attack_deg, abs=1.5)


def test_the_result_carries_the_club_and_says_the_face_is_estimated(bare, bare_swings):
    cfg = AnalysisConfig()
    bundle, club, launch = bare_swings["iron"]
    result = analyse(bundle, bare.truth, cfg).result
    assert result.quality.ok and not {"club_not_measured", "club_unclear"} & set(
        result.quality.flags
    )
    found = result.club
    assert found.speed_mps == pytest.approx(club.speed_mps, rel=0.015)
    assert found.path_deg == pytest.approx(club.path_deg, abs=0.8)
    assert found.attack_deg == pytest.approx(club.attack_deg, abs=2.5)
    # The face is not seen. It is worked out from the path and the ball's start, and
    # in the simulator the ball does start 80 % of the way from the path to the face.
    assert found.face_estimated
    assert found.face_deg == pytest.approx(
        estimate_face(found.path_deg, result.ball.hla_deg, cfg.club.face_share)
    )
    assert found.face_deg == pytest.approx(club.face_deg, abs=0.5)
    metrics = result.quality.metrics
    assert metrics["smash"] == pytest.approx(bare.cfg.club.smash, rel=0.02)
    assert metrics["club_steps"] >= 2
    # The ball is measured as well as it is without a club.
    assert abs(result.ball.speed_mph - launch.speed_mph) < 0.5
    assert abs(result.ball.vla_deg - launch.vla_deg) < 0.5


def test_a_fast_swing_seen_in_two_frames_gets_no_attack_angle(bare, bare_swings):
    cfg = AnalysisConfig()
    bundle, club, _ = bare_swings["driver"]
    assert kinds(bundle).count(CROP_CLUB) == 4  # two frames, two cameras
    result = analyse(bundle, bare.truth, cfg).result
    assert result.quality.metrics["club_steps"] == 1
    assert result.club.speed_mps == pytest.approx(club.speed_mps, rel=0.015)
    assert result.club.attack_deg is None
    # Asked for all the same, it is given.
    cfg.club.attack_min_steps = 1
    assert analyse(bundle, bare.truth, cfg).result.club.attack_deg is not None


def test_no_club_in_the_bundle_no_club_in_the_result(bare, driver, sim):
    # A shot rendered without a club: nothing is said of one.
    bundle, _ = driver
    result = analyse(bundle, sim.truth, AnalysisConfig()).result
    assert CROP_CLUB not in kinds(bundle)
    assert result.club is None and "club_not_measured" not in result.quality.flags
    # A club, but the capture side was told not to send it.
    bundle, _, _ = swing(bare, "iron", club_crops=ClubCropConfig(enabled=False))
    assert CROP_CLUB not in kinds(bundle) and CROP_CLUB_BACKGROUND not in kinds(bundle)
    assert analyse(bundle, bare.truth, AnalysisConfig()).result.club is None


def test_what_cannot_be_believed_is_left_out_with_a_flag(bare, bare_swings):
    bundle, _, launch = bare_swings["iron"]
    # Nothing in the pictures passes for a head.
    cfg = AnalysisConfig()
    cfg.club.min_area_px = 10**6
    result = analyse(bundle, bare.truth, cfg).result
    assert result.club is None and "club_not_measured" in result.quality.flags
    # A measured speed that does not go with the ball's.
    cfg = AnalysisConfig()
    cfg.club.max_smash = 1.1
    result = analyse(bundle, bare.truth, cfg).result
    assert result.club is None and "club_unclear" in result.quality.flags
    # Either way the ball is reported as usual.
    assert result.quality.ok and abs(result.ball.speed_mph - launch.speed_mph) < 0.5
    # Switched off: not looked at, nothing flagged.
    cfg = AnalysisConfig()
    cfg.club.enabled = False
    result = analyse(bundle, bare.truth, cfg).result
    assert result.club is None and not [f for f in result.quality.flags if f.startswith("club")]
