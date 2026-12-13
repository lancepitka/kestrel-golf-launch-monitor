import math

import msgspec
import pytest

from kestrel.protocol import calibfile, export
from kestrel.protocol.config import ConfigError, Section, load_config
from kestrel.protocol.result import MPS_PER_MPH, BallLaunch, ShotResult


@pytest.mark.parametrize(
    ("speed", "vla", "hla", "spin", "axis"),
    [
        (70.0, 12.0, 0.0, 2800.0, 0.0),
        (45.0, 25.0, -6.0, 7500.0, 12.0),
        (75.0, 9.5, 4.0, 2200.0, -20.0),
        (20.0, 40.0, 30.0, 9000.0, 35.0),
    ],
)
def test_angles_round_trip_through_the_vectors(speed, vla, hla, spin, axis):
    ball = BallLaunch.from_angles(
        speed_mps=speed, vla_deg=vla, hla_deg=hla, total_spin_rpm=spin, spin_axis_deg=axis
    )
    assert ball.speed_mps == pytest.approx(speed)
    assert ball.vla_deg == pytest.approx(vla)
    assert ball.hla_deg == pytest.approx(hla)
    assert ball.total_spin_rpm == pytest.approx(spin)
    assert ball.spin_axis_deg == pytest.approx(axis)
    assert ball.speed_mph == pytest.approx(speed / MPS_PER_MPH)


def test_room_frame_sign_conventions():
    # +Y is left of the target line, so a positive HLA is a ball that starts left.
    left = BallLaunch.from_angles(speed_mps=50, vla_deg=10, hla_deg=5)
    assert left.velocity_mps[1] > 0 and left.velocity_mps[0] > 0 and left.velocity_mps[2] > 0

    # Pure backspin: the top of the ball moves back toward the golfer (-X).
    # v_top = w x r with r = (0, 0, R)  ->  x component is w_y * R, so w_y must be negative.
    back = BallLaunch.from_angles(speed_mps=50, vla_deg=10, total_spin_rpm=3000)
    assert back.spin_rpm == pytest.approx((0.0, -3000.0, 0.0))
    assert back.backspin_rpm == pytest.approx(3000.0)
    assert back.sidespin_rpm == pytest.approx(0.0)

    # Magnus force goes as w x v. Backspin must lift (+Z), and a positive spin axis
    # must push the ball left (+Y).
    draw = BallLaunch.from_angles(speed_mps=50, vla_deg=0, total_spin_rpm=3000, spin_axis_deg=20)
    wx, wy, wz = draw.spin_rpm
    vx, vy, vz = draw.velocity_mps
    force = (wy * vz - wz * vy, wz * vx - wx * vz, wx * vy - wy * vx)
    assert force[2] > 0
    assert force[1] > 0
    assert draw.sidespin_rpm == pytest.approx(3000 * math.sin(math.radians(20)))


def test_backspin_is_measured_square_to_the_launch_direction():
    # The same spin, launched 30 degrees left, must still read as pure backspin.
    ball = BallLaunch.from_angles(speed_mps=40, vla_deg=15, hla_deg=30, total_spin_rpm=5000)
    assert ball.backspin_rpm == pytest.approx(5000.0)
    assert ball.spin_axis_deg == pytest.approx(0.0, abs=1e-9)
    # Rifle spin (about the direction of travel) is left out of the total.
    c, s = math.cos(math.radians(30)), math.sin(math.radians(30))
    rifled = BallLaunch(
        velocity_mps=ball.velocity_mps,
        spin_rpm=(ball.spin_rpm[0] + 900 * c, ball.spin_rpm[1] + 900 * s, ball.spin_rpm[2]),
    )
    assert rifled.total_spin_rpm == pytest.approx(5000.0)


def test_unmeasured_spin_reads_as_none():
    ball = BallLaunch.from_angles(speed_mps=30, vla_deg=20)
    assert ball.spin_rpm is None
    assert ball.total_spin_rpm is None and ball.spin_axis_deg is None
    result = ShotResult(shot_id="s", ball=ball)
    again = msgspec.json.decode(msgspec.json.encode(result), type=ShotResult)
    assert again == result and again.quality.ok


def test_checked_in_schemas_and_vectors_are_current():
    for path, text in export.generated_files().items():
        assert path.is_file(), f"{path} is missing; run python -m kestrel.protocol.export"
        assert path.read_text(encoding="utf-8") == text, (
            f"{path.name} is out of date; run python -m kestrel.protocol.export"
        )


def _calibration() -> calibfile.Calibration:
    eye = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    cam = calibfile.CameraCalibration(
        serial="A",
        image_size=(1440, 1080),
        K=[[4638.0, 0.0, 720.0], [0.0, 4638.0, 540.0], [0.0, 0.0, 1.0]],
        dist=[0.0] * 5,
        strip_offset_y=42,
    )
    return calibfile.Calibration(
        calibration_id="cal-test",
        created="2026-12-12",
        cameras=[cam, cam],
        stereo_R=eye,
        stereo_T=[0.0, -300.0, 0.0],
        room_R=eye,
        room_t=[0.0, 0.0, 2700.0],
    )


def test_calibration_file_round_trip(tmp_path):
    cal = _calibration()
    path = calibfile.save(cal, tmp_path / "cal.json")
    assert calibfile.load(path) == cal


def test_calibration_file_rejects_wrong_shape():
    cal = _calibration()
    cal.cameras = cal.cameras[:1]
    with pytest.raises(calibfile.CalibrationError):
        calibfile.loads(calibfile.dumps(cal))
    cal = _calibration()
    cal.schema_version = 99
    with pytest.raises(calibfile.CalibrationError):
        calibfile.loads(calibfile.dumps(cal))
    with pytest.raises(calibfile.CalibrationError):
        calibfile.loads(b"{}")


class _Inner(Section):
    gain: float = 1.5


class _Settings(Section):
    name: str = "default"
    inner: _Inner = msgspec.field(default_factory=_Inner)


def test_config_defaults_overrides_and_typos(tmp_path, monkeypatch):
    monkeypatch.setenv("KESTREL_CONFIG_DIR", str(tmp_path))
    assert load_config(None, _Settings, default_name="x.toml") == _Settings()

    (tmp_path / "x.toml").write_text('name = "custom"\n[inner]\ngain = 2.0\n', encoding="utf-8")
    loaded = load_config(None, _Settings, default_name="x.toml")
    assert loaded.name == "custom" and loaded.inner.gain == 2.0

    (tmp_path / "typo.toml").write_text("[inner]\ngian = 2.0\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="gian"):
        load_config(tmp_path / "typo.toml", _Settings)
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.toml", _Settings)
