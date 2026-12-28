"""Command-line entry points: kestrel-service and kestrel-analyse."""

import argparse
import asyncio
import contextlib
import logging
import os
import sys
import time
from pathlib import Path

from kestrel.protocol import calibfile
from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.result import MPS_PER_MPH, BallLaunch, ShotResult

from . import config as analysis_config
from .pipeline import ShotRejected, analyse
from .service import load_rig, run
from .sinks.base import SinkError
from .sinks.opengolfsim import OpenGolfSimSink


def _logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _unit_environment(path: str = ".env") -> dict[str, str]:
    """The KESTREL_* settings from a .env file in the current folder and the environment.

    A real unit's key can stay in .env, which git ignores. A variable that is set in the
    environment wins over the file. An empty value counts as not set.
    """
    found = {}
    if Path(path).is_file():
        # utf-8-sig: Notepad may put a byte order mark in front of the first name.
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            name, equals, value = line.strip().partition("=")
            if equals and not name.startswith("#"):
                found[name.strip()] = value.strip().strip("\"'")
    found.update({name: value for name, value in os.environ.items() if value})
    return {name: v for name, v in found.items() if name.startswith("KESTREL_") and v}


def service_main(argv: list[str] | None = None) -> None:
    """kestrel-service: receive shots from the Pi, measure them, send them to the simulator."""
    parser = argparse.ArgumentParser(prog="kestrel-service", description=service_main.__doc__)
    parser.add_argument("--config", help="analysis config file (default config/analysis.toml)")
    parser.add_argument(
        "--calibration",
        help="calibration file (default $KESTREL_CALIBRATION, then the config)",
    )
    parser.add_argument(
        "--unit",
        metavar="HOST[:PORT]",
        help="the capture unit to connect to (default $KESTREL_UNIT, then the config)",
    )
    parser.add_argument(
        "--key",
        help="the capture unit's pairing key (default $KESTREL_UNIT_KEY, then the config)",
    )
    parser.add_argument(
        "--no-env",
        action="store_true",
        help="ignore .env and the KESTREL_* variables: for the simulated rig on this PC",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)
    _logging(args.verbose)

    cfg = analysis_config.load(args.config)
    env = {} if args.no_env else _unit_environment()
    unit = args.unit or env.get("KESTREL_UNIT")
    if unit:
        host, _, port = unit.rpartition(":") if unit.count(":") == 1 else ("", "", "")
        if host and port.isdigit():
            cfg.unit.host, cfg.unit.port = host, int(port)
        else:
            cfg.unit.host = unit
    cfg.unit.key = args.key if args.key is not None else env.get("KESTREL_UNIT_KEY", cfg.unit.key)
    path = args.calibration or env.get("KESTREL_CALIBRATION") or cfg.service.calibration_file
    rig = calibration = None
    try:
        rig = load_rig(path)
        calibration = calibfile.load(path)
    except FileNotFoundError as exc:
        if not (cfg.setup.enabled and cfg.viewer.enabled):
            sys.exit(f"kestrel-service: {exc}")
        # A new unit: the Setup page is how its first calibration is made.
        logging.getLogger("kestrel.analysis").warning(
            "no calibration file at %s: no shot can be measured until the Setup page has made one",
            path,
        )
    except ValueError as exc:
        sys.exit(f"kestrel-service: {exc}")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(cfg, rig, calibration=calibration, calibration_path=path))


def _report(result: ShotResult, bundle: ShotBundle, elapsed_ms: float) -> str:
    ball = result.ball
    putt = result.mode == "putt"
    quality = result.quality
    lines = [
        f"shot {result.shot_id} ({'putt' if putt else result.mode + ' flash'}), "
        f"analysed in {elapsed_ms:.0f} ms",
        f"  ball speed        {ball.speed_mps:7.2f} m/s  ({ball.speed_mph:.1f} mph)",
        f"  launch angle      {ball.vla_deg:+7.2f} deg",
        f"  launch direction  {ball.hla_deg:+7.2f} deg  (+ = left)",
    ]
    if putt:
        lines.append(
            f"  slowing by        {quality.metrics['roll_decel_mps2']:7.2f} m/s^2 as it rolls"
        )
    elif ball.spin_rpm is not None:
        lines.append(
            f"  spin              {ball.total_spin_rpm:7.0f} rpm, "
            f"axis {ball.spin_axis_deg:+.1f} deg  (+ = curves left)"
        )
    else:
        lines.append("  spin              not measured")
    lines.append(
        f"  {quality.metrics['positions_used']:.0f} ball positions used, "
        f"scatter {quality.metrics['fit_rms_mm']:.2f} mm"
        + ("" if quality.ok else "   DOUBTFUL")
        + (f"   flags: {', '.join(quality.flags)}" if quality.flags else "")
    )
    # A simulated bundle carries the answer. Only this report reads it, after the fact.
    truth = bundle.shot.meta.get("truth", {}).get("ball")
    if truth:
        true_ball = BallLaunch(velocity_mps=tuple(truth["velocity_mps"]))
        lines += [
            "  against the simulator's truth:",
            f"    speed {(ball.speed_mps - true_ball.speed_mps) / MPS_PER_MPH:+.2f} mph, "
            f"launch angle {ball.vla_deg - true_ball.vla_deg:+.2f} deg, "
            f"direction {ball.hla_deg - true_ball.hla_deg:+.2f} deg",
        ]
    return "\n".join(lines)


async def _send(result: ShotResult, cfg: analysis_config.AnalysisConfig) -> int:
    sink_cfg = cfg.sinks.opengolfsim
    sink = OpenGolfSimSink(sink_cfg)
    await sink.start()
    try:
        if not await sink.wait_connected(sink_cfg.connect_timeout_s + 1.0):
            print(
                f"Could not connect to OpenGolfSim at {sink_cfg.host}:{sink_cfg.port}.",
                file=sys.stderr,
            )
            return 1
        await sink.set_ready(True)
        await sink.send_shot(result)
        await asyncio.sleep(0.2)  # let the bytes leave before the connection closes
        print(f"sent to OpenGolfSim at {sink_cfg.host}:{sink_cfg.port}")
        return 0
    except SinkError as exc:
        print(f"Failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await sink.stop()


def analyse_main(argv: list[str] | None = None) -> None:
    """kestrel-analyse: measure the shot in a saved bundle (.kshot)."""
    parser = argparse.ArgumentParser(prog="kestrel-analyse", description=analyse_main.__doc__)
    parser.add_argument("bundle", help="a .kshot file")
    parser.add_argument("--config", help="analysis config file (default config/analysis.toml)")
    parser.add_argument("--calibration", help="calibration file (default from the config)")
    parser.add_argument("--send", action="store_true", help="send the result to OpenGolfSim")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    cfg = analysis_config.load(args.config)
    try:
        rig = load_rig(args.calibration or cfg.service.calibration_file)
        bundle = ShotBundle.load(args.bundle)
    except (OSError, ValueError) as exc:
        sys.exit(f"kestrel-analyse: {exc}")
    started = time.perf_counter()
    try:
        analysis = analyse(bundle, rig, cfg)
    except ShotRejected as exc:
        sys.exit(f"shot {bundle.shot.shot_id} rejected: {exc}")
    print(_report(analysis.result, bundle, (time.perf_counter() - started) * 1000))
    if args.send:
        sys.exit(asyncio.run(_send(analysis.result, cfg)))
