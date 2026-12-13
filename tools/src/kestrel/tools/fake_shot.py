"""kestrel-fake-shot: send one made-up shot to the golf simulator.

Use it to check the connection and to settle the sign conventions before any
hardware exists. Angles on the command line use kestrel's own convention:

    --hla   positive = the ball starts LEFT of the target line
    --axis  positive = the ball curves LEFT (a draw for a right-hander)

Watch the shot in the simulator. If it starts or curves the wrong way, flip
hla_positive or spin_axis_positive under [sinks.opengolfsim] in config/analysis.toml.
"""

import argparse
import asyncio
import logging
import sys
import uuid

from kestrel.analysis import config as analysis_config
from kestrel.analysis.sinks.base import SinkError
from kestrel.analysis.sinks.opengolfsim import OpenGolfSimSink, shot_message
from kestrel.protocol.result import MPS_PER_MPH, BallLaunch, ShotResult


def _side(value: float) -> str:
    return "left" if value > 0 else "right" if value < 0 else "straight"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kestrel-fake-shot",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    speed = parser.add_mutually_exclusive_group()
    speed.add_argument("--speed", type=float, help="ball speed in m/s (default 70)")
    speed.add_argument("--mph", type=float, help="ball speed in mph")
    parser.add_argument("--vla", type=float, default=12.0, help="launch angle, degrees")
    parser.add_argument("--hla", type=float, default=0.0, help="launch direction, degrees")
    parser.add_argument("--spin", type=float, default=2800.0, help="total spin, rpm")
    parser.add_argument("--axis", type=float, default=0.0, help="spin axis tilt, degrees")
    parser.add_argument("--config", help="analysis config file (default config/analysis.toml)")
    parser.add_argument("--host", help="override the simulator host")
    parser.add_argument("--port", type=int, help="override the simulator port")
    parser.add_argument(
        "--wait", type=float, default=3.0, help="seconds to wait for the simulator's result"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


async def run(args: argparse.Namespace) -> int:
    cfg = analysis_config.load(args.config).sinks.opengolfsim
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port

    speed = args.mph * MPS_PER_MPH if args.mph is not None else (args.speed or 70.0)
    ball = BallLaunch.from_angles(
        speed_mps=speed,
        vla_deg=args.vla,
        hla_deg=args.hla,
        total_spin_rpm=args.spin,
        spin_axis_deg=args.axis,
    )
    result = ShotResult(shot_id=f"fake-{uuid.uuid4().hex[:8]}", ball=ball)

    got_result = asyncio.Event()
    results: list[dict] = []

    def on_result(data: dict) -> None:
        results.append(data)
        got_result.set()

    sink = OpenGolfSimSink(cfg, on_result=on_result)
    await sink.start()
    try:
        if not await sink.wait_connected(cfg.connect_timeout_s + 1.0):
            print(
                f"Could not connect to OpenGolfSim at {cfg.host}:{cfg.port}. Start the app "
                "(or `kestrel-sim ogs-server`) and try again.",
                file=sys.stderr,
            )
            return 1
        await sink.set_ready(True)
        await sink.send_shot(result)

        sent = shot_message(result, cfg)["shot"]
        print(f"Sent to OpenGolfSim at {cfg.host}:{cfg.port}:")
        print(f"  ball speed       {ball.speed_mps:.1f} m/s ({ball.speed_mph:.1f} mph)")
        print(f"  launch angle     {ball.vla_deg:+.1f} deg")
        print(
            f"  launch direction {ball.hla_deg:+.1f} deg = {_side(ball.hla_deg)}"
            f"   (sent horizontalLaunchAngle {sent['horizontalLaunchAngle']:+.2f})"
        )
        print(f"  spin             {ball.total_spin_rpm:.0f} rpm")
        print(
            f"  spin axis        {ball.spin_axis_deg:+.1f} deg = curves {_side(ball.spin_axis_deg)}"
            f"   (sent spinAxis {sent['spinAxis']:+.2f})"
        )
        if sink.club is not None:
            print(f"  club selected in the simulator: {sink.club.name} ({sink.club.id})")

        try:
            await asyncio.wait_for(got_result.wait(), args.wait)
            print(f"Simulator result: {results[-1].get('result')}")
        except TimeoutError:
            print(f"No result message from the simulator within {args.wait:.0f} s.")
        return 0
    except SinkError as exc:
        print(f"Failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await sink.stop()


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
