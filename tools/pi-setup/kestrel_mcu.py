#!/usr/bin/env python3
"""kestrel-mcu: the Raspberry Pi's end of the link to the kestrel control board.

Resets the STM32, starts its ROM bootloader, flashes it with stm32flash, watches the
UART and the event line, and tests the UART with a jumper. Also switches the laser and
sets the red and green LED strips, which the Pi drives itself. See README.md beside this
file for the wiring.

The lines are found by name with libgpiod v2, not by chip number:

    GPIO17 (pin 11) -> 100R -> N-FET gate; the FET pulls NRST low. High = reset
    GPIO27 (pin 13) -> 1k -> BOOT0   high during a reset = ST's bootloader
    GPIO22 (pin 15) <- 1k <- PB14    events from the board (rising edges)
    GPIO21 (pin 40) -> 100R -> the laser's FET gate. High = laser on

The LED strips are on the RP1's hardware PWM, through sysfs (dtoverlay=pwm-2chan):

    GPIO12 (pin 32) PWM0 channel 0 -> 100R -> the red strip's FET (and red LED D2)
    GPIO13 (pin 33) PWM0 channel 1 -> 100R -> the green strip's FET (and green LED D5)
"""

from __future__ import annotations

import argparse
import contextlib
import os
import select
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

RESET_LINE = "GPIO17"
BOOT0_LINE = "GPIO27"
EVENT_LINE = "GPIO22"
LASER_LINE = "GPIO21"

PWM_ROOT = "/sys/class/pwm"
RP1_PWM0 = "1f00098000.pwm"  # GPIO12/13; the chip number varies (pwmchip0 is the fan's)
LED_CHANNELS = {"red": 0, "green": 1}
LED_HZ = 1_000

DEFAULT_PORT = "/dev/ttyAMA0"  # RP1 uart0 on GPIO14/15. Not /dev/serial0: that is the debug port.
APP_BAUD = 921_600
BOOTLOADER_BAUD = 115_200
FLASH_ADDRESS = "0x08000000"

RESET_PULSE_S = 0.010  # NRST held low this long; the STM32 needs 20 µs
BOOTLOADER_START_S = 0.050  # the ROM bootloader is ready well within this
CONSUMER = "kestrel-mcu"


class McuError(RuntimeError):
    """Something the user can act on; shown without a traceback."""


# --- GPIO ---------------------------------------------------------------------


class Gpio:
    """The three lines, through libgpiod v2 (`gpiod`, from python3-libgpiod).

    A line keeps its state when its request is released: checked on a Pi 5 (RP1) on
    2026-12-21. That is what leaves BOOT0 high between `bootloader` and `run`.
    """

    def __init__(self, gpiod: Any = None, chips: list[str] | None = None) -> None:
        if gpiod is None:
            try:
                import gpiod  # noqa: PLC0415
            except ImportError as exc:
                raise McuError(
                    "the gpiod module (libgpiod v2) is missing: sudo apt install python3-libgpiod"
                ) from exc
        self.gpiod = gpiod
        self.chips = chips

    def find(self, name: str) -> tuple[str, int]:
        """The chip and offset of the line called NAME. It must be on exactly one chip."""
        chips = self.chips
        if chips is None:
            # On a Pi 5, /dev/gpiochip4 is a link to gpiochip0, kept for old software.
            chips = sorted(
                {
                    os.path.realpath(p)
                    for p in Path("/dev").glob("gpiochip*")
                    if self.gpiod.is_gpiochip_device(str(p))
                }
            )
        found = []
        for path in chips:
            with self.gpiod.Chip(path) as chip, contextlib.suppress(OSError, ValueError):
                found.append((path, chip.line_offset_from_id(name)))
        if not found:
            raise McuError(f"no GPIO line called {name} on {', '.join(chips) or 'any chip'}")
        if len(found) > 1:
            raise McuError(f"more than one GPIO line called {name}: {found}")
        return found[0]

    def _settings(self, **kwargs: Any) -> Any:
        return self.gpiod.LineSettings(**kwargs)

    def pulse_high(self, name: str, seconds: float) -> None:
        """Drive NAME high for SECONDS, then low, and leave it low.

        It ends low whatever happens, even on Ctrl+C: on the reset line, high holds the
        board in reset.
        """
        line = self.gpiod.line
        path, offset = self.find(name)
        high = self._settings(direction=line.Direction.OUTPUT, output_value=line.Value.ACTIVE)
        low = self._settings(direction=line.Direction.OUTPUT, output_value=line.Value.INACTIVE)
        with self.gpiod.request_lines(path, consumer=CONSUMER, config={offset: high}) as request:
            try:
                time.sleep(seconds)
            finally:
                request.reconfigure_lines({offset: low})

    def drive(self, name: str, high: bool) -> None:
        """Set NAME as an output, high or low. It stays so after the program ends."""
        line = self.gpiod.line
        path, offset = self.find(name)
        value = line.Value.ACTIVE if high else line.Value.INACTIVE
        settings = self._settings(direction=line.Direction.OUTPUT, output_value=value)
        with self.gpiod.request_lines(path, consumer=CONSUMER, config={offset: settings}):
            pass

    def watch_rising(self, name: str) -> Any:
        """A request for rising edges on NAME (pull-down), for `monitor`. Close it after use."""
        line = self.gpiod.line
        path, offset = self.find(name)
        settings = self._settings(
            direction=line.Direction.INPUT,
            edge_detection=line.Edge.RISING,
            bias=line.Bias.PULL_DOWN,
        )
        return self.gpiod.request_lines(path, consumer=CONSUMER, config={offset: settings})


# --- PWM, for the LED strips --------------------------------------------------


class Pwm:
    """The RP1's PWM0 through sysfs: channel 0 on GPIO12, channel 1 on GPIO13.

    It appears only with `dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4` in
    config.txt (setup.sh adds it). Load it from config.txt only: removing it at run time
    with `dtoverlay -r` crashed the kernel on a Pi 5 on 2026-12-22.
    """

    def __init__(self, root: str = PWM_ROOT, *, sleep: Callable[[float], None] = time.sleep):
        self.root = Path(root)
        self.sleep = sleep

    def chip(self) -> Path:
        for chip in sorted(self.root.glob("pwmchip*")):
            if Path(os.path.realpath(chip / "device")).name == RP1_PWM0:
                return chip
        raise McuError(
            f"no PWM chip for GPIO12/13 ({RP1_PWM0}) in {self.root}: is "
            "dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4 in config.txt? "
            "(sudo setup.sh, then restart)"
        )

    def _write(self, path: Path, value: int | str) -> None:
        try:
            path.write_text(f"{value}\n")
        except PermissionError as exc:
            raise McuError(f"may not write {path}: try sudo") from exc

    def set(self, channel: int, percent: float, hz: int = LED_HZ) -> None:
        """Run CHANNEL at PERCENT duty and HZ. 0 % leaves the output low; it keeps running
        after the program ends, until set again or the Pi restarts."""
        if not 0 <= percent <= 100:
            raise McuError(f"brightness must be 0 to 100 %, not {percent}")
        if not 1 <= hz <= 1_000_000:
            raise McuError(f"frequency must be 1 Hz to 1 MHz, not {hz}")
        chip = self.chip()
        pwm = chip / f"pwm{channel}"
        if not pwm.is_dir():
            self._write(chip / "export", channel)
            # udev gives the new files to the gpio group a moment after they appear: wait
            # until they can be written, not just until they exist (seen on a Pi 5).
            for _ in range(100):
                if all(os.access(pwm / name, os.W_OK) for name in ("duty_cycle", "enable")):
                    break
                self.sleep(0.02)
            else:
                raise McuError(f"exported channel {channel} on {chip}, but {pwm} did not appear")
        period = round(1e9 / hz)
        self._write(pwm / "duty_cycle", 0)  # the duty may never exceed the period
        self._write(pwm / "period", period)
        self._write(pwm / "duty_cycle", round(period * percent / 100))
        self._write(pwm / "enable", 1)


# --- the board ----------------------------------------------------------------


def reset(gpio: Gpio) -> None:
    """Pulse the reset FET on, so NRST goes low. BOOT0 is left as it is."""
    gpio.pulse_high(RESET_LINE, RESET_PULSE_S)


def bootloader(gpio: Gpio, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """BOOT0 high, then a reset: the ROM bootloader starts. BOOT0 stays high."""
    gpio.drive(BOOT0_LINE, True)
    reset(gpio)
    sleep(BOOTLOADER_START_S)


def run(gpio: Gpio, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """BOOT0 low, then a reset: the firmware starts."""
    gpio.drive(BOOT0_LINE, False)
    reset(gpio)


def laser(gpio: Gpio, on: bool) -> None:
    """Switch the laser (GPIO21, its FET's gate) on or off. It stays so."""
    gpio.drive(LASER_LINE, on)


def stm32flash_command(image: str, port: str) -> list[str]:
    return ["stm32flash", "-b", str(BOOTLOADER_BAUD), "-w", image, "-v", "-g", FLASH_ADDRESS, port]


def flash(
    gpio: Gpio,
    image: str,
    port: str,
    *,
    execute: Callable[[list[str]], int] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Write IMAGE (.bin or .hex) through the ROM bootloader, verify it, then run it.

    If stm32flash fails the board is left in its bootloader, which drives none of the
    strobe, laser or camera lines, so the flash can simply be tried again.
    """
    if not Path(image).is_file():
        raise McuError(f"no firmware image at {image}")
    if execute is None:
        if shutil.which("stm32flash") is None:
            raise McuError("stm32flash is not installed: sudo apt install stm32flash")
        execute = subprocess.call
    check_port_free(port)
    bootloader(gpio, sleep=sleep)
    code = execute(stm32flash_command(image, port))
    if code != 0:
        print(
            f"kestrel-mcu: stm32flash failed (exit {code}). The board is still in its bootloader: "
            "try the flash again, or `kestrel-mcu run` for the firmware it had.",
            file=sys.stderr,
        )
        return code or 1
    run(gpio, sleep=sleep)
    print("kestrel-mcu: flashed, verified and started")
    return 0


# --- the UART -----------------------------------------------------------------


def holders(port: str) -> list[int]:
    """The ids of other processes that have PORT open (those this user may look at)."""
    try:
        target = os.path.realpath(port)
    except OSError:
        return []
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        if int(proc.name) == os.getpid():
            continue
        try:
            fds = list((proc / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                if os.path.realpath(fd) == target:
                    found.append(int(proc.name))
                    break
            except OSError:
                continue
    return found


def check_port_free(port: str) -> None:
    if not port.startswith("/dev/"):
        return
    if not Path(port).exists():
        raise McuError(f"no {port}: is dtparam=uart0=on in /boot/firmware/config.txt?")
    busy = holders(port)
    if busy:
        raise McuError(
            f"{port} is open in process {', '.join(map(str, busy))}. If that is the capture "
            "service: sudo systemctl stop kestrel-capture"
        )


def open_serial(port: str, baud: int, timeout: float) -> Any:
    try:
        import serial  # noqa: PLC0415
    except ImportError as exc:
        raise McuError("pyserial is missing: sudo apt install python3-serial") from exc
    kwargs = {"exclusive": True} if port.startswith("/dev/") else {}
    try:
        return serial.serial_for_url(port, baudrate=baud, timeout=timeout, **kwargs)
    except (serial.SerialException, OSError) as exc:
        raise McuError(f"could not open {port}: {exc}") from exc


def loopback(ser: Any, total: int = 65_536, chunk: int = 256) -> tuple[bool, str]:
    """Send TOTAL random bytes and check that each comes back. Needs pin 8 jumpered to pin 10."""
    ser.reset_input_buffer()
    sent = received = wrong = 0
    started = time.monotonic()
    while sent < total:
        block = os.urandom(min(chunk, total - sent))
        ser.write(block)
        ser.flush()
        echo = ser.read(len(block))
        sent += len(block)
        received += len(echo)
        wrong += sum(a != b for a, b in zip(block, echo, strict=False))
        if len(echo) < len(block):
            break
    seconds = time.monotonic() - started
    baud = getattr(ser, "baudrate", "?")
    if received == 0:
        return False, f"no echo at {baud} baud: is pin 8 (TXD) jumpered to pin 10 (RXD)?"
    if received < sent or wrong:
        return False, (
            f"FAILED at {baud} baud: sent {sent} bytes, {received} came back, {wrong} of them wrong"
        )
    return True, f"passed: {sent} random bytes echoed at {baud} baud in {seconds:.2f} s"


def hex_line(data: bytes) -> str:
    return " ".join(f"{b:02x}" for b in data)


def monitor(ser: Any, edges: Any, *, seconds: float | None = None, out: Any = sys.stdout) -> None:
    """Print UART bytes as hex and rising edges on the event line, with times since the start."""
    start_ns = time.monotonic_ns()  # the edge timestamps use the same clock

    def stamp(ns: int) -> str:
        return f"{(ns - start_ns) / 1e9:12.6f} s"

    print(
        f"kestrel-mcu: watching {ser.port} at {ser.baudrate} baud and {EVENT_LINE}; Ctrl+C stops",
        file=out,
        flush=True,
    )
    deadline = None if seconds is None else time.monotonic() + seconds
    sources = [ser.fileno(), edges.fd]
    while deadline is None or time.monotonic() < deadline:
        wait = 0.5 if deadline is None else max(0.0, min(0.5, deadline - time.monotonic()))
        ready, _, _ = select.select(sources, [], [], wait)
        now = time.monotonic_ns()
        if ser.fileno() in ready:
            data = ser.read(ser.in_waiting or 1)
            for i in range(0, len(data), 16):
                print(f"{stamp(now)}  uart    {hex_line(data[i : i + 16])}", file=out, flush=True)
        if edges.fd in ready:
            for event in edges.read_edge_events():
                print(f"{stamp(event.timestamp_ns)}  {EVENT_LINE}  rising", file=out, flush=True)


# --- the command line -----------------------------------------------------------


def main(argv: list[str] | None = None, *, gpio: Gpio | None = None, pwm: Pwm | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kestrel-mcu", description=__doc__.splitlines()[0])
    parser.add_argument("--port", default=DEFAULT_PORT, help=f"the UART (default {DEFAULT_PORT})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("reset", help="reset the STM32; BOOT0 as it is")
    sub.add_parser("bootloader", help="BOOT0 high and reset: ST's bootloader on the UART")
    sub.add_parser("run", help="BOOT0 low and reset: the firmware runs")
    p = sub.add_parser("flash", help="write, verify and start a firmware image")
    p.add_argument("image", help="the firmware, .bin or .hex")
    p = sub.add_parser("monitor", help="print UART bytes as hex and GPIO22 edges")
    p.add_argument("--baud", type=int, default=APP_BAUD)
    p.add_argument("--seconds", type=float, help="stop after this long")
    p = sub.add_parser("loopback", help="test the UART with pin 8 jumpered to pin 10, no board")
    p.add_argument("--baud", type=int, default=APP_BAUD)
    p.add_argument("--bytes", type=int, default=65_536)
    p = sub.add_parser("laser", help="switch the laser on GPIO21 on or off")
    p.add_argument("state", choices=["on", "off"])
    p = sub.add_parser("led", help="set the red (GPIO12) or green (GPIO13) LED strip")
    p.add_argument("colour", choices=list(LED_CHANNELS))
    p.add_argument("percent", type=float, help="brightness, 0 (off) to 100")
    p.add_argument("--hz", type=int, default=LED_HZ, help=f"PWM frequency (default {LED_HZ})")
    args = parser.parse_args(argv)

    try:
        if args.command == "loopback":
            check_port_free(args.port)
            with open_serial(args.port, args.baud, timeout=0.5) as ser:
                ok, message = loopback(ser, args.bytes)
            print(f"kestrel-mcu: loopback {message}")
            return 0 if ok else 1
        if args.command == "led":
            (pwm or Pwm()).set(LED_CHANNELS[args.colour], args.percent, args.hz)
            print(f"kestrel-mcu: {args.colour} strip at {args.percent:g} % ({args.hz} Hz)")
            return 0
        gpio = gpio or Gpio()
        if args.command == "reset":
            reset(gpio)
        elif args.command == "bootloader":
            bootloader(gpio)
            print("kestrel-mcu: BOOT0 high and reset: the bootloader is on the UART until `run`")
        elif args.command == "run":
            run(gpio)
        elif args.command == "laser":
            laser(gpio, args.state == "on")
            print(f"kestrel-mcu: laser {args.state}")
        elif args.command == "flash":
            return flash(gpio, args.image, args.port)
        elif args.command == "monitor":
            check_port_free(args.port)
            with (
                open_serial(args.port, args.baud, timeout=0) as ser,
                gpio.watch_rising(EVENT_LINE) as edges,
                contextlib.suppress(KeyboardInterrupt),
            ):
                monitor(ser, edges, seconds=args.seconds)
        return 0
    except McuError as exc:
        print(f"kestrel-mcu: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
