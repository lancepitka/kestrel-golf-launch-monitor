"""kestrel-capture: run the capture daemon.

With the simulated backend it needs no hardware: simulated cameras deliver frames at
the real rate, a simulated control board answers the serial protocol, and a scripted
session puts balls on the mat and strikes them.
"""

import argparse
import asyncio
import contextlib
import logging
import sys

from kestrel.protocol import calibfile
from kestrel.protocol.config import ConfigError

from . import config, launcher, record
from .daemon import CaptureDaemon, HardwareMismatch
from .interfaces import Hardware
from .lights import open_lights
from .link import check_link

log = logging.getLogger("kestrel.capture")


def open_hardware(
    cfg: config.CaptureConfig,
    args: argparse.Namespace,
    calibration: calibfile.Calibration | None,
    recording: record.Recording | None = None,
) -> Hardware:
    backend = cfg.hardware.backend
    if backend == "replay":
        from .backends import replay

        return replay.open_hardware(cfg, recording)
    if backend == "sim":
        try:
            from kestrel.sim import backend as sim_backend
            from kestrel.sim import config as sim_config
            from kestrel.sim.world import RealClock
        except ImportError as exc:
            raise SystemExit(
                f"kestrel-capture: the simulated backend needs the kestrel-sim package ({exc}). "
                "Install the whole workspace with `uv sync`."
            ) from exc
        sim_cfg = sim_config.load(args.sim_config)
        if args.session:
            sim_cfg.session.kind = args.session
        if args.shots is not None:
            sim_cfg.session.shots = args.shots
        return sim_backend.open_hardware(sim_cfg, clock=RealClock(args.speed))
    if backend == "galaxy":
        from .backends import galaxy

        try:
            if calibration is None:  # a new unit: whichever two cameras are connected
                specs = galaxy.specs_without_calibration(cfg)
                return galaxy.open_hardware(cfg, specs, full_frame=True)
            return galaxy.open_hardware(
                cfg,
                galaxy.specs_from_calibration(calibration),
                full_frame=cfg.hardware.controller_port == galaxy.NO_BOARD,
            )
        except galaxy.CameraError as exc:
            raise SystemExit(f"kestrel-capture: {exc}") from exc
    raise SystemExit(f"kestrel-capture: unknown hardware backend '{backend}'")


async def _run(daemon: CaptureDaemon, duration: float | None, report_s: float) -> None:
    async def report() -> None:
        while True:
            await asyncio.sleep(report_s)
            s = daemon.stats()
            log.info(
                "%.0f fps, frames %s, dropped %s, missed triggers %s, "
                "most behind %d frames, %d shots",
                daemon.fps,
                s["frames"],
                s["dropped"],
                s["missed_triggers"],
                s["max_lag_frames"],
                s["shots"],
            )

    async def stop_when_played(player) -> None:
        while not player.finished:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # let the last frames be processed and the shot sent
        daemon.stop()

    reporter = asyncio.create_task(report())
    player = getattr(daemon.hardware, "player", None)
    if player is not None:
        played = asyncio.create_task(stop_when_played(player))
        reporter.add_done_callback(lambda _: played.cancel())
    if duration is not None:
        asyncio.get_running_loop().call_later(duration, daemon.stop)
    try:
        await daemon.run()
    finally:
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kestrel-capture", description=__doc__)
    parser.add_argument("--config", help="capture settings (default config/capture.toml)")
    parser.add_argument("--backend", choices=["sim", "galaxy", "replay"], help="hardware to use")
    parser.add_argument(
        "--recording", help="play this raw recording back instead of using hardware"
    )
    parser.add_argument(
        "--record", action="store_true", help="keep the raw frames around each shot"
    )
    parser.add_argument(
        "--no-board",
        action="store_true",
        help="real cameras without a control board: for focusing and aiming, no shots",
    )
    parser.add_argument("--calibration", help="the unit's calibration file")
    parser.add_argument("--listen", help='address the PC connects to: "0.0.0.0" for every network')
    parser.add_argument("--port", type=int, help="port the PC connects to (0: any free one)")
    parser.add_argument("--mode", choices=["double", "single", "putt"], help="mode to start in")
    parser.add_argument("--duration", type=float, help="stop after this many seconds and report")
    parser.add_argument("--report", type=float, default=10.0, help="seconds between counter lines")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sim = parser.add_argument_group("simulated backend")
    sim.add_argument("--sim-config", help="simulator settings (default config/sim.toml)")
    sim.add_argument(
        "--session", choices=["range", "idle", "empty"], help="what happens on the mat"
    )
    sim.add_argument("--shots", type=int, help="stop striking balls after this many")
    sim.add_argument(
        "--speed", type=float, default=1.0, help="simulated clock speed (1 = real time)"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        cfg = config.load(args.config)
    except ConfigError as exc:
        raise SystemExit(f"kestrel-capture: {exc}") from exc
    if args.backend:
        cfg.hardware.backend = args.backend
    if args.no_board:
        cfg.hardware.backend, cfg.hardware.controller_port = "galaxy", "none"
    if args.recording:
        cfg.hardware.backend = "replay"
    if args.record:
        cfg.record.enabled = True
    if args.calibration:
        cfg.hardware.calibration_file = args.calibration
    if args.listen:
        cfg.link.listen = args.listen
    if args.port is not None:
        cfg.link.port = args.port
    try:
        check_link(cfg.link)
    except ValueError as exc:
        raise SystemExit(f"kestrel-capture: {exc}") from exc
    if args.mode:
        cfg.modes.default = args.mode
    recording = None
    if cfg.hardware.backend == "replay":
        from .backends import replay

        folder = args.recording or cfg.replay.recording
        if not folder:
            raise SystemExit(
                "kestrel-capture: the replay backend needs --recording <folder>, "
                "or replay.recording in the settings"
            )
        try:
            recording = record.load(folder)
        except record.RecordingError as exc:
            raise SystemExit(f"kestrel-capture: {exc}") from exc
        calibration = replay.prepare(cfg, recording)
    try:
        if recording is None:
            calibration = calibfile.load(cfg.hardware.calibration_file)
    except FileNotFoundError:
        # A new unit. The daemon waits for the Setup page on the PC to make a
        # calibration and send it; it is stored at this path.
        calibration = None
        log.warning(
            "no calibration file at %s: starting without one. Make it with the Setup page "
            "on the PC. (For the simulated rig, `kestrel-sim calibration --out "
            "config/calibration.json` writes a perfect one.)",
            cfg.hardware.calibration_file,
        )
    except calibfile.CalibrationError as exc:
        raise SystemExit(f"kestrel-capture: {cfg.hardware.calibration_file}: {exc}") from exc

    hardware = open_hardware(cfg, args, calibration, recording)
    log.info("hardware: %s", hardware.description or cfg.hardware.backend)
    try:
        lights = open_lights(cfg.lights)
    except ValueError as exc:
        hardware.close()
        raise SystemExit(f"kestrel-capture: {exc}") from exc
    try:
        daemon = CaptureDaemon(cfg, hardware, calibration, lights=lights)
    except HardwareMismatch as exc:
        lights.close()
        hardware.close()
        raise SystemExit(f"kestrel-capture: {exc}") from exc
    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_run(daemon, args.duration, args.report))
    finally:
        lights.close()
        hardware.close()

    s = daemon.stats()
    lost = sum(s["dropped"]) + sum(s["missed_triggers"])
    print(
        f"frames {s['frames'][0]} + {s['frames'][1]}, lost {lost}, "
        f"most behind {s['max_lag_frames']} frames, shots {s['shots']} "
        f"({s['shots_sent']} sent), false alarms {s['false_alarms']}, "
        f"trigger restarts {s['resyncs']}"
    )
    if daemon.restart_requested:
        sys.exit(launcher.RESTART_CODE)  # a release was installed: the launcher starts it
    if args.duration is not None and lost:
        sys.exit(1)  # a timed run is a soak test: any lost frame fails it


if __name__ == "__main__":
    main()
