"""kestrel-fake-shot: send one made-up shot to the golf simulator.

Use it to check the connection and to settle the sign conventions before any
hardware exists. Angles on the command line use kestrel's own convention:

    --hla   positive = the ball starts LEFT of the target line
    --axis  positive = the ball curves LEFT (a draw for a right-hander)

Watch the shot in the simulator, on a screen where balls fly (OpenGolfSim's hitting
range; its shot data screen takes the shot but shows no flight). If it starts or
curves the wrong way, flip hla_positive or spin_axis_positive under
[sinks.opengolfsim] in config/analysis.toml. Both were confirmed for OpenGolfSim on
2026-12-13.

--sink gspro sends to GSPro (Open Connect v1, port 921) instead; its settings are
under [sinks.gspro].
"""

import argparse
import asyncio
import logging
import sys
import uuid

from kestrel.analysis import config as analysis_config
from kestrel.analysis.sinks import gspro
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
    parser.add_argument(
        "--sink", default="opengolfsim", choices=["opengolfsim", "gspro"], help="where to send it"
    )
    parser.add_argument("--config", help="analysis config file (default config/analysis.toml)")
    parser.add_argument("--host", help="override the simulator host")
    parser.add_argument("--port", type=int, help="override the simulator port")
    parser.add_argument(
        "--wait", type=float, default=3.0, help="seconds to wait for the simulator's result"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


async def run(args: argparse.Namespace) -> int:
    sinks = analysis_config.load(args.config).sinks
    to_gspro = args.sink == "gspro"
    cfg = sinks.gspro if to_gspro else sinks.opengolfsim
    name = "GSPro" if to_gspro else "OpenGolfSim"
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

    got_reply = asyncio.Event()
    replies: list[dict] = []

    def on_reply(data: dict) -> None:
        if to_gspro and "Player" in data:
            return  # player information, not the answer to the shot
        replies.append(data)
        got_reply.set()

    if to_gspro:
        sink = gspro.GSProSink(cfg, on_response=on_reply)
    else:
        sink = OpenGolfSimSink(cfg, on_result=on_reply)
    await sink.start()
    try:
        if not await sink.wait_connected(cfg.connect_timeout_s + 1.0):
            stand_in = "gspro-server" if to_gspro else "ogs-server"
            print(
                f"Could not connect to {name} at {cfg.host}:{cfg.port}. Start it "
                f"(or `kestrel-sim {stand_in}`) and try again.",
                file=sys.stderr,
            )
            return 1
        await sink.set_ready(True)
        await sink.send_shot(result)

        if to_gspro:
            sent = gspro.shot_message(result, cfg, sink.shot_number)["BallData"]
            sent_hla, sent_axis = f"HLA {sent['HLA']:+.2f}", f"SpinAxis {sent['SpinAxis']:+.2f}"
        else:
            sent = shot_message(result, cfg)["shot"]
            sent_hla = f"horizontalLaunchAngle {sent['horizontalLaunchAngle']:+.2f}"
            sent_axis = f"spinAxis {sent['spinAxis']:+.2f}"
        print(f"Sent to {name} at {cfg.host}:{cfg.port}:")
        print(f"  ball speed       {ball.speed_mps:.1f} m/s ({ball.speed_mph:.1f} mph)")
        print(f"  launch angle     {ball.vla_deg:+.1f} deg")
        print(
            f"  launch direction {ball.hla_deg:+.1f} deg = {_side(ball.hla_deg)}"
            f"   (sent {sent_hla})"
        )
        print(f"  spin             {ball.total_spin_rpm:.0f} rpm")
        print(
            f"  spin axis        {ball.spin_axis_deg:+.1f} deg = curves {_side(ball.spin_axis_deg)}"
            f"   (sent {sent_axis})"
        )
        if not to_gspro:
            if sink.acknowledged:
                print("OpenGolfSim took the shot (it repeated it back).")
            else:
                print("OpenGolfSim did NOT acknowledge the shot; it may not have been taken.")
        try:
            await asyncio.wait_for(got_reply.wait(), args.wait)
            if to_gspro:
                print(f"GSPro answered: {replies[-1].get('Code')} {replies[-1].get('Message')}")
            else:
                print(f"Simulator result: {replies[-1].get('result')}")
        except TimeoutError:
            what = "answer" if to_gspro else "result message"
            print(f"No {what} from {name} within {args.wait:.0f} s.")
        if sink.club is not None:
            print(f"Club selected in the simulator: {sink.club.name} ({sink.club.id})")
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
