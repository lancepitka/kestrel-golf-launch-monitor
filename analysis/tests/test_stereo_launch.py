"""Stereo matching and the launch fit on made-up geometry. No simulator needed."""

import math

import numpy as np
import pytest

from kestrel.analysis.ball import BallImage
from kestrel.analysis.config import LaunchConfig, StereoConfig
from kestrel.analysis.launch import GRAVITY_MM, LaunchError, fit_launch
from kestrel.analysis.stereo import match
from kestrel.calibration.model import Camera, StereoRig

LOOK_DOWN = np.array([[1.0, 0, 0], [0, -1, 0], [0, 0, -1]])  # image x downrange, lens down


def camera(y_mm: float) -> Camera:
    centre = np.array([450.0, y_mm, 2700.0])
    return Camera(
        serial=f"TEST{y_mm:+.0f}",
        K=np.array([[4637.7, 0, 719.5], [0, 4637.7, 539.5], [0, 0, 1.0]]),
        dist=np.zeros(5),
        R=LOOK_DOWN,
        t=-LOOK_DOWN @ centre,
        image_size=(1440, 1080),
        strip_offset_y=0,
        strip_height=1080,
    )


RIG = StereoRig(cameras=[camera(150.0), camera(-150.0)], calibration_id="test")


def image_of(cam: Camera, point, shift=(0.0, 0.0)) -> BallImage:
    u, v = cam.project(np.array([point], dtype=float))[0]
    return BallImage(u + shift[0], v + shift[1], 37.0, 0.1, 0.6, clipped=False, merged=False)


# ---------------------------------------------------------------- stereo


def test_match_pairs_each_image_with_its_partner():
    points = [(180.0, 12.0, 60.0), (260.0, 20.0, 85.0)]  # two flash images, 80 mm apart
    images0 = [image_of(RIG.cameras[0], p) for p in points]
    images1 = [image_of(RIG.cameras[1], p) for p in reversed(points)]  # any order
    found = match(RIG, images0, images1, StereoConfig())
    assert len(found) == 2
    for stereo_point, truth in zip(found, points, strict=True):  # sorted downrange
        assert stereo_point.position_mm == pytest.approx(truth, abs=1e-6)
        assert stereo_point.gap_mm < 1e-6


def test_match_leaves_out_an_image_with_no_partner():
    a, b = (180.0, 12.0, 60.0), (260.0, 20.0, 85.0)
    images0 = [image_of(RIG.cameras[0], a), image_of(RIG.cameras[0], b)]
    images1 = [image_of(RIG.cameras[1], b)]  # camera 1 missed the first image
    (found,) = match(RIG, images0, images1, StereoConfig())
    assert found.position_mm == pytest.approx(b, abs=1e-6)
    assert match(RIG, images0, [], StereoConfig()) == []


def test_match_drops_rays_that_do_not_meet():
    point = (180.0, 12.0, 60.0)
    images0 = [image_of(RIG.cameras[0], point)]
    # Along the flight line the two cameras must agree; 10 px is about 6 mm at the mat.
    images1 = [image_of(RIG.cameras[1], point, shift=(10.0, 0.0))]
    assert match(RIG, images0, images1, StereoConfig(max_ray_gap_mm=3.0)) == []
    assert len(match(RIG, images0, images1, StereoConfig(max_ray_gap_mm=10.0))) == 1


def test_depth_comes_from_the_shift_across_the_flight_line():
    """One pixel of disparity is about 5 mm of height with this baseline (notes section 4)."""
    point = (180.0, 12.0, 60.0)
    images0 = [image_of(RIG.cameras[0], point)]
    images1 = [image_of(RIG.cameras[1], point, shift=(0.0, 1.0))]
    (found,) = match(RIG, images0, images1, StereoConfig())
    assert abs(found.position_mm[2] - 60.0) == pytest.approx(5.2, abs=0.3)


# ---------------------------------------------------------------- launch fit

REST = np.array([0.0, 0.0, 21.335])


def flight(speed_mps=70.0, vla_deg=12.0, hla_deg=2.0, impact_s=0.0007, n=7):
    """Positions under gravity alone, at double-flash times after `impact_s`."""
    vla, hla = math.radians(vla_deg), math.radians(hla_deg)
    velocity = (
        1000
        * speed_mps
        * np.array([math.cos(vla) * math.cos(hla), math.cos(vla) * math.sin(hla), math.sin(vla)])
    )
    times = np.array([0.00205 * (1 + i // 2) + (0.00003, 0.00123)[i % 2] for i in range(n)])
    dt = (times - impact_s)[:, None]
    return times, REST + velocity * dt + 0.5 * GRAVITY_MM * dt**2, velocity / 1000


def test_fit_recovers_the_launch_velocity_and_impact_time():
    times, points, velocity = flight()
    fit = fit_launch(times, points, REST, LaunchConfig(drag_cd=0.0))
    assert fit.velocity_mps == pytest.approx(velocity, abs=1e-6)
    assert fit.impact_time_s == pytest.approx(0.0007, abs=1e-9)
    assert fit.rms_mm < 1e-6 and fit.used.all()


def test_fit_averages_down_measurement_noise():
    times, points, velocity = flight(n=8)
    noisy = points + np.random.default_rng(1).normal(0, [0.1, 0.1, 0.5], points.shape)
    fit = fit_launch(times, noisy, REST, LaunchConfig(drag_cd=0.0))
    assert np.linalg.norm(fit.velocity_mps - velocity) < 0.15  # m/s


@pytest.mark.parametrize("bad", [0, 3, 6])
def test_fit_drops_a_point_that_is_off_the_path(bad):
    times, points, velocity = flight()
    points[bad] += [0.0, 0.0, 6.0]  # a bad fit in one camera shows up as height
    fit = fit_launch(times, points, REST, LaunchConfig(drag_cd=0.0))
    assert not fit.used[bad] and fit.used.sum() == len(times) - 1
    assert fit.velocity_mps == pytest.approx(velocity, abs=1e-6)


def test_assumed_drag_puts_back_the_speed_lost_before_the_ball_is_seen():
    times, points, velocity = flight()
    no_drag = fit_launch(times, points, REST, LaunchConfig(drag_cd=0.0))
    with_drag = fit_launch(times, points, REST, LaunchConfig(drag_cd=0.25))
    gain = np.linalg.norm(with_drag.velocity_mps) - np.linalg.norm(no_drag.velocity_mps)
    assert 0.0 < gain < 0.2  # m/s: small, but not nothing at 70 m/s


def test_too_few_points_is_an_error():
    times, points, _ = flight(n=2)
    with pytest.raises(LaunchError):
        fit_launch(times, points, REST, LaunchConfig())
