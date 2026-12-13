"""kestrel-sweep: how accurate is the analysis on simulated shots?

Renders shots across a range of speeds, launch angles and directions, runs each
through the analysis, and compares the result with the simulator's ground truth.
The targets are the initial ones from project notes 10.12: ball speed within
0.5 mph, launch angle and direction within 0.5 degrees.

By default the analysis is given the simulator's exact geometry, so the numbers show
the analysis alone. --nominal gives it the design geometry instead, which shows what
an uncalibrated unit would do.
"""

import argparse
import itertools
import time
from dataclasses import dataclass

import numpy as np

from kestrel.analysis import config as analysis_config
from kestrel.analysis.pipeline import ShotRejected, analyse
from kestrel.protocol.result import MPS_PER_MPH, BallLaunch
from kestrel.sim import config as sim_config
from kestrel.sim.bundles import SimRig, make_bundle
from kestrel.sim.shot import ShotTruth, random_orientation

SPEED_TARGET_MPH = 0.5
ANGLE_TARGET_DEG = 0.5


@dataclass
class Row:
    speed_mps: float
    vla_deg: float
    hla_deg: float
    mode: str
    speed_err_mph: float = float("nan")
    vla_err_deg: float = float("nan")
    hla_err_deg: float = float("nan")
    positions: int = 0
    rms_mm: float = float("nan")
    ms: float = float("nan")
    rejected: str = ""


def run_sweep(
    sim: SimRig,
    rig,
    cfg: analysis_config.AnalysisConfig,
    speeds,
    vlas,
    hlas,
    *,
    mode: str = "auto",
    single_below_mps: float = 36.0,
    repeats: int = 1,
    seed: int = 0,
    drag_cd: float = 0.25,
) -> list[Row]:
    rows = []
    period_s = sim.cfg.timing.period_us * 1e-6
    for index, (speed, vla, hla, _) in enumerate(
        itertools.product(speeds, vlas, hlas, range(repeats))
    ):
        rng = np.random.default_rng(seed + index)
        launch = BallLaunch.from_angles(
            speed_mps=speed,
            vla_deg=vla,
            hla_deg=hla,
            total_spin_rpm=float(rng.uniform(1500, 8000)),
            spin_axis_deg=float(rng.uniform(-20, 20)),
        )
        shot = ShotTruth(
            launch=launch,
            impact_time_s=float(rng.uniform(0, period_s)),
            orientation=random_orientation(rng),
            drag_cd=drag_cd,
        )
        # "auto" does what the service will do from the club in play: one flash per
        # frame for slow shots, where two images of the ball would overlap.
        shot_mode = mode
        if mode == "auto":
            shot_mode = "single" if speed < single_below_mps else "double"
        bundle = make_bundle(
            sim, shot, mode=shot_mode, seed=seed + index, shot_id=f"sweep-{index}"
        )
        row = Row(speed, vla, hla, shot_mode)
        start = time.perf_counter()
        try:
            analysis = analyse(bundle, rig, cfg)
        except ShotRejected as exc:
            row.rejected = str(exc)
        else:
            ball = analysis.result.ball
            row.speed_err_mph = (ball.speed_mps - launch.speed_mps) / MPS_PER_MPH
            row.vla_err_deg = ball.vla_deg - launch.vla_deg
            row.hla_err_deg = ball.hla_deg - launch.hla_deg
            row.positions = int(analysis.fit.used.sum())
            row.rms_mm = analysis.fit.rms_mm
        row.ms = (time.perf_counter() - start) * 1000
        rows.append(row)
    return rows


def report(rows: list[Row]) -> str:
    lines = [
        " speed    VLA    HLA  mode    | speed err   VLA err   HLA err | pts  rms mm    ms",
        " m/s      deg    deg          |    mph        deg       deg   |",
    ]
    for r in rows:
        head = f"{r.speed_mps:5.1f}  {r.vla_deg:5.1f}  {r.hla_deg:+5.1f}  {r.mode:<7} |"
        if r.rejected:
            lines.append(f"{head} REJECTED: {r.rejected}")
            continue
        worst = (
            abs(r.speed_err_mph) > SPEED_TARGET_MPH
            or abs(r.vla_err_deg) > ANGLE_TARGET_DEG
            or abs(r.hla_err_deg) > ANGLE_TARGET_DEG
        )
        lines.append(
            f"{head}  {r.speed_err_mph:+7.3f}   {r.vla_err_deg:+7.3f}   {r.hla_err_deg:+7.3f} |"
            f" {r.positions:3d}  {r.rms_mm:6.2f} {r.ms:5.0f}{'   <-- over target' if worst else ''}"
        )
    solved = [r for r in rows if not r.rejected]
    if solved:
        errs = np.array([[r.speed_err_mph, r.vla_err_deg, r.hla_err_deg] for r in solved])
        within = (
            (np.abs(errs[:, 0]) <= SPEED_TARGET_MPH)
            & (np.abs(errs[:, 1]) <= ANGLE_TARGET_DEG)
            & (np.abs(errs[:, 2]) <= ANGLE_TARGET_DEG)
        )
        lines += [
            "",
            f"{len(solved)} of {len(rows)} shots solved; {int(within.sum())} within all targets "
            f"(speed {SPEED_TARGET_MPH} mph, angles {ANGLE_TARGET_DEG} deg).",
            f"          speed mph   VLA deg   HLA deg",
            f"mean      {errs[:, 0].mean():+8.3f}  {errs[:, 1].mean():+8.3f}  {errs[:, 2].mean():+8.3f}",
            f"std       {errs[:, 0].std():8.3f}  {errs[:, 1].std():8.3f}  {errs[:, 2].std():8.3f}",
            f"worst     {np.abs(errs[:, 0]).max():8.3f}  {np.abs(errs[:, 1]).max():8.3f}  "
            f"{np.abs(errs[:, 2]).max():8.3f}",
            f"analysis time: median {np.median([r.ms for r in solved]):.0f} ms per shot",
        ]
    return "\n".join(lines)


def _floats(text: str) -> list[float]:
    return [float(part) for part in text.split(",")]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="kestrel-sweep", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--speeds", type=_floats, default=[10, 25, 40, 55, 70, 80], help="m/s, comma-separated"
    )
    parser.add_argument("--vlas", type=_floats, default=[8, 16, 28], help="degrees")
    parser.add_argument("--hlas", type=_floats, default=[-6, 0, 6], help="degrees, + = left")
    parser.add_argument("--mode", default="auto", choices=["auto", "double", "single"])
    parser.add_argument(
        "--single-below", type=float, default=36.0, metavar="MPS",
        help="in auto mode, use one flash per frame below this ball speed (default 36 m/s)",
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--nominal", action="store_true", help="analyse with the design geometry")
    parser.add_argument("--sim-config", help="simulator config (default config/sim.toml)")
    parser.add_argument("--config", help="analysis config (default config/analysis.toml)")
    args = parser.parse_args(argv)

    sim = SimRig.build(sim_config.load(args.sim_config))
    rig = sim.nominal if args.nominal else sim.truth
    rows = run_sweep(
        sim,
        rig,
        analysis_config.load(args.config),
        args.speeds,
        args.vlas,
        args.hlas,
        mode=args.mode,
        single_below_mps=args.single_below,
        repeats=args.repeats,
        seed=args.seed,
    )
    print(report(rows))


if __name__ == "__main__":
    main()
