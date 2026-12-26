"""Aiming the cameras and choosing where the ball goes (project notes 10.11a).

Two questions, both plain geometry:

    Before there is a calibration: where should things appear in each picture if the
    unit hangs as designed (`design_rig`), and how far off is it, going by the
    calibration board lying on the ball's spot (`read_aim`)?

    Once there is one: which part of the mat do both capture strips see, how much of
    a ball's flight would be measured from each spot on it, and which spot is best
    (`plan`)?

Nothing here has met a real unit yet.
"""

import math
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from kestrel.calibration import board as board_module
from kestrel.calibration.board import BoardView
from kestrel.calibration.config import BoardConfig, LensConfig
from kestrel.calibration.model import Camera, StereoRig
from kestrel.calibration.solve import centre_strips, nominal_matrix

from .ballcheck import BALL_RADIUS_MM
from .config import PlacementConfig

_STEP_MM = 10.0  # how finely a flight is followed
_CELL_MM = 20.0  # the map's squares
_FINE_MM = 5.0  # and the search round the best of them


# ---------------------------------------------------------------------- the design


def design_rig(
    cfg: PlacementConfig,
    lens: LensConfig,
    serials: tuple[str, str],
    image_size: tuple[int, int],
    strip_height: int,
) -> StereoRig:
    """The unit hung exactly as designed. `serials`: left of the target line, then right."""
    pitch = math.radians(cfg.pitch_deg)
    sin, cos = math.sin(pitch), math.cos(pitch)
    # Image columns run downrange, rows to the right, and the lens looks down and back.
    R = np.array([[cos, 0.0, -sin], [0.0, -1.0, 0.0], [-sin, 0.0, -cos]])
    cameras = tuple(
        Camera(
            serial=serial,
            K=nominal_matrix(lens, image_size),
            dist=np.zeros(5),
            R=R,
            t=-R @ np.array([cfg.downrange_mm, side * cfg.baseline_mm / 2, cfg.height_mm]),
            image_size=image_size,
            strip_offset_y=0,
            strip_height=strip_height,
        )
        for serial, side in zip(serials, (1, -1), strict=True)
    )
    return centre_strips(StereoRig(cameras=cameras, calibration_id="design"))


def on_plane(cam: Camera, pixels: np.ndarray, z_mm: float = 0.0) -> np.ndarray:
    """Where the camera's rays through `pixels` meet the level Z_MM above the mat: (N, 2)."""
    rays = cam.rays(pixels)
    reach = (z_mm - cam.centre[2]) / rays[:, 2]
    return (cam.centre + reach[:, None] * rays)[:, :2]


@dataclass(frozen=True)
class Aim:
    """Where a camera sees the board that lies on the ball's spot, against the design."""

    downrange_mm: float  # the spot appears this far downrange of where it should
    left_mm: float
    turn_deg: float  # the board's long centre line against the target line, + anticlockwise
    height_mm: float  # lens above the mat


def read_aim(cam: Camera, view: BoardView, points_mm: np.ndarray, board: BoardConfig) -> Aim | None:
    """CAM is a camera of the design rig; VIEW is the board it sees flat on the mat, centred
    on the ball's spot with its long centre line along the target line."""
    if len(view) < 6:
        return None
    ok, rvec, tvec = cv2.solvePnP(
        points_mm[view.ids], view.pixels, cam.K, None, flags=cv2.SOLVEPNP_IPPE
    )
    if not ok:
        return None
    width, height = board_module.size_mm(board)
    middle = np.array([width / 2, height / 2, 0.0])
    along = np.array([width / 4, 0.0, 0.0])
    seen, _ = cv2.projectPoints(
        np.array([middle, middle - along, middle + along]), rvec, tvec, cam.K, None
    )
    centre, back, ahead = on_plane(cam, seen.reshape(-1, 2), board.thickness_mm)
    line = ahead - back
    turn = math.degrees(math.atan2(line[1], line[0]))
    turn = (turn + 90.0) % 180.0 - 90.0  # the board may lie either way round
    normal = cv2.Rodrigues(rvec)[0][:, 2]
    lens_height = abs(float(normal @ tvec.reshape(3))) + board.thickness_mm
    return Aim(float(centre[0]), float(centre[1]), turn, lens_height)


# ---------------------------------------------------------------------- what is in view


def _in_strip(cam: Camera, points: np.ndarray, radius_mm: float = 0.0) -> np.ndarray:
    """Which room points (..., 3) the camera's capture strip holds, with RADIUS_MM round them."""
    flat = points.reshape(-1, 3)
    pixels = cam.project(flat)
    margin = cam.K[0, 0] * radius_mm / cam.to_camera(flat)[:, 2]
    x, y, w, h = cam.strip_rect
    u, v = pixels[:, 0], pixels[:, 1]
    inside = (
        (u - margin >= x)
        & (u + margin <= x + w - 1)
        & (v - margin >= y)
        & (v + margin <= y + h - 1)
    )
    return inside.reshape(points.shape[:-1])


def in_view(rig: StereoRig, points: np.ndarray, radius_mm: float = 0.0) -> np.ndarray:
    """Which room points (..., 3) both capture strips hold."""
    return _in_strip(rig.cameras[0], points, radius_mm) & _in_strip(
        rig.cameras[1], points, radius_mm
    )


def overlap(rig: StereoRig) -> np.ndarray:
    """The part of the mat both capture strips see: a polygon (N, 2), mm. May be empty."""
    areas = []
    for cam in rig.cameras:
        x, y, w, h = cam.strip_rect
        corners = np.array([[x, y], [x + w - 1, y], [x + w - 1, y + h - 1], [x, y + h - 1]])
        areas.append(on_plane(cam, corners.astype(float)).astype(np.float32))
    _, shared = cv2.intersectConvexConvex(*areas)
    if shared is None:
        return np.zeros((0, 2))
    return shared.reshape(-1, 2).astype(float)


def zone_rect(cam: Camera, zone_mm: float) -> tuple[float, float, float, float] | None:
    """Where in the picture the capture unit accepts a ball's centre: left, top, right,
    bottom. A square in the image round the rest point, as `find_ball` on the unit has it,
    and no more of it than the capture strip holds. None if that is nothing."""
    rest = np.array([[0.0, 0.0, BALL_RADIUS_MM], [100.0, 0.0, BALL_RADIUS_MM]])
    (u, v), ahead = cam.project(rest)
    half = zone_mm * float(np.hypot(*(ahead - (u, v)))) / 100.0
    x, y, w, h = cam.strip_rect
    left, right = max(u - half, x), min(u + half, x + w - 1)
    top, bottom = max(v - half, y), min(v + half, y + h - 1)
    if not (left < right and top < bottom):
        return None
    return float(left), float(top), float(right), float(bottom)


# ---------------------------------------------------------------------- choosing the spot


def flight_in_view(rig: StereoRig, spots: np.ndarray, cfg: PlacementConfig) -> np.ndarray:
    """For balls struck from SPOTS (N, 2): how far, in mm, the ball stays wholly in both
    capture strips, for the worst of the launches in the settings. 0: not in view at rest."""
    launches = np.radians([(v, h) for v in cfg.launch_deg for h in cfg.direction_deg])
    v, h = launches[:, 0], launches[:, 1]
    ways = np.column_stack([np.cos(v) * np.cos(h), np.cos(v) * np.sin(h), np.sin(v)])
    along = np.arange(0.0, cfg.max_flight_mm + _STEP_MM, _STEP_MM)
    start = np.column_stack([spots, np.full(len(spots), BALL_RADIUS_MM)])
    path = start[:, None, None, :] + along[None, None, :, None] * ways[None, :, None, :]
    seen = np.logical_and.accumulate(in_view(rig, path, BALL_RADIUS_MM), axis=2)
    return (np.maximum(seen.sum(axis=2) - 1, 0) * _STEP_MM).min(axis=1)


def suitable(rig: StereoRig, spots: np.ndarray, cfg: PlacementConfig, zone_mm: float) -> np.ndarray:
    """Which spots leave room: the whole ready zone in view, and the club's way in."""
    ok = np.ones(len(spots), dtype=bool)
    for dx in (-zone_mm, zone_mm):
        for dy in (-zone_mm, zone_mm):
            ball = np.column_stack([spots + (dx, dy), np.full(len(spots), BALL_RADIUS_MM)])
            ok &= in_view(rig, ball, BALL_RADIUS_MM)
    club = np.column_stack([spots - (cfg.club_room_mm, 0.0), np.zeros(len(spots))])
    return ok & in_view(rig, club)


def _grid(x: tuple[float, float], y: tuple[float, float], step: float):
    xs = np.arange(math.ceil(x[0] / step), math.floor(x[1] / step) + 1) * step
    ys = np.arange(math.ceil(y[0] / step), math.floor(y[1] / step) + 1) * step
    return xs, ys, np.stack(np.meshgrid(xs, ys), axis=-1).reshape(-1, 2)


def plan(rig: StereoRig, cfg: PlacementConfig, zone_mm: float) -> dict[str, Any]:
    """The map of ball spots and the best of them, as the Setup page shows it.

    The best spot is the suitable one from which most of the flight is seen. Among those
    within `flight_slack_mm` of the most, it is the one nearest the present rest point:
    moving the ball is not worth a few millimetres.
    """

    def describe(spot: np.ndarray) -> dict[str, Any]:
        flight = float(flight_in_view(rig, spot[None], cfg)[0])
        per_frame = cfg.fast_mps * cfg.frame_period_us / 1000.0
        return {
            "x_mm": round(float(spot[0]), 1),
            "y_mm": round(float(spot[1]), 1),
            "flight_mm": round(flight),
            "frames": int(flight // per_frame),
            "suitable": bool(suitable(rig, spot[None], cfg, zone_mm)[0]),
        }

    out: dict[str, Any] = {
        "calibration_id": rig.calibration_id,
        "zone_mm": zone_mm,
        "club_room_mm": cfg.club_room_mm,
        "fast_mps": cfg.fast_mps,
        "cell_mm": _CELL_MM,
        "overlap": [],
        "xs": [],
        "ys": [],
        "cells": [],
        "now": describe(np.zeros(2)),
        "best": None,
        "keep": False,
    }
    area = overlap(rig)
    if len(area) < 3:
        return out
    out["overlap"] = np.round(area, 1).tolist()
    low, high = area.min(axis=0), area.max(axis=0)
    xs, ys, spots = _grid((low[0], high[0]), (low[1], high[1]), _CELL_MM)
    if not len(spots):
        return out
    flight = flight_in_view(rig, spots, cfg)
    ok = suitable(rig, spots, cfg, zone_mm)
    # A spot that is in view but leaves too little room is written as a negative number.
    out["xs"], out["ys"] = xs.tolist(), ys.tolist()
    out["cells"] = np.where(ok, flight, -flight).astype(int).reshape(len(ys), len(xs)).tolist()

    # The present rest point is always a candidate, on or off the grid.
    spots = np.vstack([spots, np.zeros((1, 2))])
    flight = np.append(flight, out["now"]["flight_mm"])
    ok = np.append(ok, out["now"]["suitable"])
    if ok.any():
        x, y = spots[ok][np.argmax(flight[ok])]
        reach = _CELL_MM
        _, _, fine = _grid((x - reach, x + reach), (y - reach, y + reach), _FINE_MM)
        spots = np.vstack([spots, fine])
        flight = np.append(flight, flight_in_view(rig, fine, cfg))
        ok = np.append(ok, suitable(rig, fine, cfg, zone_mm))
        near = ok & (flight >= flight[ok].max() - cfg.flight_slack_mm)
        choice = spots[near][np.argmin(np.hypot(*spots[near].T))]
        out["best"] = describe(choice)
        out["keep"] = bool(np.hypot(*choice) <= cfg.keep_within_mm)
    return out
