"""Tests of kestrel-mcu with a stand-in for libgpiod and pyserial's loop:// port.

They check the order of the line changes, and that the board is never left held in reset.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

_spec = importlib.util.spec_from_file_location(
    "kestrel_mcu", Path(__file__).with_name("kestrel_mcu.py")
)
mcu = importlib.util.module_from_spec(_spec)
sys.modules["kestrel_mcu"] = mcu
_spec.loader.exec_module(mcu)

LINES = {"GPIO17": 17, "GPIO22": 22, "GPIO27": 27}
NAMES = {v: k for k, v in LINES.items()}


class FakeGpiod:
    """Enough of gpiod 2.x: chips, line lookup by name, requests. Logs every line change."""

    line = SimpleNamespace(
        Direction=SimpleNamespace(INPUT="input", OUTPUT="output"),
        Value=SimpleNamespace(ACTIVE=1, INACTIVE=0),
        Bias=SimpleNamespace(DISABLED="none", PULL_DOWN="down", PULL_UP="up"),
        Edge=SimpleNamespace(RISING="rising"),
    )

    def __init__(self, chips: dict[str, dict[str, int]] | None = None) -> None:
        self.chips = chips if chips is not None else {"/dev/gpiochip0": LINES}
        self.log: list[tuple] = []
        self.state: dict[str, dict] = {}

    @staticmethod
    def LineSettings(**kwargs):  # noqa: N802 - gpiod's name
        return dict(kwargs)

    def is_gpiochip_device(self, path):
        return path in self.chips

    def Chip(self, path):  # noqa: N802 - gpiod's name
        lines = self.chips[path]

        class Chip:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def line_offset_from_id(self, name):
                if name not in lines:
                    raise OSError("no such line")
                return lines[name]

        return Chip()

    def _set(self, offset, settings, how):
        name = NAMES[offset]
        self.log.append((how, name, dict(settings)))
        self.state[name] = dict(settings)

    def request_lines(self, path, *, consumer, config):
        gpiod = self
        for offset, settings in config.items():
            gpiod._set(offset, settings, "request")

        class Request:
            fd = 99

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                for offset in config:
                    gpiod.log.append(("release", NAMES[offset], None))
                return False

            def reconfigure_lines(self, new):
                for offset, settings in new.items():
                    gpiod._set(offset, settings, "reconfigure")

        return Request()


def make(**kwargs):
    fake = FakeGpiod(**kwargs)
    return fake, mcu.Gpio(gpiod=fake, chips=list(fake.chips))


def changes(fake, name):
    return [(how, s) for how, n, s in fake.log if n == name]


def assert_reset_pulse(fake):
    """GPIO17 (the reset FET's gate): high, then low, then released, in that order."""
    seen = changes(fake, "GPIO17")
    assert [how for how, _ in seen] == ["request", "reconfigure", "release"]
    assert seen[0][1] == {"direction": "output", "output_value": 1}
    assert seen[1][1] == {"direction": "output", "output_value": 0}


def assert_reset_released(fake):
    """The board is not left held in reset."""
    assert fake.state["GPIO17"] == {"direction": "output", "output_value": 0}


def test_reset_pulses_the_fet_gate_high_then_low():
    fake, gpio = make()
    mcu.reset(gpio)
    assert_reset_pulse(fake)
    assert_reset_released(fake)
    assert "GPIO27" not in fake.state  # BOOT0 untouched


def test_bootloader_raises_boot0_before_the_reset_and_leaves_it_high():
    fake, gpio = make()
    waits = []
    mcu.bootloader(gpio, sleep=waits.append)
    order = [(how, name) for how, name, _ in fake.log if how != "release"]
    assert order[0] == ("request", "GPIO27") and order[1] == ("request", "GPIO17")
    assert fake.state["GPIO27"] == {"direction": "output", "output_value": 1}
    assert waits == [mcu.BOOTLOADER_START_S]
    assert_reset_pulse(fake)


def test_run_lowers_boot0_before_the_reset():
    fake, gpio = make()
    mcu.run(gpio, sleep=lambda s: None)
    order = [(how, name) for how, name, _ in fake.log if how != "release"]
    assert order[:2] == [("request", "GPIO27"), ("request", "GPIO17")]
    assert fake.state["GPIO27"] == {"direction": "output", "output_value": 0}
    assert_reset_pulse(fake)


def test_flash_enters_the_bootloader_writes_then_runs(tmp_path):
    image = tmp_path / "kestrel.bin"
    image.write_bytes(b"\x00" * 64)
    fake, gpio = make()
    calls = []

    def execute(cmd):
        calls.append(cmd)
        assert fake.state["GPIO27"]["output_value"] == 1  # in the bootloader while it runs
        return 0

    assert mcu.flash(gpio, str(image), "loop://", execute=execute, sleep=lambda s: None) == 0
    assert calls == [
        ["stm32flash", "-b", "115200", "-w", str(image), "-v", "-g", "0x08000000", "loop://"]
    ]
    assert fake.state["GPIO27"]["output_value"] == 0  # then the firmware runs
    assert [how for how, _ in changes(fake, "GPIO17")].count("request") == 2
    assert_reset_released(fake)


def test_an_interrupted_reset_still_lets_the_board_go(monkeypatch):
    fake, gpio = make()

    def interrupted(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(mcu.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        mcu.reset(gpio)
    assert_reset_released(fake)


def test_a_failed_flash_leaves_the_board_in_its_bootloader(tmp_path, capsys):
    image = tmp_path / "kestrel.hex"
    image.write_text(":00000001FF\n")
    fake, gpio = make()
    code = mcu.flash(gpio, str(image), "loop://", execute=lambda cmd: 1, sleep=lambda s: None)
    assert code == 1
    assert fake.state["GPIO27"]["output_value"] == 1
    assert "still in its bootloader" in capsys.readouterr().err


def test_flash_refuses_a_missing_image_before_touching_a_line(tmp_path, capsys):
    fake, gpio = make()
    assert mcu.main(["--port", "loop://", "flash", str(tmp_path / "none.bin")], gpio=gpio) == 2
    assert fake.log == []
    assert "no firmware image" in capsys.readouterr().err


def test_lines_are_found_by_name_on_whichever_chip_has_them():
    fake, gpio = make(chips={"/dev/gpiochip0": {}, "/dev/gpiochip4": LINES})
    assert gpio.find("GPIO22") == ("/dev/gpiochip4", 22)


def test_a_chip_reached_by_two_names_is_looked_at_once(monkeypatch):
    """On a Pi 5, /dev/gpiochip4 is a link to /dev/gpiochip0."""
    fake = FakeGpiod(chips={"/dev/gpiochip0": LINES, "/dev/gpiochip4": LINES})
    monkeypatch.setattr(
        mcu.Path, "glob", lambda self, pattern: [PurePosixPath(p) for p in fake.chips]
    )
    monkeypatch.setattr(mcu.os.path, "realpath", lambda p: str(p).replace("gpiochip4", "gpiochip0"))
    assert mcu.Gpio(gpiod=fake).find("GPIO17") == ("/dev/gpiochip0", 17)


def test_a_missing_or_doubled_line_is_an_error():
    _, gpio = make(chips={"/dev/gpiochip0": {}})
    with pytest.raises(mcu.McuError, match="no GPIO line called GPIO17"):
        gpio.find("GPIO17")
    _, gpio = make(chips={"/dev/gpiochip0": LINES, "/dev/gpiochip1": LINES})
    with pytest.raises(mcu.McuError, match="more than one"):
        gpio.find("GPIO17")


def test_the_event_line_is_watched_for_rising_edges_with_a_pull_down():
    fake, gpio = make()
    with gpio.watch_rising("GPIO22"):
        pass
    assert fake.state["GPIO22"] == {
        "direction": "input",
        "edge_detection": "rising",
        "bias": "down",
    }


def test_loopback_passes_on_an_echoing_port(capsys):
    assert mcu.main(["--port", "loop://", "loopback", "--bytes", "5000"]) == 0
    assert "passed: 5000 random bytes" in capsys.readouterr().out


class Wire:
    """A port whose echo is missing or damaged."""

    baudrate = 921_600

    def __init__(self, echo):
        self.echo = echo

    def reset_input_buffer(self):
        pass

    def write(self, data):
        self.last = data

    def flush(self):
        pass

    def read(self, n):
        return self.echo(self.last)


def test_loopback_with_no_jumper_says_so():
    ok, message = mcu.loopback(Wire(lambda data: b""), total=1000)
    assert not ok and "jumpered" in message


def test_loopback_counts_damaged_and_missing_bytes():
    ok, message = mcu.loopback(Wire(lambda data: bytes([data[0] ^ 1]) + data[1:]), total=512)
    assert not ok and "2 of them wrong" in message
    ok, message = mcu.loopback(Wire(lambda data: data[:-1]), total=512)
    assert not ok and "255 came back" in message


def test_hex_line():
    assert mcu.hex_line(b"\x00\x0a\xff") == "00 0a ff"
