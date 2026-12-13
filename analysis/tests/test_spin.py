"""Spin from markings, on drawn ball images: no simulator, so the search is tested alone."""

import math

import numpy as np
import pytest

from kestrel.analysis import spin
from kestrel.analysis.config import SpinConfig

RADIUS_MM = 21.335
RAD_S_PER_RPM = 2 * math.pi / 60
CFG = SpinConfig()


class DownwardCamera:
    """A distortion-free camera looking straight down, enough of the real one for make_view."""

    def __init__(self, x_mm: float = 225.0, y_mm: float = 0.0, height_mm: float = 2700.0) -> None:
        self.centre = np.array([x_mm, y_mm, height_mm])
        self.focal_px = 4637.7

    def project(self, points: np.ndarray) -> np.ndarray:
        rel = np.asarray(points, dtype=float) - self.centre
        depth = -rel[:, 2]
        return np.column_stack(
            [720 + self.focal_px * rel[:, 0] / depth, 540 - self.focal_px * rel[:, 1] / depth]
        )

    def rays(self, pixels: np.ndarray) -> np.ndarray:
        d = np.column_stack(
            [
                (pixels[:, 0] - 720) / self.focal_px,
                -(pixels[:, 1] - 540) / self.focal_px,
                -np.ones(len(pixels)),
            ]
        )
        return d / np.linalg.norm(d, axis=1, keepdims=True)


def dots(count: int = 24, seed: int = 3) -> np.ndarray:
    """Dot centres scattered over the ball, as unit vectors in the ball's own frame."""
    rng = np.random.default_rng(seed)
    centres = rng.normal(size=(count, 3))
    return centres / np.linalg.norm(centres, axis=1, keepdims=True)


def draw(cam, position, turn, marks, dot_mm=4.0, size=128, mat=30.0, noise=None):
    """A patch showing the ball at `position`, turned by `turn` (ball -> room), on a plain mat."""
    centre = cam.project(position[None])[0]
    x0, y0 = round(centre[0]) - size // 2, round(centre[1]) - size // 2
    us, vs = np.meshgrid(np.arange(x0, x0 + size), np.arange(y0, y0 + size))
    rays = cam.rays(np.column_stack([us.ravel(), vs.ravel()]).astype(float))
    oc = cam.centre - position
    b = rays @ oc
    disc = b * b - (oc @ oc - RADIUS_MM**2)
    hit = disc > 0
    image = np.full(size * size, mat)
    points = cam.centre + (-b[hit] - np.sqrt(disc[hit]))[:, None] * rays[hit]
    normals = (points - position) / RADIUS_MM
    facing = normals @ (oc / np.linalg.norm(oc))
    bright = 170.0 * (0.25 + 0.75 * facing)
    if len(marks):
        nearest = np.max((normals @ turn) @ marks.T, axis=1)
        inked = np.arccos(np.clip(nearest, -1, 1)) * RADIUS_MM < dot_mm / 2
        bright = np.where(inked, bright * 0.1, bright)
    image[hit] = bright
    if noise is not None:
        image = image + noise.normal(0, 2.0, image.shape)
    return np.clip(image, 0, 255).astype(np.uint8).reshape(size, size), (x0, y0)


def rodrigues(rotvec) -> np.ndarray:
    return spin.rotations(np.asarray(rotvec, dtype=float)[None])[0]


def views_of(spin_rpm, times, marks, *, cameras=None, speed_mps=60.0, cfg=CFG):
    """Ink maps of a ball flying downrange at `speed_mps`, turning at `spin_rpm` (room frame)."""
    omega = np.asarray(spin_rpm, dtype=float) * RAD_S_PER_RPM
    start = rodrigues([0.3, -0.2, 0.5])
    noise = np.random.default_rng(1)
    views = []
    for cam_index, cam in enumerate(cameras or (DownwardCamera(),)):
        for k, t in enumerate(times):
            position = np.array([60.0 + speed_mps * 1000 * t, 5.0, RADIUS_MM + 9000 * t])
            patch, origin = draw(cam, position, rodrigues(omega * t) @ start, marks, noise=noise)
            view = spin.make_view(patch, origin, None, 1, cam, cam_index, k, t, position, cfg)
            assert view is not None
            views.append(view)
    return views


def double_flash_times(count: int) -> list[float]:
    """Flash times with the gaps alternating 1.2 and 0.85 ms."""
    return [(k // 2) * 2.05e-3 + (k % 2) * 1.2e-3 for k in range(count)]


def test_rotation_matrices():
    assert np.allclose(spin.rotations(np.zeros((2, 3))), np.eye(3))
    quarter = rodrigues([0, 0, math.pi / 2])
    assert np.allclose(quarter @ [1, 0, 0], [0, 1, 0])  # right-hand rule about +Z
    vectors = np.random.default_rng(0).normal(size=(50, 3))
    turns = spin.rotations(vectors)
    assert np.allclose(turns @ turns.transpose(0, 2, 1), np.eye(3), atol=1e-12)
    assert np.allclose(np.linalg.det(turns), 1.0)
    assert np.allclose(np.einsum("mab,mb->ma", turns, vectors), vectors)  # the axis stays put
    angles = np.arccos((np.trace(turns, axis1=1, axis2=2) - 1) / 2)
    wrapped = np.abs((np.linalg.norm(vectors, axis=1) + math.pi) % (2 * math.pi) - math.pi)
    assert np.allclose(angles, wrapped)


def test_an_ink_map_shows_the_dots_and_nothing_else():
    cam = DownwardCamera()
    marks = dots()
    position = np.array([150.0, 0.0, 60.0])
    turn = rodrigues([0.1, 0.4, -0.2])
    patch, origin = draw(cam, position, turn, marks)
    view = spin.make_view(patch, origin, None, 1, cam, 0, 0, 0.0, position, CFG)
    # A dot 4 mm across on a 42.67 mm ball: 24 of them cover about 5 % of the surface.
    assert 0.02 < view.ink_fraction < 0.09
    assert 50 <= len(view.points) <= CFG.max_points
    assert np.allclose(np.linalg.norm(view.points, axis=1), 1.0, atol=1e-6)
    # Every point said to be inked lies on a dot, in the ball's own frame.
    nearest = np.max((view.points @ turn) @ marks.T, axis=1)
    off_dot_mm = np.arccos(np.clip(nearest, -1, 1)) * RADIUS_MM - 2.0
    assert np.percentile(off_dot_mm, 95) < 0.7  # about a pixel
    # The view looks along the line from the ball to the camera.
    toward = (cam.centre - position) / np.linalg.norm(cam.centre - position)
    assert np.allclose(view.axis, toward, atol=1e-3)

    blank, origin = draw(cam, position, turn, marks[:0])
    clean = spin.make_view(blank, origin, None, 1, cam, 0, 0, 0.0, position, CFG)
    assert clean.ink_fraction < 0.002 and len(clean.points) == 0


def test_a_ball_cut_off_by_the_crop_is_used_only_if_enough_shows():
    cam = DownwardCamera()
    position = np.array([150.0, 0.0, 60.0])
    patch, origin = draw(cam, position, np.eye(3), dots())
    most = spin.make_view(
        patch[:, 40:], (origin[0] + 40, origin[1]), None, 1, cam, 0, 0, 0.0, position, CFG
    )
    assert most is not None and not most.valid[:, :10].any()
    sliver = spin.make_view(
        patch[:, 80:], (origin[0] + 80, origin[1]), None, 1, cam, 0, 0, 0.0, position, CFG
    )
    assert sliver is None


@pytest.mark.parametrize(
    "spin_rpm, times",
    [
        ((0.0, -2800.0, 300.0), double_flash_times(10)),  # a drive: mostly backspin
        ((400.0, -6500.0, -1800.0), double_flash_times(10)),  # an iron, curving right
        ((0.0, -9000.0, 1200.0), [k * 2.05e-3 for k in range(8)]),  # a wedge, one flash a frame
        ((150.0, -900.0, 0.0), [k * 2.05e-3 for k in range(8)]),  # a chip
        ((0.0, 1500.0, 0.0), double_flash_times(8)),  # topspin, from a thinned shot
    ],
)
def test_the_spin_is_recovered(spin_rpm, times):
    views = views_of(spin_rpm, times, dots())
    fit = spin.find_spin(views, np.array([60.0, 0.0, 9.0]), CFG)
    assert fit is not None and fit.reliable
    error = np.linalg.norm(fit.spin_rpm - spin_rpm)
    assert error < max(40.0, 0.015 * np.linalg.norm(spin_rpm)), (fit.spin_rpm, error)
    assert fit.score > 0.4 and fit.score - fit.runner_up > 0.2
    assert fit.views == len(times) and fit.span_s == pytest.approx(times[-1] - times[0])


def test_two_cameras_and_a_launch_off_the_target_line():
    cameras = (DownwardCamera(y_mm=150.0), DownwardCamera(y_mm=-150.0))
    truth = np.array([900.0, -4200.0, 1500.0])
    views = views_of(truth, double_flash_times(6), dots(seed=8), cameras=cameras)
    assert [view.camera for view in views] == [0] * 6 + [1] * 6
    heading = np.array([55.0, -9.0, 14.0])  # the search box is laid out about this
    fit = spin.find_spin(views, heading, CFG)
    assert fit.reliable and np.linalg.norm(fit.spin_rpm - truth) < 0.015 * np.linalg.norm(truth)


def test_the_score_peaks_at_the_true_spin():
    truth = np.array([0.0, -5000.0, 800.0])
    views = views_of(truth, double_flash_times(8), dots())
    stack = spin.ViewSet(views, CFG)
    pairs, longest = stack.pairs_within(1.0, 4)
    assert longest == pytest.approx(views[-1].t_s - views[0].t_s)
    offsets = np.array(
        [[0, 0, 0], [0, 1000, 0], [0, -1000, 0], [1000, 0, 0], [0, 0, 1000], [0, 3000, 0]]
    )
    scores = stack.score(pairs, (truth + offsets) * RAD_S_PER_RPM)
    assert scores[0] > 0.4
    assert np.all(scores[1:5] < scores[0] - 0.1)
    assert scores[5] < 0.15  # a wrong spin scores about the share of the ball that is inked
    # Looking up a view in itself with no rotation is a perfect match.
    same = np.array([[k, k] for k in range(len(views))])
    # (Not 1: the ink map is blurred, and the score is damped by the overlap floor.)
    assert stack.score(same, np.zeros((1, 3)))[0] > 0.6


def test_a_ball_without_marks_gives_no_spin():
    views = views_of((0.0, -3000.0, 0.0), double_flash_times(6), dots()[:0])
    assert spin.find_spin(views, np.array([60.0, 0.0, 9.0]), CFG) is None
    assert spin.find_spin(views[:1], np.array([60.0, 0.0, 9.0]), CFG) is None
    assert spin.find_spin([], np.array([60.0, 0.0, 9.0]), CFG) is None


def test_a_single_mark_on_the_spin_axis_is_not_enough():
    # One dot at the pole of the spin axis looks the same whatever the spin rate.
    pole = np.array([[0.0, -1.0, 0.0]])
    omega = np.array([0.0, -4000.0, 0.0]) * RAD_S_PER_RPM
    cam = DownwardCamera()
    views = []
    for k, t in enumerate(double_flash_times(8)):
        position = np.array([60.0 + 60000 * t, 5.0, RADIUS_MM + 9000 * t])
        # Tilt the pole 60 degrees toward the camera so that the dot is in view.
        tilt = rodrigues([math.radians(60), 0, 0])
        patch, origin = draw(cam, position, tilt @ rodrigues(omega * t), pole, dot_mm=7.0)
        views.append(spin.make_view(patch, origin, None, 1, cam, 0, k, t, position, CFG))
    fit = spin.find_spin(views, np.array([60.0, 0.0, 9.0]), CFG)
    assert fit is None or not fit.reliable


def test_too_fast_a_spin_for_the_frame_rate_is_not_guessed():
    # One flash per frame, 2.05 ms apart: at 12 000 rpm the ball turns 148 degrees
    # between images, which leaves two images almost no surface in common.
    views = views_of((0.0, -12000.0, 0.0), [k * 2.05e-3 for k in range(8)], dots())
    fit = spin.find_spin(views, np.array([30.0, 0.0, 15.0]), CFG)
    assert fit is None or not fit.reliable
