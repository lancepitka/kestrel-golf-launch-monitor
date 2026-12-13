"""Solves the unit's calibration from views of the ChArUco board (project notes 9, 10.11).

Three steps, each using the one before:

1. Lens, per camera: focal length, principal point and distortion from views of the
   board tilted and raised.
2. Stereo: where camera 1 is relative to camera 0, from views both cameras saw.
3. Room: where the mat, the ball's rest point and the target line are, from one view
   of the board lying flat on the mat. This is the only step to repeat if the unit
   is bumped.

Camera 0 stands in for the unit frame, as in the calibration file.
"""

from dataclasses import dataclass, field

import cv2
import numpy as np
from scipy.optimize import least_squares

from . import board as board_module
from .board import BoardView
from .config import BoardConfig, LensConfig, RoomConfig, StereoConfig
from .model import Camera, StereoRig


class CalibrationFailed(ValueError):
    pass


_DISTORTION_FLAGS = {
    "none": cv2.CALIB_FIX_K1 | cv2.CALIB_FIX_K2 | cv2.CALIB_FIX_K3 | cv2.CALIB_ZERO_TANGENT_DIST,
    "k1": cv2.CALIB_FIX_K2 | cv2.CALIB_FIX_K3 | cv2.CALIB_ZERO_TANGENT_DIST,
    "k1k2": cv2.CALIB_FIX_K3 | cv2.CALIB_ZERO_TANGENT_DIST,
    "full": 0,
}
_CRITERIA = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 200, 1e-9)


def _lens_flags(cfg: LensConfig) -> int:
    if cfg.distortion not in _DISTORTION_FLAGS:
        raise CalibrationFailed(
            f"lens.distortion '{cfg.distortion}' is not one of {sorted(_DISTORTION_FLAGS)}"
        )
    flags = cv2.CALIB_USE_INTRINSIC_GUESS | cv2.CALIB_FIX_ASPECT_RATIO
    flags |= _DISTORTION_FLAGS[cfg.distortion]
    if cfg.fix_principal_point:
        flags |= cv2.CALIB_FIX_PRINCIPAL_POINT
    return flags


def nominal_matrix(cfg: LensConfig, image_size: tuple[int, int]) -> np.ndarray:
    focal_px = cfg.focal_mm * 1000.0 / cfg.pixel_um
    return np.array(
        [
            [focal_px, 0, (image_size[0] - 1) / 2],
            [0, focal_px, (image_size[1] - 1) / 2],
            [0, 0, 1.0],
        ]
    )


@dataclass
class LensSolution:
    K: np.ndarray
    dist: np.ndarray  # k1, k2, p1, p2, k3
    rms_px: float
    view_rms_px: dict[int, float]  # by view number, for the views used
    dropped: dict[int, str] = field(default_factory=dict)  # view number -> why
    corners: int = 0


def solve_lens(
    views: dict[int, BoardView],
    object_points: np.ndarray,
    image_size: tuple[int, int],
    cfg: LensConfig,
) -> LensSolution:
    """One camera's lens from its views of the board, keyed by view number."""
    dropped = {
        number: f"only {len(view)} corners" if len(view) else "board not found"
        for number, view in views.items()
        if len(view) < cfg.min_corners
    }
    use = sorted(number for number in views if number not in dropped)
    flags = _lens_flags(cfg)
    while True:
        if len(use) < cfg.min_views:
            raise CalibrationFailed(
                f"{len(use)} usable views of the board; the lens solve needs {cfg.min_views}"
            )
        obj = [object_points[views[n].ids].astype(np.float32) for n in use]
        img = [views[n].pixels.astype(np.float32) for n in use]
        rms, K, dist, _, _, _, _, per_view = cv2.calibrateCameraExtended(
            obj, img, image_size, nominal_matrix(cfg, image_size), None,
            flags=flags, criteria=_CRITERIA,
        )  # fmt: skip
        per_view = np.asarray(per_view).reshape(-1)
        limit = max(cfg.max_view_rms_px, cfg.max_view_rms_ratio * float(np.median(per_view)))
        worst = int(np.argmax(per_view))
        if per_view[worst] <= limit:
            break
        dropped[use[worst]] = f"error {per_view[worst]:.2f} px"
        del use[worst]
    return LensSolution(
        K=K,
        dist=np.asarray(dist, dtype=float).reshape(-1)[:5],
        rms_px=float(rms),
        view_rms_px={n: float(e) for n, e in zip(use, per_view, strict=True)},
        dropped=dropped,
        corners=sum(len(views[n]) for n in use),
    )


@dataclass
class StereoSolution:
    R: np.ndarray  # camera 0 -> camera 1
    T: np.ndarray  # mm
    rms_px: float
    views: list[int]
    lenses: tuple[LensSolution, LensSolution]  # as given, or solved again together

    @property
    def baseline_mm(self) -> float:
        return float(np.linalg.norm(self.T))


def _common(view0: BoardView, view1: BoardView) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    ids, at0, at1 = np.intersect1d(view0.ids, view1.ids, return_indices=True)
    return ids, view0.pixels[at0], view1.pixels[at1]


def solve_stereo(
    views0: dict[int, BoardView],
    views1: dict[int, BoardView],
    object_points: np.ndarray,
    lenses: tuple[LensSolution, LensSolution],
    image_size: tuple[int, int],
    cfg: StereoConfig,
    lens_cfg: LensConfig,
) -> StereoSolution:
    """Camera 1's position relative to camera 0, from views that both cameras saw."""
    obj, img0, img1, used = [], [], [], []
    for number in sorted(set(views0) & set(views1)):
        if number in lenses[0].dropped or number in lenses[1].dropped:
            continue
        ids, px0, px1 = _common(views0[number], views1[number])
        if len(ids) < cfg.min_corners:
            continue
        obj.append(object_points[ids].astype(np.float32))
        img0.append(px0.astype(np.float32))
        img1.append(px1.astype(np.float32))
        used.append(number)
    if len(used) < cfg.min_views:
        raise CalibrationFailed(
            f"{len(used)} views in which both cameras see at least {cfg.min_corners} of the "
            f"same board corners; the stereo solve needs {cfg.min_views}"
        )
    flags = cv2.CALIB_FIX_INTRINSIC
    if cfg.refine_lenses:
        flags = _lens_flags(lens_cfg)
    rms, K0, d0, K1, d1, R, T, _, _ = cv2.stereoCalibrate(
        obj, img0, img1,
        lenses[0].K.copy(), lenses[0].dist.copy(), lenses[1].K.copy(), lenses[1].dist.copy(),
        image_size, flags=flags, criteria=_CRITERIA,
    )  # fmt: skip
    if cfg.refine_lenses:
        lenses = tuple(
            LensSolution(
                K=K,
                dist=np.asarray(d, dtype=float).reshape(-1)[:5],
                rms_px=lens.rms_px,
                view_rms_px=lens.view_rms_px,
                dropped=lens.dropped,
                corners=lens.corners,
            )
            for K, d, lens in ((K0, d0, lenses[0]), (K1, d1, lenses[1]))
        )
    return StereoSolution(
        R=R, T=np.asarray(T, dtype=float).reshape(3), rms_px=float(rms), views=used, lenses=lenses
    )


@dataclass
class RoomSolution:
    R: np.ndarray  # room -> camera 0
    t: np.ndarray  # mm
    rms_px: float
    corners: tuple[int, int]  # used in each camera


def _project(points: np.ndarray, rvec, tvec, lens: LensSolution) -> np.ndarray:
    return cv2.projectPoints(points, rvec, tvec, lens.K, lens.dist)[0].reshape(-1, 2)


def solve_room(
    view0: BoardView,
    view1: BoardView,
    stereo: StereoSolution,
    board_cfg: BoardConfig,
    cfg: RoomConfig,
) -> RoomSolution:
    """The room frame from the board lying flat on the mat, centred on the laser cross."""
    object_points = board_module.corner_positions(board_cfg)
    lens0, lens1 = stereo.lenses
    seen = [(view, lens) for view, lens in ((view0, lens0), (view1, lens1))]
    if max(len(view0), len(view1)) < cfg.min_corners:
        raise CalibrationFailed(
            f"the board on the mat was not found: {len(view0)} and {len(view1)} corners"
        )
    # Start from the camera that sees more of it, then fit both cameras together.
    first = 0 if len(view0) >= len(view1) else 1
    view, lens = seen[first]
    ok, rvec, tvec = cv2.solvePnP(
        object_points[view.ids], view.pixels, lens.K, lens.dist, flags=cv2.SOLVEPNP_ITERATIVE
    )
    if not ok:
        raise CalibrationFailed("could not work out where the board on the mat is")
    turn = cv2.Rodrigues(rvec)[0]
    shift = tvec.reshape(3)
    if first == 1:  # bring the pose from camera 1's frame into camera 0's
        turn, shift = stereo.R.T @ turn, stereo.R.T @ (shift - stereo.T)
    stereo_rvec = cv2.Rodrigues(stereo.R)[0].reshape(3)

    def residuals(pose: np.ndarray) -> np.ndarray:
        out = [_project(object_points[view0.ids], pose[:3], pose[3:], lens0) - view0.pixels]
        if len(view1):
            # Board -> camera 0 -> camera 1.
            rvec1, tvec1 = cv2.composeRT(pose[:3], pose[3:], stereo_rvec, stereo.T)[:2]
            out.append(_project(object_points[view1.ids], rvec1, tvec1, lens1) - view1.pixels)
        return np.concatenate([r.ravel() for r in out])

    start = np.concatenate([cv2.Rodrigues(turn)[0].reshape(3), shift])
    fit = least_squares(residuals, start, x_scale=[0.01, 0.01, 0.01, 10, 10, 10])
    turn, shift = cv2.Rodrigues(fit.x[:3])[0], fit.x[3:]
    rms = float(np.sqrt(np.mean(fit.fun.reshape(-1, 2) ** 2) * 2))

    # The board in camera 0's frame: its centre, long axis and face normal.
    width, height = board_module.size_mm(board_cfg)
    centre = turn @ np.array([width / 2, height / 2, 0.0]) + shift
    long_axis, normal = turn[:, 0], turn[:, 2]
    up = normal if normal @ -centre > 0 else -normal  # toward the cameras
    unit = -(stereo.R.T @ stereo.T) / 2  # midway between the cameras
    ahead = float(long_axis @ (unit - centre))
    if abs(ahead) < cfg.min_unit_offset_mm:
        raise CalibrationFailed(
            f"the unit is only {abs(ahead):.0f} mm along the target line from the board's "
            "centre, too little to tell which way is downrange. Is the board's long side "
            "on the laser line?"
        )
    if cfg.downrange not in ("toward_unit", "away_from_unit"):
        raise CalibrationFailed(f"room.downrange '{cfg.downrange}' is not understood")
    forward = long_axis * np.sign(ahead) * (1 if cfg.downrange == "toward_unit" else -1)
    left = np.cross(up, forward)
    R = np.column_stack([forward, left, up])
    origin = centre - board_cfg.thickness_mm * up  # the mat under the board's centre
    return RoomSolution(R=R, t=origin, rms_px=rms, corners=(len(view0), len(view1)))


def centre_strips(rig: StereoRig, increment: int = 2) -> StereoRig:
    """Set each camera's capture strip so that the target line runs along its middle.

    The strip is centred on the point of the target line where the camera's optical
    axis meets the mat. `increment` is the camera's OffsetY step.
    """
    cameras = []
    for cam in rig.cameras:
        axis, centre = cam.R[2], cam.centre
        hit_x = centre[0] - centre[2] * axis[0] / axis[2]
        v = cam.project(np.array([[hit_x, 0.0, 0.0]]))[0, 1]
        offset = int(round(v - cam.strip_height / 2))
        offset = int(np.clip(offset, 0, cam.image_size[1] - cam.strip_height))
        offset -= offset % increment
        fields = {name: getattr(cam, name) for name in cam.__dataclass_fields__}
        cameras.append(Camera(**{**fields, "strip_offset_y": offset}))
    return StereoRig(cameras=tuple(cameras), calibration_id=rig.calibration_id)


def assemble(
    stereo: StereoSolution,
    room: RoomSolution,
    *,
    serials: tuple[str, str],
    image_size: tuple[int, int],
    strip_height: int,
    strip_offsets: tuple[int, int] | None,
    calibration_id: str,
    strip_increment: int = 2,
) -> StereoRig:
    """The solved pieces as one rig. Strips are centred on the target line unless given."""
    poses = [(room.R, room.t), (stereo.R @ room.R, stereo.R @ room.t + stereo.T)]
    cameras = tuple(
        Camera(
            serial=serial,
            K=lens.K,
            dist=lens.dist,
            R=R,
            t=t,
            image_size=image_size,
            strip_offset_y=0 if strip_offsets is None else strip_offsets[index],
            strip_height=strip_height,
        )
        for index, (serial, lens, (R, t)) in enumerate(
            zip(serials, stereo.lenses, poses, strict=True)
        )
    )
    rig = StereoRig(cameras=cameras, calibration_id=calibration_id)
    return centre_strips(rig, strip_increment) if strip_offsets is None else rig


def compare(a: StereoRig, b: StereoRig, points: np.ndarray | None = None) -> dict[str, float]:
    """How differently two calibrations measure the same pixels, over the hitting area.

    Room points are projected with `a` and measured with `b`. Returns the position
    differences, and the differences that matter for a shot: the error in a length
    (speed) and in a direction (launch angles) between points 300 mm apart.
    """
    if points is None:
        xs, ys, zs = np.meshgrid(
            np.arange(-100.0, 501.0, 100.0), np.arange(-150.0, 151.0, 75.0), (20.0, 150.0, 300.0)
        )
        points = np.column_stack([xs.ravel(), ys.ravel(), zs.ravel()])
    seen, gaps = b.triangulate(a.cameras[0].project(points), a.cameras[1].project(points))
    error = seen - points
    # Pairs of points 300 mm apart downrange: a stand-in for a ball's flight in view.
    step = points[:, None, :] - points[None, :, :]
    first, second = np.nonzero(
        (np.abs(step[..., 0] - 300.0) < 1e-6) & (np.abs(step[..., 1]) < 1e-6)
    )
    true_move = points[first] - points[second]
    seen_move = seen[first] - seen[second]
    true_len = np.linalg.norm(true_move, axis=1)
    seen_len = np.linalg.norm(seen_move, axis=1)
    vla = np.degrees(
        np.arctan2(seen_move[:, 2], seen_move[:, 0]) - np.arctan2(true_move[:, 2], true_move[:, 0])
    )
    hla = np.degrees(
        np.arctan2(seen_move[:, 1], seen_move[:, 0]) - np.arctan2(true_move[:, 1], true_move[:, 0])
    )
    return {
        "position_rms_mm": float(np.sqrt(np.mean(np.sum(error**2, axis=1)))),
        "position_max_mm": float(np.max(np.linalg.norm(error, axis=1))),
        "height_max_mm": float(np.max(np.abs(error[:, 2]))),
        "ray_gap_max_mm": float(np.max(gaps)),
        "length_max_pct": float(np.max(np.abs(seen_len / true_len - 1)) * 100),
        "vla_max_deg": float(np.max(np.abs(vla))),
        "hla_max_deg": float(np.max(np.abs(hla))),
    }
