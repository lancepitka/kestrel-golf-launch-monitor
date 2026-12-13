"""Builds the shot bundle the capture daemon would send for a simulated shot.

This skips the capture daemon: frames are rendered only where the ball is (and, for a
shot with a club, where the club comes in), and cut into crops the way the daemon
will cut them. The ground truth goes in the bundle's
meta["truth"], for tests and the viewer; the analysis does not read it.
"""

import math
from dataclasses import dataclass

import numpy as np

from kestrel.calibration.model import StereoRig
from kestrel.capture.config import ClubCropConfig
from kestrel.capture.shot import ClubLook, add_club_crops, club_rect, look_for_club
from kestrel.protocol.bundle import BundleBuilder, ShotBundle
from kestrel.protocol.messages import CROP_BACKGROUND, CROP_BALL, MODE_DOUBLE, MODE_PUTT

from . import rig as rig_module
from .config import SimConfig
from .patterns import Pattern, make_pattern
from .render import Rect, Renderer, intersect
from .shot import BALL_RADIUS_MM, ShotTruth


@dataclass
class SimRig:
    """Everything fixed about the simulated unit: built once, reused for many shots."""

    cfg: SimConfig
    truth: StereoRig  # what the renderer sees
    nominal: StereoRig  # the design geometry
    pattern: Pattern
    renderer: Renderer

    @classmethod
    def build(cls, cfg: SimConfig) -> "SimRig":
        truth = rig_module.true_rig(cfg.rig, cfg.rig_errors)
        pattern = make_pattern(cfg.pattern)
        return cls(
            cfg=cfg,
            truth=truth,
            nominal=rig_module.nominal_rig(cfg.rig),
            pattern=pattern,
            renderer=Renderer(truth, cfg.render, pattern),
        )


def _ball_images(sim: SimRig, shot: ShotTruth, cam_index: int, frame_index: int, timing) -> list:
    """Truth for each flash image of the ball in one frame that falls inside the strip."""
    cam = sim.truth.cameras[cam_index]
    x0, y0, w, h = cam.strip_rect
    images = []
    for flash, t in enumerate(timing.flash_times_s(frame_index)):
        position = shot.position(t)
        u, v = cam.project(position[None])[0]
        depth = float(cam.to_camera(position)[0, 2])
        radius_px = cam.K[0, 0] * BALL_RADIUS_MM / depth
        # Keep an image only if the ball's centre is inside the strip.
        if not (x0 <= u < x0 + w and y0 <= v < y0 + h):
            continue
        images.append(
            {
                "camera": cam_index,
                "frame_index": frame_index,
                "flash": flash,
                "t_s": t,
                "centre_px": [float(u), float(v)],
                "radius_px": float(radius_px),
                "position_mm": [float(c) for c in position],
            }
        )
    return images


def _crop_rect(images: list, strip: Rect, size: int, jitter: np.ndarray) -> Rect | None:
    """A box holding every ball image in the frame, at least `size` square, inside the strip."""
    us = [im["centre_px"][0] for im in images]
    vs = [im["centre_px"][1] for im in images]
    half = size / 2
    x0 = math.floor(min(us) - half + jitter[0])
    y0 = math.floor(min(vs) - half + jitter[1])
    x1 = math.ceil(max(us) + half + jitter[0])
    y1 = math.ceil(max(vs) + half + jitter[1])
    return intersect((x0, y0, x1 - x0, y1 - y0), strip)


def make_bundle(
    sim: SimRig,
    shot: ShotTruth,
    *,
    mode: str = MODE_DOUBLE,
    shot_id: str = "sim",
    seed: int = 0,
    noise: bool = True,
    club_crops: ClubCropConfig | None = None,
) -> ShotBundle:
    """`club_crops`: how the daemon cuts the club's approach; None = its defaults."""
    cfg = sim.cfg
    club_crops = club_crops or ClubCropConfig()
    timing = cfg.timing.timing(mode)
    period_s = timing.period_us * 1e-6
    rng = np.random.default_rng(seed)

    putt = mode == MODE_PUTT
    post_ms = cfg.bundle.putt_post_impact_ms if putt else cfg.bundle.post_impact_ms
    stride = max(1, cfg.bundle.putt_frame_stride) if putt else 1
    first = math.floor((shot.impact_time_s - cfg.bundle.pre_impact_ms * 1e-3) / period_s)
    last = math.ceil((shot.impact_time_s + post_ms * 1e-3) / period_s)
    impact_frame = math.floor(shot.impact_time_s / period_s)
    first_ball_frame = impact_frame - cfg.bundle.rest_frames

    truth_images: list = []
    builder = BundleBuilder(
        shot_id=shot_id,
        mode=mode,
        timing=timing,
        serials=tuple(cam.serial for cam in sim.truth.cameras),
        calibration_id=sim.truth.calibration_id,
    )
    frame_id_base = int(rng.integers(1000, 100000))
    looks: list[ClubLook | None] = []
    for cam_index, cam in enumerate(sim.truth.cameras):
        first_frame = None
        frames = {}
        ball_rects: list[Rect] = []
        for frame_index in range(first, last + 1):
            if frame_index > impact_frame and (frame_index - impact_frame) % stride:
                continue  # putting: the daemon sends every Nth frame
            delay = cfg.camera.exposure_delay_us + rng.uniform(0, cfg.camera.exposure_jitter_us)
            frame = builder.add_frame(
                cam_index,
                frame_index=frame_index,
                frame_id=frame_id_base + frame_index - first,
                timestamp_ns=round((frame_index * timing.period_us + delay) * 1000),
                exposure_delay_us=round(delay, 3),
            )
            first_frame = first_frame or frame
            frames[frame_index] = frame
            if frame_index < first_ball_frame:
                continue
            images = _ball_images(sim, shot, cam_index, frame_index, timing)
            if not images:
                continue
            jitter = rng.normal(0, cfg.bundle.centre_jitter_px, 2)
            rect = _crop_rect(images, cam.strip_rect, cfg.bundle.crop_px, jitter)
            if rect is None:
                continue
            pixels, rect = sim.renderer.render(
                cam_index, shot, frame_index, timing, rect, rng if noise else None
            )
            builder.add_crop(frame, CROP_BALL, rect[0], rect[1], pixels)
            ball_rects.append(rect)
            truth_images += images

        # Background: the region the ball crops cover, as it looked before the shot.
        if ball_rects and cfg.bundle.background_frames > 0 and first < first_ball_frame:
            x0 = min(r[0] for r in ball_rects)
            y0 = min(r[1] for r in ball_rects)
            x1 = max(r[0] + r[2] for r in ball_rects)
            y1 = max(r[1] + r[3] for r in ball_rects)
            union = (x0, y0, x1 - x0, y1 - y0)
            stack = [
                sim.renderer.render(cam_index, shot, first, timing, union, rng if noise else None)[
                    0
                ]
                for _ in range(cfg.bundle.background_frames if noise else 1)
            ]
            average = np.rint(np.mean(stack, axis=0)).astype(np.uint8)
            builder.add_crop(first_frame, CROP_BACKGROUND, x0, y0, average)

        # The club on its way in, as the daemon sends it for club data.
        if shot.club is not None and club_crops.enabled and not putt:
            rest = shot.position(first * period_s)
            at_rest, ahead = cam.project(np.array([rest, rest + [100.0, 0.0, 0.0]]))
            area = club_rect(
                cam.strip_rect,
                (float(at_rest[0]), float(at_rest[1])),
                float(np.linalg.norm(ahead - at_rest)) / 100.0,
                bool(ahead[0] >= at_rest[0]),
                club_crops,
            )
            if area is not None:
                # The daemon takes impact to be the first frame in which the ball has
                # moved: the first with a flash after the club met it.
                disturbed = impact_frame
                while timing.flash_times_s(disturbed)[-1] < shot.impact_time_s:
                    disturbed += 1
                looks.append(
                    look_for_club(
                        frames,
                        area,
                        club_crops,
                        impact=disturbed,
                        period_us=timing.period_us,
                        pixels=lambda i, cam_index=cam_index, area=area: sim.renderer.render(
                            cam_index, shot, i, timing, area, rng if noise else None
                        )[0],
                    )
                )

    add_club_crops(builder, looks, club_crops)

    builder.meta = {
        "truth": {
            "ball": shot.to_meta(),
            "images": truth_images,
            "pattern": sim.pattern.name,
            "seed": seed,
        }
    }
    return builder.build()
