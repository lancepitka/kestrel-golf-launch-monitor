"""Ball detection on drawn discs with a known centre. No simulator needed."""

import cv2
import numpy as np
import pytest

from kestrel.analysis.ball import detect_balls, fit_circle
from kestrel.analysis.config import BallDetectConfig

CFG = BallDetectConfig()
RADIUS = 36.5


def mat(shape, level=40.0, texture=0.0, seed=0) -> np.ndarray:
    """A mat: flat, or with smooth blotches `texture` times the level deep."""
    rng = np.random.default_rng(seed)
    blotches = cv2.GaussianBlur(rng.normal(0, 1, shape).astype(np.float32), (0, 0), 5.0)
    return level * (1.0 + texture * blotches / blotches.std())


def draw(base: np.ndarray, balls, *, flashes=1, peak=150.0, noise=1.0, seed=0) -> np.ndarray:
    """Matte balls on `base`, 4x supersampled, blurred like a lens.

    A frame is the sum of its flashes. Each flash lights the mat (a share of `base`)
    and shows the ball in one place, so with two flashes the mat still shows through
    a ball image at half strength, and overlapping ball images add up.
    """
    h, w = base.shape
    k = 4
    ys, xs = (np.mgrid[0 : h * k, 0 : w * k] + 0.5) / k - 0.5
    mat_light = cv2.resize(base, (w * k, h * k), interpolation=cv2.INTER_LINEAR) / flashes
    image = np.zeros_like(mat_light)
    for flash in range(flashes):
        lit = mat_light
        if flash < len(balls):
            cx, cy, r = balls[flash]
            rho2 = ((xs - cx) ** 2 + (ys - cy) ** 2) / r**2
            lit = np.where(rho2 < 1.0, peak * np.sqrt(np.clip(1.0 - rho2, 0.0, None)), lit)
        image = image + lit
    image = cv2.GaussianBlur(image.astype(np.float32), (0, 0), 0.8 * k)
    image = cv2.resize(image, (w, h), interpolation=cv2.INTER_AREA)
    image += np.random.default_rng(seed).normal(0, noise, image.shape)
    return np.clip(np.rint(image), 0, 255).astype(np.uint8)


def test_fit_circle_is_exact_on_a_circle():
    angles = np.linspace(0, 2 * np.pi, 40, endpoint=False)
    x, y = 12.3 + 7.5 * np.cos(angles), -4.1 + 7.5 * np.sin(angles)
    assert fit_circle(x, y) == pytest.approx((12.3, -4.1, 7.5), abs=1e-9)


@pytest.mark.parametrize("centre", [(64.0, 64.0), (60.37, 66.81), (67.5, 61.25)])
def test_one_ball_on_a_flat_mat(centre):
    image = draw(mat((128, 128)), [(*centre, RADIUS)])
    (ball,) = detect_balls(image, (300, 500), RADIUS, CFG)
    assert ball.ok
    # Results are in full-sensor coordinates: the crop's origin is added.
    assert (ball.u - 300, ball.v - 500) == pytest.approx(centre, abs=0.1)
    assert ball.radius_px == pytest.approx(RADIUS, abs=0.5)


def test_two_flash_images_come_back_left_to_right():
    balls = [(190.3, 60.2, 38.0), (62.6, 66.4, 37.0)]
    image = draw(mat((130, 260)), balls, flashes=2)
    found = detect_balls(image, (0, 0), RADIUS, CFG)
    assert [b.ok for b in found] == [True, True]
    for ball, (cx, cy, r) in zip(found, sorted(balls), strict=True):
        assert (ball.u, ball.v) == pytest.approx((cx, cy), abs=0.1)
        assert ball.radius_px == pytest.approx(r, abs=0.5)


def test_background_removes_a_textured_mat():
    """Two flashes per frame over a blotchy mat: the case that needs the background."""
    base = mat((128, 128), level=60.0, texture=0.3, seed=4)
    centre = (61.7, 66.2)
    image = draw(base, [(*centre, RADIUS)], flashes=2, seed=1)
    background = draw(base, [], flashes=2, seed=2)

    (with_background,) = detect_balls(image, (0, 0), RADIUS, CFG, background=background)
    assert with_background.ok
    assert (with_background.u, with_background.v) == pytest.approx(centre, abs=0.15)


def test_nothing_changed_means_no_ball():
    base = mat((128, 128), level=60.0, texture=0.3, seed=4)
    resting = draw(base, [(64.0, 64.0, RADIUS)], seed=1)
    background = draw(base, [(64.0, 64.0, RADIUS)], seed=2)
    assert detect_balls(resting, (0, 0), RADIUS, CFG, background=background) == []
    assert detect_balls(draw(base, []), (0, 0), RADIUS, CFG) == []


def test_a_ball_cut_by_the_crop_edge_is_flagged():
    image = draw(mat((128, 128)), [(110.0, 64.0, RADIUS)])
    (ball,) = detect_balls(image, (0, 0), RADIUS, CFG)
    assert ball.clipped and not ball.ok


def test_overlapping_images_are_flagged():
    """A slow ball under two flashes: the images run together and neither can be used."""
    image = draw(mat((130, 220)), [(80.0, 64.0, RADIUS), (125.0, 66.0, RADIUS)], flashes=2)
    found = detect_balls(image, (0, 0), RADIUS, CFG)
    assert found and all(b.merged for b in found)


def test_edge_fit_alone_is_good_to_about_half_a_pixel():
    centre = (60.37, 66.81)
    image = draw(mat((128, 128)), [(*centre, RADIUS)])
    (ball,) = detect_balls(image, (0, 0), RADIUS, CFG, refine=False)
    assert ball.ok
    assert (ball.u, ball.v) == pytest.approx(centre, abs=0.5)


def test_saturated_and_marked_balls_still_centre():
    """Dark dots and a blown-out highlight are left out of the fit."""
    centre = (63.4, 65.1)
    image = draw(mat((128, 128)), [(*centre, RADIUS)], peak=180.0).astype(np.float32)
    ys, xs = np.mgrid[0:128, 0:128]
    for dx, dy in [(-18, -9), (12, 20), (22, -14), (-6, 24)]:
        image[np.hypot(xs - centre[0] - dx, ys - centre[1] - dy) < 3.5] *= 0.15
    image[np.hypot(xs - centre[0] - 4, ys - centre[1] + 5) < 5] = 255
    (ball,) = detect_balls(image.astype(np.uint8), (0, 0), RADIUS, CFG)
    assert ball.ok
    assert (ball.u, ball.v) == pytest.approx(centre, abs=0.15)
