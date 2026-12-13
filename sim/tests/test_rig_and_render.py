import numpy as np
import pytest

from kestrel.calibration.model import StereoRig
from kestrel.protocol import calibfile
from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL, MODE_DOUBLE, MODE_SINGLE
from kestrel.protocol.result import BallLaunch
from kestrel.sim import rig
from kestrel.sim.bundles import SimRig, make_bundle
from kestrel.sim.config import SimConfig
from kestrel.sim.patterns import PATTERNS, make_pattern
from kestrel.sim.render import Renderer
from kestrel.sim.shot import (
    BALL_DIAMETER_MM,
    BALL_RADIUS_MM,
    ShotTruth,
    random_orientation,
    rodrigues,
)

CFG = SimConfig()


@pytest.fixture(scope="module")
def sim() -> SimRig:
    return SimRig.build(CFG)


def shot(speed=70.0, vla=12.0, hla=0.0, spin=2800.0, axis=0.0, impact=0.0004, seed=3, **kw):
    launch = BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=hla, total_spin_rpm=spin, spin_axis_deg=axis
    )
    orientation = random_orientation(np.random.default_rng(seed))
    return ShotTruth(launch=launch, impact_time_s=impact, orientation=orientation, **kw)


# ---------------------------------------------------------------- geometry


def test_nominal_rig_matches_the_design_notes():
    """Project notes sections 3, 4 and 10.3."""
    nominal = rig.nominal_rig(CFG.rig)
    c0, c1 = nominal.cameras
    assert c0.centre == pytest.approx([450, 150, 2700])
    assert c1.centre == pytest.approx([450, -150, 2700])
    assert c0.K[0, 0] == pytest.approx(16e3 / 3.45)

    # Strip offsets: notes say about 558 and 42 (they ignore the 6 degree pitch).
    assert c0.strip_offset_y == pytest.approx(558, abs=4)
    assert c1.strip_offset_y == pytest.approx(42, abs=4)

    for cam in nominal.cameras:
        x0, y0, w, h = cam.strip_rect
        mid_row = y0 + h / 2
        # The ball's rest point is inside the strip, near the strip's centre row.
        u, v = cam.project(np.array([[0.0, 0.0, BALL_RADIUS_MM]]))[0]
        assert 0 < u < w and abs(v - mid_row) < 6

        # View along the target line on the mat: about -265 to +583 mm.
        ends = np.array([[0, mid_row], [w - 1, mid_row]], dtype=float)
        dirs = cam.rays(ends)
        on_mat = cam.centre + (-cam.centre[2] / dirs[:, 2])[:, None] * dirs
        assert on_mat[0, 0] == pytest.approx(-265, abs=12)
        assert on_mat[1, 0] == pytest.approx(583, abs=12)
        # Scale about 0.58 mm per pixel; a ball is about 73 px across.
        mm_per_px = (on_mat[1, 0] - on_mat[0, 0]) / (w - 1)
        assert mm_per_px == pytest.approx(0.58, abs=0.02)
        assert BALL_DIAMETER_MM / mm_per_px == pytest.approx(73, abs=3)


def test_columns_run_downrange_and_the_baseline_is_along_rows():
    nominal = rig.nominal_rig(CFG.rig)
    cam = nominal.cameras[0]
    base = cam.project(np.array([[0.0, 0.0, 0.0]]))[0]
    downrange = cam.project(np.array([[100.0, 0.0, 0.0]]))[0]
    left = cam.project(np.array([[0.0, 100.0, 0.0]]))[0]
    assert downrange[0] - base[0] > 150 and abs(downrange[1] - base[1]) < 1
    assert abs(left[0] - base[0]) < 1 and left[1] - base[1] < -150  # +Y is toward smaller rows

    # The same point lands on different rows in the two cameras (disparity along v).
    point = np.array([[200.0, 30.0, 100.0]])
    p0, p1 = (c.project(point)[0] for c in nominal.cameras)
    assert abs(p0[0] - p1[0]) < 1
    assert p0[1] - p1[1] > 400


def test_rays_and_triangulation_invert_projection_on_the_perturbed_rig():
    truth = rig.true_rig(CFG.rig, CFG.rig_errors)
    assert not np.allclose(truth.cameras[0].R, rig.nominal_rig(CFG.rig).cameras[0].R)
    rng = np.random.default_rng(0)
    points = rng.uniform([-250, -120, 0], [570, 120, 400], (50, 3))
    px0, px1 = (c.project(points) for c in truth.cameras)

    for cam, px in zip(truth.cameras, (px0, px1), strict=True):
        dirs = cam.rays(px)
        to_points = points - cam.centre
        to_points /= np.linalg.norm(to_points, axis=1, keepdims=True)
        assert np.allclose(dirs, to_points, atol=1e-8)

    recovered, gap = truth.triangulate(px0, px1)
    assert np.allclose(recovered, points, atol=1e-5)
    assert gap.max() < 1e-5

    # A 0.1 px disparity error moves the height by about 0.5 mm (notes section 4).
    shifted, _ = truth.triangulate(px0 + [0, 0.05], px1 - [0, 0.05])
    assert np.abs(shifted[:, 2] - points[:, 2]).mean() == pytest.approx(0.5, abs=0.2)


def test_calibration_file_round_trips_the_rig(tmp_path):
    truth = rig.true_rig(CFG.rig, CFG.rig_errors)
    path = calibfile.save(truth.to_calibration(created="2026-12-12"), tmp_path / "cal.json")
    again = StereoRig.from_calibration(calibfile.load(path))
    points = np.array([[0.0, 0.0, 21.0], [300.0, -50.0, 150.0]])
    for a, b in zip(truth.cameras, again.cameras, strict=True):
        assert np.allclose(a.project(points), b.project(points), atol=1e-9)
        assert (a.strip_offset_y, a.serial) == (b.strip_offset_y, b.serial)


# ---------------------------------------------------------------- shot model


def test_ball_rests_then_flies():
    s = shot(speed=50, vla=20, hla=5, impact=0.001)
    assert s.position(0.0005) == pytest.approx([0, 0, BALL_RADIUS_MM])
    assert np.array_equal(s.rotation(0.0005), s.orientation)
    dt = 0.004
    moved = s.position(0.001 + dt) - s.position(0.001)
    expected = np.array(s.launch.velocity_mps) * 1000 * dt + [0, 0, -0.5 * 9810 * dt * dt]
    assert moved == pytest.approx(expected)


def test_drag_slows_the_ball_slightly():
    free, dragged = shot(speed=70), shot(speed=70, drag_cd=0.25)
    t = 0.0004 + 0.008
    lag = free.position(t)[0] - dragged.position(t)[0]
    assert 0.3 < lag < 1.5  # under a millimetre or so across the view


def test_rotation_follows_the_spin_vector():
    s = shot(spin=6000, axis=0, hla=0, impact=0.0)
    quarter_turn = 60 / 6000 / 4
    turned = s.rotation(quarter_turn) @ s.orientation.T
    # Backspin is a negative rotation about +Y: +Z (top of the ball) goes to -X (back).
    assert turned @ [0, 0, 1] == pytest.approx([-1, 0, 0], abs=1e-9)
    assert rodrigues(np.array([0, 0, np.pi / 2])) @ [1, 0, 0] == pytest.approx([0, 1, 0])


@pytest.mark.parametrize("name", sorted(PATTERNS))
def test_patterns_give_coverage_between_zero_and_one(name):
    rng = np.random.default_rng(1)
    dirs = rng.normal(size=(20000, 3))
    dirs /= np.linalg.norm(dirs, axis=1, keepdims=True)
    ink = make_pattern(name).ink(dirs)
    assert ink.shape == (20000,) and ink.min() >= 0 and ink.max() <= 1
    covered = ink.mean()
    assert covered == 0 if name == "blank" else 0.02 < covered < 0.35


# ---------------------------------------------------------------- renderer


def test_render_is_repeatable_and_noise_is_seeded(sim):
    s = shot()
    timing = CFG.timing.timing(MODE_DOUBLE)
    rect = (300, sim.truth.cameras[0].strip_offset_y + 150, 200, 160)
    clean1, _ = sim.renderer.render(0, s, 0, timing, rect)
    clean2, _ = Renderer(sim.truth, CFG.render, sim.pattern).render(0, s, 0, timing, rect)
    assert np.array_equal(clean1, clean2)
    noisy_a, _ = sim.renderer.render(0, s, 0, timing, rect, np.random.default_rng(5))
    noisy_b, _ = sim.renderer.render(0, s, 0, timing, rect, np.random.default_rng(5))
    noisy_c, _ = sim.renderer.render(0, s, 0, timing, rect, np.random.default_rng(6))
    assert np.array_equal(noisy_a, noisy_b) and not np.array_equal(noisy_a, noisy_c)
    assert 1.0 < np.std(noisy_a.astype(float) - clean1) < 8.0


def test_ball_appears_where_the_camera_model_says(sim):
    """Brightness-weighted centroid of a blank, glossless ball is at its projected centre."""
    cfg = SimConfig()
    cfg.render.specular = 0.0
    cfg.render.mat_texture = 0.0
    renderer = Renderer(sim.truth, cfg.render, make_pattern("blank"))
    s = shot(speed=60, vla=15, hla=-3, spin=0)
    timing = cfg.timing.timing(MODE_SINGLE)
    for cam_index, cam in enumerate(sim.truth.cameras):
        (t,) = timing.flash_times_s(2)
        u, v = cam.project(s.position(t)[None])[0]
        rect = (round(u) - 64, round(v) - 64, 128, 128)
        image, (x0, y0, _, _) = renderer.render(cam_index, s, 2, timing, rect)
        empty, _ = renderer.render(cam_index, shot(impact=10.0), 2, timing, rect)
        diff = image.astype(float) - empty.astype(float)  # the ball's light minus the mat's
        weight = np.clip(diff, 0, None)
        ys, xs = np.mgrid[0 : diff.shape[0], 0 : diff.shape[1]]
        cu = (weight * xs).sum() / weight.sum() + x0
        cv = (weight * ys).sum() / weight.sum() + y0
        # The light is off to one side of each lens, which pulls the bright side over.
        assert abs(cu - u) < 1.0 and abs(cv - v) < 1.5
        # Apparent width at half brightness is a bit under the 73 px geometric diameter.
        width = (diff[round(v) - y0] > diff.max() / 2).sum()
        assert 55 < width < 76


def test_double_flash_lowers_contrast_against_the_mat(sim):
    s = shot(speed=70)
    cam = sim.truth.cameras[0]
    means = {}
    for mode in (MODE_SINGLE, MODE_DOUBLE):
        timing = CFG.timing.timing(mode)
        t = timing.flash_times_s(2)[0]
        u, v = cam.project(s.position(t)[None])[0]
        image, _ = sim.renderer.render(0, s, 2, timing, (round(u) - 60, round(v) - 60, 120, 120))
        corner = image[:12, :12].astype(float).mean()  # mat only
        centre = image[50:70, 50:70].astype(float).mean()  # ball
        means[mode] = (corner, centre)
    assert means[MODE_DOUBLE][0] == pytest.approx(2 * means[MODE_SINGLE][0], rel=0.15)
    single_contrast = means[MODE_SINGLE][1] / means[MODE_SINGLE][0]
    double_contrast = means[MODE_DOUBLE][1] / means[MODE_DOUBLE][0]
    assert double_contrast < 0.75 * single_contrast


# ---------------------------------------------------------------- bundles


def test_bundle_layout_and_truth(sim, tmp_path):
    s = shot(speed=70, vla=12, hla=2, axis=5)
    bundle = make_bundle(sim, s, seed=11, shot_id="b1")
    again = ShotBundle.load(bundle.save(tmp_path / "b1.kshot"))
    assert again.shot == bundle.shot

    truth = bundle.shot.meta["truth"]
    assert truth["ball"]["speed_mps"] == pytest.approx(70)
    assert truth["pattern"] == "dots24"
    period = bundle.shot.timing.period_us * 1e-6

    for cam in bundle.shot.cameras:
        strip = sim.truth.cameras[cam.camera].strip_rect
        assert 40 <= len(cam.frames) <= 50  # 30 ms before to 60 ms after at 2.05 ms
        indices = [f.frame_index for f in cam.frames]
        assert indices == list(range(indices[0], indices[0] + len(indices)))
        with_ball = [f for f in cam.frames if any(c.kind == CROP_BALL for c in f.crops)]
        # 3 rest frames, the impact frame, and the flight frames until the ball leaves.
        assert 6 <= len(with_ball) <= 10
        assert with_ball[0].frame_index == -CFG.bundle.rest_frames
        ball_crops = [c for f in with_ball for c in f.crops if c.kind == CROP_BALL]

        # One background crop, on the first frame, covering every ball crop.
        (background,) = [c for f in cam.frames for c in f.crops if c.kind == CROP_BACKGROUND]
        assert background in cam.frames[0].crops
        for crop in ball_crops:
            assert background.x <= crop.x and crop.x + crop.w <= background.x + background.w
            assert background.y <= crop.y and crop.y + crop.h <= background.y + background.h
        # It shows the mat and the ball at rest, as the first rest frame does.
        rest = ball_crops[0]
        under = bundle.patch(background)[
            rest.y - background.y : rest.y - background.y + rest.h,
            rest.x - background.x : rest.x - background.x + rest.w,
        ]
        assert np.abs(under.astype(int) - bundle.patch(rest)).mean() < 3.0

        for frame in cam.frames:
            assert frame.exposure_delay_us == pytest.approx(12.85 + 1.95, abs=2.0)
            for crop in frame.crops:
                assert crop.w >= 100 and crop.h >= 100
                assert crop.x >= strip[0] and crop.x + crop.w <= strip[0] + strip[2]
                assert crop.y >= strip[1] and crop.y + crop.h <= strip[1] + strip[3]

    # Every truth image lies inside the crop of its frame, and is brighter than the mat.
    by_key = {(c.camera, f.frame_index): f for c in bundle.shot.cameras for f in c.frames}
    flight = [im for im in truth["images"] if im["t_s"] > s.impact_time_s + period]
    assert len(flight) >= 12
    for image in flight:
        (crop,) = [
            c for c in by_key[(image["camera"], image["frame_index"])].crops if c.kind == CROP_BALL
        ]
        u, v = image["centre_px"]
        assert crop.x <= u < crop.x + crop.w and crop.y <= v < crop.y + crop.h
        patch = bundle.patch(crop)
        assert patch[int(v) - crop.y, int(u) - crop.x] > np.median(patch) + 30
        assert image["radius_px"] == pytest.approx(36.5, abs=4)


def test_bundle_is_repeatable_for_a_seed(sim):
    s = shot()
    a, b, c = (make_bundle(sim, s, seed=seed) for seed in (4, 4, 5))
    assert bytes(a.payload) == bytes(b.payload)
    assert bytes(a.payload) != bytes(c.payload)
