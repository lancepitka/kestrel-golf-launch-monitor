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


def _gspro_server(args: argparse.Namespace) -> None:
    from .gspro_server import serve_forever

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
    putt = args.mode == "putt"
    default_speed = 2.0 if putt else 70.0
    speed = args.mph * MPS_PER_MPH if args.mph is not None else (args.speed or default_speed)
    if putt:
        launch = BallLaunch.from_angles(speed_mps=speed, vla_deg=0.0, hla_deg=args.hla)
    else:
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
        roll_decel_mps2=cfg.putt.roll_decel_mps2 if putt else None,
    )
    if args.club:
        from .club import club_for

        shot = shot.with_club(club_for(cfg.club, speed, putt=putt, face_deg=args.hla))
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
            serials=[cam.serial for cam in sim.truth.cameras],
            calibration_id=sim.truth.calibration_id,
            listen=args.listen,
            port=args.port,
            key=args.key,
        )
        await pi.start()
        print(f"waiting on {args.listen}:{pi.port} for kestrel-service to connect")
        hello = await pi.connect(args.wait)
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
    except TimeoutError as exc:
        raise SystemExit(
            f"kestrel-sim send: kestrel-service did not connect within {args.wait:.0f} s. "
            f"Is it running, and looking for the unit at {args.listen}:{args.port}?"
        ) from exc
    except OSError as exc:
        raise SystemExit(
            f"kestrel-sim send: cannot listen on {args.listen}:{args.port} ({exc}). "
            "Is kestrel-capture running there already?"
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
    path = calibfile.save(
        stereo.to_calibration(created=date.today().isoformat(), notes=notes), args.out
    )
    for cam in stereo.cameras:
        print(f"{cam.serial}: strip OffsetY {cam.strip_offset_y}, centre {cam.centre.round(1)} mm")
    print(f"wrote {path}")


def _calibration_session(args: argparse.Namespace) -> None:
    from kestrel.calibration import config as calibrate_config

    from . import config
    from .board import write_session
    from .bundles import SimRig

    cfg = config.load(args.config)
    board_cfg = calibrate_config.load(args.calibrate_config).board
    print(f"rendering {args.views or cfg.board_views.views} views of the board, both cameras ...")
    session = write_session(
        SimRig.build(cfg),
        board_cfg,
        args.out,
        views=args.views,
        seed=args.seed,
        room_offset_mm=(args.room_offset[0], args.room_offset[1]),
        room_yaw_deg=args.room_yaw,
    )
    print(f"wrote {session.folder}. Solve it with: kestrel-calibrate solve {session.folder}")


def _still(args: argparse.Namespace) -> None:
    from pathlib import Path

    from kestrel.calibration.session import write_image

    from . import config
    from .bundles import SimRig
    from .still import render_still

    balls = [(args.at[k], args.at[k + 1]) for k in range(0, len(args.at), 2)] or [(0.0, 0.0)]
    sim = SimRig.build(config.load(args.config))
    for name, placed in (("mat", []), ("ball", balls)):  # the empty mat first, then the balls
        for camera, strip in enumerate(render_still(sim, placed, seed=args.seed)):
            path = Path(args.out) / f"{name}_cam{camera}.png"
            write_image(path, strip)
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

    gspro = sub.add_parser(
        "gspro-server",
        help="run a stand-in for GSPro's Open Connect listener and print what it receives",
    )
    gspro.add_argument("--host", default="127.0.0.1")
    gspro.add_argument("--port", type=int, default=921)
    gspro.set_defaults(func=_gspro_server)

    def shot_options(command: argparse.ArgumentParser) -> None:
        speed = command.add_mutually_exclusive_group()
        speed.add_argument(
            "--speed", type=float, help="ball speed in m/s (default 70; 2 for a putt)"
        )
        speed.add_argument("--mph", type=float, help="ball speed in mph")
        command.add_argument("--vla", type=float, default=12.0, help="launch angle, degrees")
        command.add_argument("--hla", type=float, default=0.0, help="launch direction, + = left")
        command.add_argument("--spin", type=float, default=2800.0, help="total spin, rpm")
        command.add_argument("--axis", type=float, default=0.0, help="spin axis, + = curves left")
        command.add_argument(
            "--mode",
            default="double",
            choices=["double", "single", "putt"],
            help="flash mode; putt = a ball rolling on the mat (--vla, --spin, --axis ignored)",
        )
        command.add_argument("--pattern", help="ball marker pattern (default from the config)")
        command.add_argument(
            "--club", action="store_true", help="draw a club head arriving and following through"
        )
        command.add_argument("--drag", type=float, default=0.25, help="drag coefficient, 0 = none")
        command.add_argument("--seed", type=int, default=1)
        command.add_argument("--config", help="simulator config (default config/sim.toml)")

    shot = sub.add_parser("shot", help="render one shot and write it as a shot bundle (.kshot)")
    shot_options(shot)
    shot.add_argument("--out", required=True, help="output .kshot file")
    shot.set_defaults(func=_shot)

    send = sub.add_parser(
        "send",
        help="render shots and send them to the analysis service, as the Pi would "
        "(it listens like the Pi, and the service connects to it)",
    )
    shot_options(send)
    send.add_argument(
        "--listen", default="127.0.0.1", help="address kestrel-service connects to, as the Pi's"
    )
    send.add_argument("--port", type=int, default=5378)
    send.add_argument(
        "--key", default="", help="pairing key ([unit] key in the service's settings)"
    )
    send.add_argument(
        "--wait", type=float, default=30.0, help="seconds to wait for kestrel-service to connect"
    )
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

    views = sub.add_parser(
        "calibration-session",
        help="render the calibration board captures of the simulated unit, for kestrel-calibrate",
    )
    views.add_argument("--out", required=True, help="folder to write")
    views.add_argument("--views", type=int, help="tilted views (default from the config)")
    views.add_argument("--seed", type=int, default=0)
    views.add_argument(
        "--room-offset",
        type=float,
        nargs=2,
        default=(0.0, 0.0),
        metavar=("X", "Y"),
        help="how far off the laser cross the board is laid on the mat, mm",
    )
    views.add_argument("--room-yaw", type=float, default=0.0, help="and how far off line, degrees")
    views.add_argument("--config", help="simulator config (default config/sim.toml)")
    views.add_argument("--calibrate-config", help="board settings (default config/calibrate.toml)")
    views.set_defaults(func=_calibration_session)

    still = sub.add_parser(
        "still", help="render balls lying still on the mat, for kestrel-check-ball"
    )
    still.add_argument(
        "--at",
        type=float,
        nargs="+",
        default=[],
        metavar="MM",
        help="x y of each ball from the rest point, e.g. --at 0 0 200 50 (default: one at 0 0)",
    )
    still.add_argument(
        "--out", required=True, help="folder for ball_cam0/1.png and the empty mat_cam0/1.png"
    )
    still.add_argument("--seed", type=int, default=0)
    still.add_argument("--config", help="simulator config (default config/sim.toml)")
    still.set_defaults(func=_still)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args.func(args)


if __name__ == "__main__":
    main()
