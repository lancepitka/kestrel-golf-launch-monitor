"""The laser and LED strips (lights.py), against a fake libgpiod and a fake sysfs."""

import enum
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from kestrel.capture import lights as L
from kestrel.capture.config import LightsConfig
from kestrel.protocol import messages


class Value(enum.Enum):
    INACTIVE = 0
    ACTIVE = 1


class Request:
    def __init__(self, config):
        self.values = {offset: s.output_value for offset, s in config.items()}
        self.released = False
        self.fail = False

    def set_value(self, offset, value):
        if self.fail:
            raise OSError("line gone")
        self.values[offset] = value

    def release(self):
        self.released = True


class FakeGpiod:
    def __init__(self):
        self.line = SimpleNamespace(Value=Value, Direction=SimpleNamespace(OUTPUT="output"))
        self.requests = []

    def LineSettings(self, **kwargs):  # noqa: N802 - libgpiod's name
        return SimpleNamespace(**kwargs)

    def request_lines(self, path, *, consumer, config):
        request = Request(config)
        self.requests.append((path, consumer, request))
        return request


def pwm_tree(tmp_path: Path, monkeypatch, *, exported: bool = False) -> Path:
    """/sys/class/pwm with the fan's chip and the RP1's PWM0, as the Pi 5 has them."""
    root = tmp_path / "pwm"
    devices = {"pwmchip0": "1f0009c000.pwm", "pwmchip1": L.RP1_PWM0}
    for chip in devices:
        (root / chip).mkdir(parents=True)
        (root / chip / "export").write_text("")
        if exported:
            for channel in (0, 1):
                (root / chip / f"pwm{channel}").mkdir()
    real = os.path.realpath

    def realpath(path, *args, **kwargs):
        path = Path(path)
        if path.name == "device" and path.parent.name in devices:
            return f"/sys/devices/platform/axi/1000120000.pcie/{devices[path.parent.name]}"
        return real(path, *args, **kwargs)

    monkeypatch.setattr(L.os.path, "realpath", realpath)
    return root


def make(tmp_path, monkeypatch, cfg=None, **kwargs):
    root = pwm_tree(tmp_path, monkeypatch, exported=True)
    gpiod = FakeGpiod()
    lights = L.PiLights(
        cfg or LightsConfig(),
        gpiod=gpiod,
        laser_line=("/dev/gpiochip0", 21),
        pwm_root=str(root),
        sleep=lambda s: None,
        **kwargs,
    )
    return lights, gpiod.requests[0][2], root / "pwmchip1"


def read(path: Path) -> int:
    return int(path.read_text())


@pytest.mark.parametrize(
    ("state", "ready", "laser", "expected"),
    [
        (messages.STATE_CAPTURE, False, "until_ready", L.LightState(laser=True, red=100.0)),
        (messages.STATE_CAPTURE, True, "until_ready", L.LightState(green=100.0)),
        (messages.STATE_CAPTURE, True, "on", L.LightState(laser=True, green=100.0)),
        (messages.STATE_CAPTURE, False, "off", L.LightState(red=100.0)),
        (messages.STATE_SETUP, False, "until_ready", L.LightState(laser=True)),
        (messages.STATE_SETUP, False, "off", L.OFF),
        (messages.STATE_UNCALIBRATED, False, "until_ready", L.LightState(laser=True, red=100.0)),
    ],
)
def test_what_the_lights_show(state, ready, laser, expected):
    cfg = LightsConfig(laser=laser)
    assert L.light_state(cfg, state=state, ready=ready) == expected


def test_the_laser_starts_off_and_follows_the_state(tmp_path, monkeypatch):
    lights, request, chip = make(tmp_path, monkeypatch)
    assert request.values == {21: Value.INACTIVE}  # requested as an output, low
    lights.set(L.LightState(laser=True, red=100.0))
    assert request.values[21] is Value.ACTIVE
    assert read(chip / "pwm0" / "period") == 1_000_000  # 1 kHz
    assert read(chip / "pwm0" / "duty_cycle") == 1_000_000
    assert read(chip / "pwm1" / "duty_cycle") == 0
    assert read(chip / "pwm0" / "enable") == read(chip / "pwm1" / "enable") == 1

    lights.set(L.LightState(green=25.0))
    assert request.values[21] is Value.INACTIVE
    assert read(chip / "pwm0" / "duty_cycle") == 0
    assert read(chip / "pwm1" / "duty_cycle") == 250_000

    lights.close()
    assert read(chip / "pwm1" / "duty_cycle") == 0 and request.released
    assert request.values[21] is Value.INACTIVE  # a released line keeps this


def test_the_strips_are_exported_and_waited_for(tmp_path, monkeypatch):
    root = pwm_tree(tmp_path, monkeypatch)
    chip = root / "pwmchip1"
    waits = []

    def sleep(seconds):  # the kernel makes pwmN when the channel is exported
        waits.append(seconds)
        channel = chip / f"pwm{int((chip / 'export').read_text())}"
        channel.mkdir(exist_ok=True)
        for name in ("duty_cycle", "period", "enable"):
            (channel / name).touch()

    lights = L.PiLights(
        LightsConfig(pwm_hz=2000),
        gpiod=FakeGpiod(),
        laser_line=("/dev/gpiochip0", 21),
        pwm_root=str(root),
        sleep=sleep,
    )
    assert len(waits) == 2 and (chip / "export").read_text() == "1\n"  # 0, then 1
    lights.set(L.LightState(red=50.0))
    assert read(chip / "pwm0" / "period") == 500_000
    assert read(chip / "pwm0" / "duty_cycle") == 250_000
    assert not (root / "pwmchip0" / "pwm0").exists()  # the fan's chip is left alone


def test_without_the_overlay_it_says_what_to_add(tmp_path, monkeypatch):
    root = tmp_path / "pwm"
    root.mkdir()
    gpiod = FakeGpiod()
    with pytest.raises(L.LightsError, match="dtoverlay=pwm-2chan"):
        L.PiLights(
            LightsConfig(), gpiod=gpiod, laser_line=("/dev/gpiochip0", 21), pwm_root=str(root)
        )
    assert gpiod.requests[0][2].released  # GPIO21 is let go again


def test_a_failure_is_logged_once_and_never_raised(tmp_path, monkeypatch, caplog):
    lights, request, chip = make(tmp_path, monkeypatch)
    request.fail = True
    with caplog.at_level(logging.ERROR):
        lights.set(L.LightState(laser=True))
        lights.set(L.LightState(red=10.0))
    assert len(caplog.records) == 1
    request.fail = False
    lights.set(L.LightState(red=10.0))
    assert read(chip / "pwm0" / "duty_cycle") == 100_000


def test_driver_choice(monkeypatch):
    monkeypatch.setattr(L, "on_a_pi5", lambda: False)
    assert isinstance(L.open_lights(LightsConfig()), L.NoLights)  # "auto" off a Pi
    assert isinstance(L.open_lights(LightsConfig(driver="none")), L.NoLights)
    with pytest.raises(ValueError, match="lights.driver"):
        L.open_lights(LightsConfig(driver="blink"))
    with pytest.raises(ValueError, match="lights.laser"):
        L.open_lights(LightsConfig(laser="sometimes"))


def test_a_pi_without_libgpiod_runs_with_the_lights_off(monkeypatch, caplog):
    def broken(cfg):
        raise L.LightsError("the gpiod module (libgpiod v2) is missing")

    monkeypatch.setattr(L, "PiLights", broken)
    with caplog.at_level(logging.ERROR):
        lights = L.open_lights(LightsConfig(driver="pi"))
    assert isinstance(lights, L.NoLights) and "stay off" in caplog.text


def test_on_a_pi5(tmp_path):
    model = tmp_path / "model"
    model.write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\x00")
    assert L.on_a_pi5(str(model))
    model.write_bytes(b"Raspberry Pi 4 Model B Rev 1.5\x00")
    assert not L.on_a_pi5(str(model))
    assert not L.on_a_pi5(str(tmp_path / "missing"))
