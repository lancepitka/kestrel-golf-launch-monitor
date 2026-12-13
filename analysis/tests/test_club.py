"""The pieces of the club measurement, on drawn pictures with known answers."""

import cv2
import numpy as np
import pytest

from kestrel.analysis import club
from kestrel.analysis.config import ClubConfig


def test_face_is_estimated_from_path_and_ball_start():
    # The ball starts 80 % of the way from the path to the face: path 2 left, ball 4
    # left, so the face points 4.5 left.
    assert club.estimate_face(2.0, 4.0, 0.8) == pytest.approx(4.5)
    assert club.estimate_face(-3.0, 1.0, 0.8) == pytest.approx(2.0)
    # A ball that starts along the path was struck with a square-to-path face.
    assert club.estimate_face(2.5, 2.5, 0.8) == pytest.approx(2.5)
    # If the ball went exactly where the face points, the face is the ball's direction.
    assert club.estimate_face(-6.0, 1.5, 1.0) == pytest.approx(1.5)


def slab(shift=(0.0, 0.0), size=(120, 200)) -> np.ndarray:
    """A soft-edged bright slab with a darker patch on it, moved by `shift` (columns, rows)."""
    picture = np.zeros(size, np.float32)
    picture[40:80, 30:70] = 20.0
    picture[50:60, 40:50] = 8.0
    picture = cv2.GaussianBlur(picture, (0, 0), 1.5)
    move = np.float32([[1, 0, shift[0]], [0, 1, shift[1]]])
    return cv2.warpAffine(picture, move, (size[1], size[0]), flags=cv2.INTER_LINEAR)


def test_a_match_is_found_to_a_fraction_of_a_pixel():
    before, after = slab(), slab((57.3, -4.6))
    template, corner = before[30:90, 20:80], (20, 30)
    found = club._match(template, corner, after, (56.0, 0.0), (6, 10))
    assert found is not None
    assert found[0] == pytest.approx(57.3, abs=0.1) and found[1] == pytest.approx(-4.6, abs=0.1)
    assert found[2] > 0.98
    # The same when part of the search runs off the edge of the picture.
    near_edge = slab((125.0, 2.0))
    found = club._match(template, corner, near_edge, (124.0, 0.0), (6, 6))
    assert found[0] == pytest.approx(125.0, abs=0.1) and found[1] == pytest.approx(2.0, abs=0.1)


def test_a_best_fit_on_the_edge_of_the_search_is_no_answer():
    before, after = slab(), slab((57.3, -4.6))
    template, corner = before[30:90, 20:80], (20, 30)
    # The real answer lies outside what is searched: 10 columns off, 3 searched.
    assert club._match(template, corner, after, (47.0, -4.0), (3, 3)) is None
    # Nothing there at all.
    assert club._match(template, corner, np.zeros_like(after), (57.0, 0.0), (4, 4)) is None
    assert club._match(np.zeros((20, 20), np.float32), (0, 0), after, (0.0, 0.0), (4, 4)) is None


def test_the_head_is_kept_and_the_shaft_and_scraps_are_dropped():
    cfg = ClubConfig()
    mask = np.zeros((160, 220), np.uint8)
    mask[60:140, 80:114] = 1  # the head: 34 deep, 80 long
    mask[10:60, 100:109] = 1  # a shaft, 9 wide, joined to it
    mask[20:40, 30:48] = 1  # a scrap somewhere else, much smaller than the head
    wide = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
    head = club._head(mask, wide, cfg)
    assert head[60:140, 80:114].mean() > 0.97  # all but its rounded corners
    assert head[:57].sum() == 0  # no shaft, no scrap
    assert head[:, :78].sum() == 0 and head[:, 116:].sum() == 0

    # Two flash images side by side, a little out of line: each is kept whole.
    pair = np.zeros((160, 220), np.uint8)
    pair[60:140, 40:74] = 1
    pair[55:135, 110:144] = 1
    both = club._head(pair, wide, cfg)
    assert both[60:140, 40:74].mean() > 0.97 and both[55:135, 110:144].mean() > 0.97

    assert club._head(np.zeros((50, 50), np.uint8), wide, cfg).sum() == 0


def test_the_mats_grain_is_put_back_where_the_club_hid_it():
    cfg = ClubConfig()
    rng = np.random.default_rng(4)
    # One flash's view of the mat: grain around a level of 30.
    grain = cv2.GaussianBlur(rng.normal(0, 16, (120, 160)).astype(np.float32), (0, 0), 1.2)
    mat = 30.0 + grain
    before = np.rint(2 * mat).astype(np.uint8)  # two flashes of the mat
    # A club of brightness 45 covered a block of it during one of the two flashes.
    frame = 2 * mat
    frame[30:90, 50:100] = 45.0 + mat[30:90, 50:100]
    frame = np.rint(frame).astype(np.uint8)

    without = ClubConfig(grain_px=0)
    middle = (slice(36, 84), slice(56, 94))
    raw = club._club_alone(frame, before, grain, without)[middle]
    fixed = club._club_alone(frame, before, grain, cfg)[middle]
    # Without the correction the club's picture carries the mat's grain, upside down.
    # With it the club is nearly flat, at its own brightness above the mat's.
    assert raw.std() > 2.0
    assert fixed.std() < 0.4 * raw.std()
    assert fixed.mean() == pytest.approx(15.0, abs=1.0)
