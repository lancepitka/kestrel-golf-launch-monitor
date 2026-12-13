"""kestrel-sim: command-line entry point for the simulated rig."""

import argparse
import asyncio
import contextlib
import logging
from datetime import date


def _ogs_server(args: argparse.Namespace) -> None:
    from .ogs_server import serve_forever

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve_forever(args.host, args.port))


def _render(args: argparse.Namespace, seed: int):
    """One rendered shot from the command-line options. Returns (sim rig, bundle)."""
    import numpy as np

    from kestrel.protocol.result import MPS_PER_MPH, BallLaunch

    from . import config
    from .bundles import SimRig, make_bundle
    from .shot import ShotTruth, random_orientation

    cfg = config.load(args.config)
    if args.pattern:
        cfg.pattern = args.pattern
    sim = SimRig.build(cfg)
    rng = np.random.default_rng(seed)
    speed = args.mph * MPS_PER_MPH if args.mph is not None else (args.speed or 70.0)
    launch = BallLaunch.from_angles(
        speed_mps=speed,
        vla_deg=args.vla,
        hla_deg=args.hla,
        total_spin_rpm=args.spin,
        spin_axis_deg=args.axis,
    )
    period_s = cfg.timing.period_us * 1e-6
    shot = ShotTruth(
        launch=launch,
        # Impact at a random point within a frame period, as it will be in practice.
        impact_time_s=float(rng.uniform(0, period_s)),
        orientation=random_orientation(rng),
        drag_cd=args.drag,
    )
    return sim, make_bundle(sim, shot, mode=args.mode, shot_id=f"sim-{seed}", seed=seed)


def _shot(args: argparse.Namespace) -> None:
    _, bundle = _render(args, args.seed)
    path = bundle.save(args.out)
    crops = sum(len(f.crops) for cam in bundle.shot.cameras for f in cam.frames)
    print(
        f"wrote {path}: {crops} crops, {len(bundle.payload) / 1024:.0f} kB of pixels, "
        f"calibration '{bundle.shot.calibration_id}'"
    )


def _send(args: argparse.Namespace) -> None:
    from .fake_pi import FakePi

    async def go() -> None:
        sim, bundle = _render(args, args.seed)
        pi = FakePi(
            args.host,
            args.port,
            serials=[cam.serial for cam in sim.truth.cameras],
            calibration_id=sim.truth.calibration_id,
        )
        hello = await pi.connect()
        print(f"connected to the analysis service (calibration '{hello.calibration_id}')")
        await pi.send_status(ready=True, mode=args.mode)
        for index in range(args.count):
            if index:
                await asyncio.sleep(args.interval)
                _, bundle = _render(args, args.seed + index)
            await pi.send_shot(bundle)
            print(f"sent shot {bundle.shot.shot_id} ({len(bundle.payload) / 1024:.0f} kB)")
        await asyncio.sleep(args.linger)  # stay connected while the service works
        await pi.close()

    try:
        asyncio.run(go())
    except OSError as exc:
        raise SystemExit(
            f"kestrel-sim send: could not reach the analysis service at "
            f"{args.host}:{args.port} ({exc}). Is kestrel-service running?"
        ) from exc


def _calibration(args: argparse.Namespace) -> None:
    from kestrel.protocol import calibfile

    from . import config, rig

    cfg = config.load(args.config)
    if args.nominal:
        stereo = rig.nominal_rig(cfg.rig)
        notes = "Simulator: nominal design geometry, no mounting or lens errors."
    else:
        stereo = rig.true_rig(cfg.rig, cfg.rig_errors)
        notes = "Simulator ground truth: the exact geometry the renderer uses."
    path = calibfile.save(stereo.to_calibration(created=date.today().isoformat(), notes=notes), args.out)
    for cam in stereo.cameras:
        print(f"{cam.serial}: strip OffsetY {cam.strip_offset_y}, centre {cam.centre.round(1)} mm")
    print(f"wrote {path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kestrel-sim", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    ogs = sub.add_parser(
        "ogs-server",
        help="run a stand-in for OpenGolfSim's Developer API and print what it receives",
    )
    ogs.add_argument("--host", default="127.0.0.1")
    ogs.add_argument("--port", type=int, default=3111)
    ogs.set_defaults(func=_ogs_server)

    def shot_options(command: argparse.ArgumentParser) -> None:
        speed = command.add_mutually_exclusive_group()
        speed.add_argument("--speed", type=float, help="ball speed in m/s (default 70)")
        speed.add_argument("--mph", type=float, help="ball speed in mph")
        command.add_argument("--vla", type=float, default=12.0, help="launch angle, degrees")
        command.add_argument("--hla", type=float, default=0.0, help="launch direction, + = left")
        command.add_argument("--spin", type=float, default=2800.0, help="total spin, rpm")
        command.add_argument("--axis", type=float, default=0.0, help="spin axis, + = curves left")
        command.add_argument("--mode", default="double", choices=["double", "single"])
        command.add_argument("--pattern", help="ball marker pattern (default from the config)")
        command.add_argument("--drag", type=float, default=0.25, help="drag coefficient, 0 = none")
        command.add_argument("--seed", type=int, default=1)
        command.add_argument("--config", help="simulator config (default config/sim.toml)")

    shot = sub.add_parser("shot", help="render one shot and write it as a shot bundle (.kshot)")
    shot_options(shot)
    shot.add_argument("--out", required=True, help="output .kshot file")
    shot.set_defaults(func=_shot)

    send = sub.add_parser(
        "send", help="render shots and send them to the analysis service, as the Pi would"
    )
    shot_options(send)
    send.add_argument("--host", default="127.0.0.1", help="where kestrel-service is running")
    send.add_argument("--port", type=int, default=5378)
    send.add_argument("--count", type=int, default=1, help="number of shots (seed goes up by one)")
    send.add_argument("--interval", type=float, default=3.0, help="seconds between shots")
    send.add_argument(
        "--linger", type=float, default=2.0, help="seconds to stay connected after the last shot"
    )
    send.set_defaults(func=_send)

    cal = sub.add_parser("calibration", help="write the simulated rig's calibration file")
    cal.add_argument("--nominal", action="store_true", help="design geometry instead of truth")
    cal.add_argument("--config", help="simulator config (default config/sim.toml)")
    cal.add_argument("--out", required=True, help="output .json file")
    cal.set_defaults(func=_calibration)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args.func(args)


if __name__ == "__main__":
    main()
