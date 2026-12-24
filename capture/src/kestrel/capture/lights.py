"""The laser and the red and green LED strips, which the Pi drives itself (2026-12-22).

On the control board (docs/pcb-schematic-connections.md, "Laser and LED strips"):

    GPIO21 (pin 40)                  -> the laser's FET (J4). High = on
    GPIO12 (pin 32), PWM0 channel 0  -> the red strip's FET (J3 pin 2) and LED D2
    GPIO13 (pin 33), PWM0 channel 1  -> the green strip's FET (J3 pin 3) and LED D5

The laser is a line found by name through libgpiod v2 (python3-libgpiod, installed by
tools/pi-setup), held for as long as the daemon runs. The strips are the RP1's hardware
PWM through sysfs, which appears only with
`dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4` in config.txt; the chip is found by
its device, because its number changes between boots. The service's user needs the
`gpio` group for both.

What they show is `light_state`: red while no ball is ready, green once one is, and the
laser on until a ball is ready so the golfer can see where to put it. Nothing here may
stop shots being taken: if the pins cannot be had, the daemon runs with the lights off.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from kestrel.protocol import messages

from .config import LightsConfig

log = logging.getLogger(__name__)

LASER_LINE = "GPIO21"
RP1_PWM0 = "1f00098000.pwm"  # GPIO12/13; the fan's PWM is another chip, 1f0009c000
RED_CHANNEL = 0
GREEN_CHANNEL = 1
CONSUMER = "kestrel-capture"

DRIVERS = ("auto", "pi", "none")
LASER_MODES = ("until_ready", "on", "off")


class LightsError(RuntimeError):
    pass


@dataclass(frozen=True)
class LightState:
    laser: bool = False
    red: float = 0.0  # brightness, percent
    green: float = 0.0


OFF = LightState()


def light_state(cfg: LightsConfig, *, state: str, ready: bool) -> LightState:
    """What the lights show for the daemon's STATE and whether a ball is READY.

    `ready` is already false in a fault, in setup mode and with no calibration.
    """
    laser_wanted = cfg.laser != "off"
    if state == messages.STATE_SETUP:
        # The calibration board is laid on the laser cross; the strips stay dark.
        return LightState(laser=laser_wanted)
    if ready:
        return LightState(laser=cfg.laser == "on", green=cfg.brightness_percent)
    return LightState(laser=laser_wanted, red=cfg.brightness_percent)


class Lights(Protocol):
    def set(self, state: LightState) -> None:
        """Show STATE. Must not raise: a failure is logged and shots go on."""

    def close(self) -> None:
        """Turn everything off and let the pins go."""


class NoLights:
    """Drives nothing and remembers what it was asked: the simulated rig, a PC, tests."""

    def __init__(self) -> None:
        self.state = OFF
        self.history: list[LightState] = []

    def set(self, state: LightState) -> None:
        if state != self.state or not self.history:
            self.history.append(state)
        self.state = state

    def close(self) -> None:
        self.set(OFF)


class Pwm:
    """One channel of the RP1's PWM0, through sysfs."""

    def __init__(self, chip: Path, channel: int, hz: int, sleep: Callable[[float], None]):
        self.path = chip / f"pwm{channel}"
        if not self.path.is_dir():
            _write(chip / "export", channel)
            # udev gives the new files to the gpio group a moment after they appear.
            for _ in range(100):
                if all(os.access(self.path / n, os.W_OK) for n in ("duty_cycle", "enable")):
                    break
                sleep(0.02)
            else:
                raise LightsError(f"{self.path} did not become writable after export")
        self.period_ns = round(1e9 / hz)
        _write(self.path / "duty_cycle", 0)  # the duty may never exceed the period
        _write(self.path / "period", self.period_ns)
        _write(self.path / "enable", 1)

    def set(self, percent: float) -> None:
        percent = min(max(percent, 0.0), 100.0)
        _write(self.path / "duty_cycle", round(self.period_ns * percent / 100))


def _write(path: Path, value: int) -> None:
    try:
        path.write_text(f"{value}\n")
    except OSError as exc:
        raise LightsError(f"could not write {path}: {exc}") from exc


def find_pwm_chip(root: Path) -> Path:
    for chip in sorted(root.glob("pwmchip*")):
        if Path(os.path.realpath(chip / "device")).name == RP1_PWM0:
            return chip
    raise LightsError(
        f"no PWM chip for GPIO12/13 ({RP1_PWM0}): is "
        "dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4 in /boot/firmware/config.txt? "
        "(tools/pi-setup/setup.sh adds it)"
    )


def find_line(gpiod: Any, name: str) -> tuple[str, int]:
    """The chip and offset of the GPIO line called NAME, on whichever chip has it."""
    devices = Path("/dev").glob("gpiochip*")
    chips = sorted({os.path.realpath(p) for p in devices if gpiod.is_gpiochip_device(str(p))})
    found = []
    for path in chips:
        with contextlib.suppress(OSError, ValueError), gpiod.Chip(path) as chip:
            found.append((path, chip.line_offset_from_id(name)))
    if len(found) != 1:
        raise LightsError(f"expected one GPIO line called {name}, found {found or 'none'}")
    return found[0]


class PiLights:
    """GPIO21 for the laser and PWM0 for the strips, on a Raspberry Pi 5."""

    def __init__(
        self,
        cfg: LightsConfig,
        *,
        gpiod: Any = None,
        laser_line: tuple[str, int] | None = None,
        pwm_root: str = "/sys/class/pwm",
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if gpiod is None:
            try:
                import gpiod  # noqa: PLC0415 - python3-libgpiod, on the Pi only
            except ImportError as exc:
                raise LightsError(
                    "the gpiod module (libgpiod v2) is missing: sudo apt install python3-libgpiod"
                ) from exc
        self._gpiod = gpiod
        self._state: LightState | None = None
        self._failing = False
        path, self._laser_offset = laser_line or find_line(gpiod, LASER_LINE)
        value = gpiod.line.Value
        self._on, self._off = value.ACTIVE, value.INACTIVE
        settings = gpiod.LineSettings(direction=gpiod.line.Direction.OUTPUT, output_value=self._off)
        try:
            self._laser = gpiod.request_lines(
                path, consumer=CONSUMER, config={self._laser_offset: settings}
            )
        except OSError as exc:
            raise LightsError(f"could not have {LASER_LINE} for the laser: {exc}") from exc
        try:
            chip = find_pwm_chip(Path(pwm_root))
            self._red = Pwm(chip, RED_CHANNEL, cfg.pwm_hz, sleep)
            self._green = Pwm(chip, GREEN_CHANNEL, cfg.pwm_hz, sleep)
        except LightsError:
            self._laser.release()
            raise
        self.description = f"laser on {path} line {self._laser_offset}, strips on {chip.name}"

    def set(self, state: LightState) -> None:
        if state == self._state:
            return
        try:
            self._laser.set_value(self._laser_offset, self._on if state.laser else self._off)
            self._red.set(state.red)
            self._green.set(state.green)
        except (OSError, LightsError) as exc:
            if not self._failing:  # once, not on every status report
                log.error("could not set the laser and LED strips: %s", exc)
            self._failing = True
            self._state = None
            return
        if self._failing:
            log.info("the laser and LED strips answer again")
        self._failing = False
        self._state = state

    def close(self) -> None:
        self.set(OFF)
        with contextlib.suppress(Exception):
            self._laser.release()  # GPIO21 stays low: a released line keeps its state


def on_a_pi5(model_file: str = "/proc/device-tree/model") -> bool:
    try:
        return Path(model_file).read_bytes().startswith(b"Raspberry Pi 5")
    except OSError:
        return False


def open_lights(cfg: LightsConfig) -> Lights:
    """The lights for this unit. "auto" drives the Pi's pins on a Raspberry Pi 5 only."""
    if cfg.driver not in DRIVERS:
        raise ValueError(f"lights.driver must be one of {', '.join(DRIVERS)}, not {cfg.driver!r}")
    if cfg.laser not in LASER_MODES:
        raise ValueError(f"lights.laser must be one of {', '.join(LASER_MODES)}, not {cfg.laser!r}")
    driver = cfg.driver
    if driver == "auto":
        driver = "pi" if on_a_pi5() else "none"
    if driver == "none":
        return NoLights()
    try:
        lights = PiLights(cfg)
    except LightsError as exc:
        log.error("the laser and LED strips stay off: %s", exc)
        return NoLights()
    log.info("laser and LED strips: %s", lights.description)
    return lights
