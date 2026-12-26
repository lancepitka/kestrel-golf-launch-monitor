"""The geometry behind the aiming guides and the choice of the ball's spot, and the
sharpness measure. The Setup page's use of them is in test_setup_page.py."""

import cv2
import numpy as np
import pytest

from kestrel.analysis import placement
from kestrel.analysis.ballcheck import BALL_RADIUS_MM
from kestrel.analysis.config import PlacementConfig
from kestrel.analysis.setup import focus_box, sharpness_of
from kestrel.calibration.config import LensConfig
from kestrel.calibration.model import Camera, StereoRig
from kestrel.capture.config import ReadyConfig
from kestrel.capture.detect import find_ball
from kestrel.capture.geometry import camera_views
from kestrel.sim.rig import nominal_rig

CFG = PlacementConfig()


def design() -> StereoRig:
    return placement.design_rig(CFG, LensConfig(), ("L", "R"), (1440, 1080), 480)


def moved(rig: StereoRig, x: float, y: float) -> StereoRig:
    """The same cameras, with the rest point moved to (x, y) on the mat."""
    shift = np.array([x, y, 0.0])
    cameras = []
    for cam in rig.cameras:
        fields = {name: getattr(cam, name) for name in cam.__dataclass_fields__}
        cameras.append(Camera(**{**fields, "t": cam.t + cam.R @ shift}))
    return StereoRig(cameras=tuple(cameras), calibration_id=f"moved {x} {y}")


def test_the_design_is_the_one_the_simulator_is_built_to(sim):
    for ours, theirs in zip(design().cameras, nominal_rig(sim.cfg.rig).cameras, strict=True):
        assert np.allclose(ours.K, theirs.K) and np.allclose(ours.R, theirs.R)
        assert np.allclose(ours.t, theirs.t)
        assert ours.strip_offset_y == theirs.strip_offset_y


def test_the_overlap_and_the_flight_are_what_the_strips_really_hold(sim):
    rig = sim.truth
    area = placement.overlap(rig).astype(np.float32)
    rng = np.random.default_rng(3)
    spots = rng.uniform((-500, -300), (800, 300), (500, 2))
    seen = placement.in_view(rig, np.column_stack([spots, np.zeros(500)]))
    depth = [cv2.pointPolygonTest(area, tuple(map(float, p)), True) for p in spots]
    for inside, d in zip(seen, depth, strict=True):
        if abs(d) > 1.0:  # the lens bends the edges by less than this
            assert inside == (d > 0)
    assert 100 < seen.sum() < 400

    # The ball is still in view where the flight is said to end, and not a little later.
    flight = float(placement.flight_in_view(rig, np.zeros((1, 2)), CFG)[0])
    assert 350 < flight < 600
    ends = []
    for v in np.radians(CFG.launch_deg):
        for h in np.radians(CFG.direction_deg):
            way = np.array([np.cos(v) * np.cos(h), np.cos(v) * np.sin(h), np.sin(v)])
            start = np.array([0, 0, BALL_RADIUS_MM])
            assert placement.in_view(rig, (start + flight * way)[None], BALL_RADIUS_MM)[0]
            ends.append(
                placement.in_view(rig, (start + (flight + 11) * way)[None], BALL_RADIUS_MM)[0]
            )
    assert not all(ends)


def test_a_unit_as_designed_keeps_its_spot_and_a_bad_spot_is_moved():
    good = placement.plan(design(), CFG, 60.0)
    assert good["now"]["suitable"] and good["keep"] and good["now"]["frames"] >= 2
    assert len(good["cells"]) == len(good["ys"]) and len(good["cells"][0]) == len(good["xs"])

    # The ball too far down the picture: the best spot is back toward the golfer.
    late = placement.plan(moved(design(), 200.0, 0.0), CFG, 60.0)
    assert not late["keep"] and late["now"]["suitable"]
    assert late["best"]["flight_mm"] > late["now"]["flight_mm"] + 100
    assert late["best"]["x_mm"] == pytest.approx(-200.0, abs=30.0)
    assert abs(late["best"]["y_mm"]) < 10
    assert max(map(max, late["cells"])) <= late["best"]["flight_mm"] + CFG.flight_slack_mm

    # Too far to the side: no room for the ready zone there.
    aside = placement.plan(moved(design(), 0.0, 90.0), CFG, 60.0)
    assert not aside["now"]["suitable"] and aside["best"]["y_mm"] < -20

    # And going to the best spot, there is nothing better.
    x, y = late["best"]["x_mm"], late["best"]["y_mm"]
    assert placement.plan(moved(design(), 200.0 + x, y), CFG, 60.0)["keep"]


def test_no_spot_is_suggested_when_none_will_do():
    none = placement.plan(design(), PlacementConfig(club_room_mm=2000.0), 60.0)
    assert none["best"] is None and not none["keep"] and none["overlap"]
    # Strips that do not share any of the mat.
    left, right = design().cameras
    fields = {name: getattr(right, name) for name in right.__dataclass_fields__}
    away = Camera(**{**fields, "t": right.t - right.R @ np.array([0.0, -2000.0, 0.0])})
    apart = placement.plan(StereoRig(cameras=(left, away)), CFG, 60.0)
    assert apart["overlap"] == [] and apart["best"] is None


def test_the_ready_zone_drawn_is_the_one_the_capture_unit_uses(sim):
    cal = sim.truth.to_calibration(created="2026-12-26")
    ready = ReadyConfig()
    for cam, view in zip(sim.truth.cameras, camera_views(cal), strict=True):
        left, top, right, bottom = placement.zone_rect(cam, ready.placement_mm)
        middle_v = (top + bottom) / 2
        # The unit may still take a ball partly outside its search square: up to a ball's
        # radius beyond the zone. Inside the zone it always does.
        room = view.ball_radius_px

        def accepted(u, v, cam=cam, view=view):
            image = np.full((cam.strip_height, cam.image_size[0]), 30, np.uint8)
            at = (round(u), round(v - cam.strip_offset_y))
            cv2.circle(image, at, round(view.ball_radius_px), 200, -1)
            return find_ball(image, view, ready) is not None

        for u in (left + 2, right - 2):
            assert accepted(u, middle_v)
        for u in (left - room - 8, right + room + 8):
            assert not accepted(u, middle_v)


def test_sharpness_peaks_in_focus_and_follows_neither_the_light_nor_the_noise():
    rng = np.random.default_rng(1)
    detail = cv2.GaussianBlur(rng.uniform(0, 255, (240, 240)).astype(np.float32), (0, 0), 1.5)

    def reading(blur: float, *, light: float = 0.5, noise: float = 2.0) -> float:
        scene = light * cv2.GaussianBlur(detail, (0, 0), blur)
        stills = [scene + rng.normal(0, noise, scene.shape) for _ in range(2)]
        return sharpness_of(*(np.clip(np.rint(s), 0, 255).astype(np.uint8) for s in stills))

    readings = [reading(blur) for blur in (12.0, 6.0, 3.0, 1.5, 0.8, 0.4)]
    assert readings == sorted(readings) and readings[-1] > 1.2 * readings[-2]
    # Far out of focus there is nothing to see, however noisy the sensor is.
    assert reading(12.0, noise=4.0) < 0.02 * readings[-1]
    assert reading(0.4, noise=4.0) == pytest.approx(readings[-1], rel=0.05)
    assert reading(0.4, light=0.25) == pytest.approx(readings[-1], rel=0.2)


def test_the_box_stays_inside_the_picture():
    assert focus_box((5, 1075), 240, (1440, 1080)) == (0, 840, 240, 240)
    assert focus_box((720, 540), 240, (1440, 1080)) == (600, 420, 240, 240)
