"""Calibration from rendered board views, checked against the simulated unit's true geometry.

The simulator renders the cameras as they really are (mounted a few millimetres and
tenths of a degree off the design, lenses slightly off nominal). The calibration
tools see only the images, and must come out measuring like the truth.
"""

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.pipeline import analyse
from kestrel.calibration import calibrate, solve
from kestrel.calibration import cli as calibrate_cli
from kestrel.calibration.config import CalibrateConfig
from kestrel.calibration.model import Camera, StereoRig
from kestrel.calibration.session import Session, write_image
from kestrel.protocol import calibfile
from kestrel.protocol.result import MPS_PER_MPH
from kestrel.sim.board import BoardRenderer, flat_on_mat, write_session
from kestrel.sim.bundles import SimRig
from kestrel.sim.render import Renderer
from kestrel.sim.still import render_still
from kestrel.tools import check_ball

CFG = CalibrateConfig()
BALL_RADIUS_MM = 21.335


@pytest.fixture(scope="module")
def session(sim, tmp_path_factory) -> Session:
    """Ten tilted views and the board on the mat (the tool's default is twenty)."""
    return write_session(sim, CFG.board, tmp_path_factory.mktemp("calibration"), views=10, seed=3)


@pytest.fixture(scope="module")
def outcome(session) -> calibrate.Outcome:
    return calibrate.calibrate(session, CFG, calibration_id="solved", created="2026-12-12")


def test_the_solved_calibration_measures_like_the_true_unit(sim, outcome):
    assert outcome.warnings == []
    errors = outcome.calibration.rms_px
    assert set(errors) == {"cam0", "cam1", "stereo", "room"}
    assert max(errors.values()) < 0.15  # the notes' target is 0.3 px
    diff = solve.compare(sim.truth, outcome.rig)
    assert diff["position_max_mm"] < 0.5
    assert diff["length_max_pct"] < 0.05  # 0.08 mph on a drive
    assert diff["vla_max_deg"] < 0.03 and diff["hla_max_deg"] < 0.03
    for found, true in zip(outcome.rig.cameras, sim.truth.cameras, strict=True):
        assert found.serial == true.serial
        assert found.K[0, 0] == pytest.approx(true.K[0, 0], rel=0.002)
        assert np.linalg.norm(found.centre - true.centre) < 2.0
        # The session says which strip the cameras are set to, and that is kept.
        assert found.strip_rect == true.strip_rect
    # The design geometry, which is all there is without a calibration, is far worse.
    assert solve.compare(sim.truth, sim.nominal)["position_max_mm"] > 5.0

    cal = outcome.calibration
    assert cal.calibration_id == "solved" and cal.square_mm == 40.0 and cal.created == "2026-12-12"
    report = "\n".join(outcome.report)
    assert "camera 0 (SIM-CAM0): 10 views" in report and "left of the target line" in report
    assert "stereo: 10 views" in report and "capture strips: OffsetY" in report


def test_a_shot_measured_with_the_solved_calibration(sim, driver, outcome):
    bundle, launch = driver
    cfg = AnalysisConfig()
    solved = analyse(bundle, outcome.rig, cfg).result
    exact = analyse(bundle, sim.truth, cfg).result
    assert solved.quality.ok and solved.quality.flags == ["calibration_mismatch"]  # ids differ
    assert abs(solved.ball.speed_mps - launch.speed_mps) / MPS_PER_MPH < 0.5
    assert abs(solved.ball.vla_deg - launch.vla_deg) < 0.5
    assert abs(solved.ball.hla_deg - launch.hla_deg) < 0.5
    assert solved.ball.total_spin_rpm == pytest.approx(launch.total_spin_rpm, rel=0.05)
    # The calibration adds almost nothing to the error the true geometry already has.
    assert abs(solved.ball.speed_mps - exact.ball.speed_mps) / MPS_PER_MPH < 0.1
    assert abs(solved.ball.vla_deg - exact.ball.vla_deg) < 0.05
    assert abs(solved.ball.hla_deg - exact.ball.hla_deg) < 0.05


def test_the_strips_can_be_chosen_from_the_solved_geometry(session, sim):
    centred = calibrate.calibrate(session, CFG, calibration_id="centred", centre_strips=True)
    for found, true in zip(centred.rig.cameras, sim.truth.cameras, strict=True):
        # The simulated cameras' strips were centred using the design geometry. The
        # unit is really mounted about 0.4 degrees off that, which is some 30 rows.
        assert abs(found.strip_offset_y - true.strip_offset_y) <= 60
        assert found.strip_offset_y % 2 == 0
        # The target line at mat level runs through the middle of the strip.
        v = found.project(np.array([[150.0, 0.0, 0.0]]))[0, 1]
        assert abs(v - (found.strip_offset_y + found.strip_height / 2)) < 12
        v_as_mounted = true.project(np.array([[150.0, 0.0, 0.0]]))[0, 1]
        assert abs(v - v_as_mounted) < 1.0


def moved(rig: StereoRig, turn_deg: float, shift_mm) -> StereoRig:
    """The whole unit turned about the vertical and shifted, the cameras fixed to each other."""
    a = np.radians(turn_deg)
    D = np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1.0]])
    cameras = []
    for cam in rig.cameras:
        fields = {name: getattr(cam, name) for name in cam.__dataclass_fields__}
        R = cam.R @ D.T
        cameras.append(Camera(**{**fields, "R": R, "t": cam.t - R @ np.asarray(shift_mm, float)}))
    return StereoRig(cameras=tuple(cameras), calibration_id="bumped")


def test_after_a_bump_only_the_room_frame_is_solved_again(sim, session, outcome, tmp_path):
    bumped = moved(sim.truth, 1.5, (12.0, -7.0, 2.0))
    assert solve.compare(bumped, outcome.rig)["position_max_mm"] > 10.0
    unit = SimRig(
        cfg=sim.cfg,
        truth=bumped,
        nominal=sim.nominal,
        pattern=sim.pattern,
        renderer=Renderer(bumped, sim.cfg.render, sim.pattern),
    )
    after = Session.create(tmp_path / "after", session.info)
    renderer = BoardRenderer(unit, CFG.board, sim.cfg.board_views)
    rng = np.random.default_rng(8)
    for camera in (0, 1):
        write_image(after.room_path(camera), renderer.render(camera, flat_on_mat(CFG.board), rng))

    again = calibrate.recalibrate_room(after, CFG, outcome.calibration, calibration_id="again")
    diff = solve.compare(bumped, again.rig)
    assert diff["position_max_mm"] < 0.5 and diff["vla_max_deg"] < 0.03
    # Lenses and the camera pair are untouched.
    assert again.calibration.cameras[0].K == outcome.calibration.cameras[0].K
    assert again.calibration.stereo_T == pytest.approx(outcome.calibration.stereo_T)
    assert again.calibration.room_t != outcome.calibration.room_t
    assert "kept from calibration 'solved'" in again.report[0]

    # The same through the command line.
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    calibfile.save(outcome.calibration, old)
    calibrate_cli.main(
        ["room", str(after.folder), "--calibration", str(old), "--out", str(new), "--id", "cli"]
    )
    assert calibfile.load(new).room_t == pytest.approx(again.calibration.room_t)


def test_the_command_line(session, sim, tmp_path, capsys):
    out = tmp_path / "calibration.json"
    calibrate_cli.main(["solve", str(session.folder), "--out", str(out), "--id", "cli", "-v"])
    printed = capsys.readouterr().out
    assert "view 0: " in printed and "wrote" in printed and "WARNING" not in printed
    assert calibfile.load(out).calibration_id == "cli"

    with pytest.raises(SystemExit):  # an existing calibration is not replaced by accident
        calibrate_cli.main(["solve", str(session.folder), "--out", str(out)])
    assert "already exists" in capsys.readouterr().err

    truth = tmp_path / "truth.json"
    calibfile.save(sim.truth.to_calibration(created="2026-12-12"), truth)
    calibrate_cli.main(["compare", str(truth), str(out)])
    assert "'sim-truth' against 'cli'" in capsys.readouterr().out

    with pytest.raises(SystemExit):
        calibrate_cli.main(["solve", str(tmp_path), "--out", str(tmp_path / "x.json")])
    assert "not a calibration session" in capsys.readouterr().err

    board = tmp_path / "board.png"
    calibrate_cli.main(["board", "--out", str(board), "--px-per-mm", "2"])
    assert board.stat().st_size > 1000


def test_balls_at_rest_read_where_they_are(sim, outcome):
    cfg = AnalysisConfig()
    placed = [(30.0, -20.0), (230.0, 40.0)]
    balls = render_still(sim, placed, seed=4)
    mats = render_still(sim, [], seed=4)
    points, seen = check_ball.measure(outcome.rig, *balls, cfg, mats)
    assert seen == (2, 2) and len(points) == 2
    for point, (x, y) in zip(points, placed, strict=True):
        assert np.allclose(point.position_mm[:2], [x, y], atol=0.6)
        # Notes section 9, step 5. What is left is the ball finder's own error: a
        # quarter of a pixel between the cameras is over a millimetre of height.
        assert point.position_mm[2] == pytest.approx(BALL_RADIUS_MM, abs=1.5)
        assert point.gap_mm < 0.3
    apart = np.linalg.norm(points[0].position_mm - points[1].position_mm)
    assert apart == pytest.approx(np.hypot(200.0, 60.0), abs=1.0)
    lines = check_ball.report(points)
    assert len(lines) == 3 and "ball 1 to ball 2" in lines[2]

    # Without the empty-mat images the balls are still found, less exactly.
    rough, _ = check_ball.measure(outcome.rig, *balls, cfg)
    assert len(rough) == 2 and abs(rough[0].position_mm[2] - BALL_RADIUS_MM) < 5.0


def test_the_origin_can_be_put_under_a_ball(sim, outcome, tmp_path, capsys):
    folder = tmp_path / "still"
    for name, placed in (("mat", []), ("ball", [(18.0, -11.0)])):
        for camera, strip in enumerate(render_still(sim, placed, seed=6)):
            write_image(folder / f"{name}_cam{camera}.png", strip)
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    calibfile.save(outcome.calibration, old)
    images = [str(folder / "ball_cam0.png"), str(folder / "ball_cam1.png")]
    mats = ["--mat", str(folder / "mat_cam0.png"), str(folder / "mat_cam1.png")]
    check_ball.main([*images, *mats, "--calibration", str(old), "--set-origin", "--out", str(new)])
    printed = capsys.readouterr().out
    assert "ball 1: +1" in printed and "mm downrange, -1" in printed and "wrote" in printed

    shifted = calibfile.load(new)
    assert shifted.calibration_id != "solved" and "Origin moved" in shifted.notes
    check_ball.main([*images, *mats, "--calibration", str(new)])
    assert "ball 1: +0.0 mm downrange, +0.0 mm left" in capsys.readouterr().out.replace(
        "-0.0", "+0.0"
    )
    # Nothing but the origin moved.
    a, b = StereoRig.from_calibration(calibfile.load(old)), StereoRig.from_calibration(shifted)
    assert np.allclose(a.cameras[0].R, b.cameras[0].R)
    assert np.allclose(b.cameras[0].centre - a.cameras[0].centre, [-18.0, 11.0, 0.0], atol=0.6)

    with pytest.raises(SystemExit):  # two balls: which one is the origin?
        two = render_still(sim, [(0.0, 0.0), (150.0, 0.0)], seed=6)
        for camera, strip in enumerate(two):
            write_image(folder / f"two_cam{camera}.png", strip)
        check_ball.main(
            [str(folder / "two_cam0.png"), str(folder / "two_cam1.png"), "--calibration", str(old),
             "--set-origin", "--out", str(tmp_path / "x.json")]
        )  # fmt: skip
    assert "exactly one ball" in capsys.readouterr().err
