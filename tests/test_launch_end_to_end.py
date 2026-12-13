"""Simulated shot -> analysis, compared with the simulator's ground truth.

The targets are the initial ones in project notes 10.12: ball speed within 0.5 mph,
launch angle and direction within 0.5 degrees. The analysis is given the simulated
rig's exact geometry, so these measure the image analysis alone, not calibration.
"""

import pytest

from kestrel.analysis.cli import analyse_main
from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.pipeline import ShotRejected, analyse
from kestrel.protocol import calibfile
from kestrel.protocol.bundle import BundleBuilder, ShotBundle
from kestrel.protocol.messages import CROP_BACKGROUND
from kestrel.protocol.result import MPS_PER_MPH
from kestrel.tools import sweep, viewer

CFG = AnalysisConfig()


def errors(result, launch) -> tuple[float, float, float]:
    ball = result.ball
    return (
        (ball.speed_mps - launch.speed_mps) / MPS_PER_MPH,
        ball.vla_deg - launch.vla_deg,
        ball.hla_deg - launch.hla_deg,
    )


def assert_on_target(result, launch) -> None:
    speed, vla, hla = errors(result, launch)
    assert abs(speed) < 0.5, f"speed off by {speed:+.2f} mph"
    assert abs(vla) < 0.5, f"launch angle off by {vla:+.2f} deg"
    assert abs(hla) < 0.5, f"launch direction off by {hla:+.2f} deg"


def test_driver_shot_two_flashes(sim, driver):
    bundle, launch = driver
    analysis = analyse(bundle, sim.truth, CFG)
    assert analysis.result.quality.ok and analysis.result.quality.flags == []
    assert analysis.result.shot_id == bundle.shot.shot_id and analysis.result.mode == "double"
    assert analysis.result.quality.metrics["positions_used"] >= 5
    assert analysis.result.ball.spin_rpm is not None  # checked in test_spin_end_to_end.py
    assert_on_target(analysis.result, launch)
    # The ball's rest position: the room origin, one ball radius up. It comes from the
    # quick edge fit, which is good along and across the mat but coarse in height.
    assert analysis.rest_mm[:2] == pytest.approx([0.0, 0.0], abs=1.5)
    assert analysis.rest_mm[2] == pytest.approx(21.3, abs=8.0)
    # Every flash image used is timed within the frame it was found in.
    for obs in analysis.observations:
        assert obs.t_s in bundle.shot.timing.flash_times_s(obs.frame_index)


@pytest.mark.parametrize(
    ("speed", "vla", "hla", "mode", "seed"),
    [
        (25.0, 24.0, -5.0, "single", 11),  # a wedge: one flash per frame
        (45.0, 18.0, 6.0, "double", 12),  # a mid iron, pushed left
        (80.0, 9.0, -3.0, "double", 13),  # as fast as a ball gets
    ],
)
def test_shots_across_the_bag(sim, render_shot, speed, vla, hla, mode, seed):
    bundle, launch = render_shot(speed=speed, vla=vla, hla=hla, mode=mode, seed=seed)
    analysis = analyse(bundle, sim.truth, CFG)
    assert analysis.result.quality.ok
    assert_on_target(analysis.result, launch)


def rebuild(bundle: ShotBundle, *, keep_frame=lambda frame: True, keep_crop=lambda crop: True):
    """A copy of a bundle with some frames or crops left out."""
    shot = bundle.shot
    builder = BundleBuilder(
        shot_id=shot.shot_id,
        mode=shot.mode,
        timing=shot.timing,
        serials=tuple(cam.serial for cam in shot.cameras),
        calibration_id=shot.calibration_id,
    )
    for cam in shot.cameras:
        for frame in filter(keep_frame, cam.frames):
            copy = builder.add_frame(
                cam.camera,
                frame_index=frame.frame_index,
                frame_id=frame.frame_id,
                timestamp_ns=frame.timestamp_ns,
                exposure_delay_us=frame.exposure_delay_us,
            )
            for crop in filter(keep_crop, frame.crops):
                builder.add_crop(copy, crop.kind, crop.x, crop.y, bundle.patch(crop))
    return builder.build()


def test_a_bundle_without_background_still_solves_but_less_well(sim, driver):
    """As an older or simpler capture daemon would send it."""
    bundle, launch = driver
    plain = rebuild(bundle, keep_crop=lambda crop: crop.kind != CROP_BACKGROUND)
    analysis = analyse(plain, sim.truth, CFG)
    speed, vla, hla = errors(analysis.result, launch)
    # The mat's texture now disturbs every fit. Loose limits: this is the fallback.
    assert abs(speed) < 2.5 and abs(vla) < 3.0 and abs(hla) < 0.5


def test_the_wrong_calibration_is_caught_not_measured(sim, driver):
    """With the design geometry instead of the unit's own, the rays do not meet."""
    bundle, _ = driver
    with pytest.raises(ShotRejected, match="calibration") as excinfo:
        analyse(bundle, sim.nominal, CFG)
    assert "sim-truth" in str(excinfo.value) and "sim-nominal" in str(excinfo.value)


def test_a_bundle_with_no_flight_is_rejected(sim, driver):
    bundle, _ = driver
    first = min(frame.frame_index for frame in bundle.shot.cameras[0].frames)
    # Only the frames from before impact (and the background, on the first frame).
    at_rest = rebuild(bundle, keep_frame=lambda f: f.frame_index < 0 or f.frame_index == first)
    with pytest.raises(ShotRejected, match="usable ball positions"):
        analyse(at_rest, sim.truth, CFG)


def test_analyse_command_reports_against_the_truth(sim, driver, tmp_path, capsys):
    bundle, _ = driver
    shot_file = bundle.save(tmp_path / "shot.kshot")
    cal_file = calibfile.save(sim.truth.to_calibration(created="2026-12-12"), tmp_path / "c.json")
    analyse_main([str(shot_file), "--calibration", str(cal_file)])
    out = capsys.readouterr().out
    assert "ball speed" in out and "mph" in out and "against the simulator's truth" in out

    with pytest.raises(SystemExit, match="no calibration file"):
        analyse_main([str(shot_file), "--calibration", str(tmp_path / "missing.json")])


def test_viewer_draws_the_fits(sim, driver, tmp_path, capsys):
    bundle, _ = driver
    shot_file = bundle.save(tmp_path / "shot.kshot")
    cal_file = calibfile.save(sim.truth.to_calibration(created="2026-12-12"), tmp_path / "c.json")
    viewer.main([str(shot_file), "--fit", "--calibration", str(cal_file), "--no-open"])
    assert "analysis:" in capsys.readouterr().out
    assert (tmp_path / "shot.png").stat().st_size > 10_000


def test_sweep_report(sim):
    rows = sweep.run_sweep(sim, sim.truth, CFG, [30.0, 60.0], [14.0], [0.0])
    assert [row.mode for row in rows] == ["single", "double"]
    report = sweep.report(rows)
    assert "2 of 2 shots solved; 2 within the launch targets" in report
    assert "spin reported for 2 of 2 shots; 2 within 5 %" in report
