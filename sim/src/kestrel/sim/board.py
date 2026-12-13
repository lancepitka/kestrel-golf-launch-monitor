"""The calibration board as the cameras would see it, and whole calibration sessions.

The board is a flat matte print lit by the strobe: white paper and black toner
(toner is carbon, so it stays black at 850 nm). Each image is the full sensor.

Not modelled: the board's shadow on the mat, its edges, paper gloss, and defocus
(the board is raised toward the lens, which is focused on the mat).
"""

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from kestrel.calibration import board as board_module
from kestrel.calibration.config import BoardConfig
from kestrel.calibration.session import CameraInfo, Session, SessionInfo, write_image

from .bundles import SimRig
from .config import BoardViewConfig
from .rig import _rotation


@dataclass(frozen=True)
class BoardPose:
    """Where the board is: x_room = R @ x_board + t."""

    R: np.ndarray
    t: np.ndarray

    def to_room(self, points: np.ndarray) -> np.ndarray:
        return points @ self.R.T + self.t


def flat_on_mat(
    cfg: BoardConfig,
    *,
    offset_mm: tuple[float, float] = (0.0, 0.0),
    yaw_deg: float = 0.0,
    reversed_: bool = False,
) -> BoardPose:
    """The board face up on the mat, its centre `offset_mm` from the ball's rest point.

    Its long axis lies along the target line, turned by `yaw_deg`. `reversed_` puts it
    down the other way round, which the room solve must not care about.
    """
    width, height = board_module.size_mm(cfg)
    # Face up: the board's z axis points down into the mat.
    face_up = np.array([[1.0, 0, 0], [0, -1.0, 0], [0, 0, -1.0]])
    R = _rotation(0, 0, np.radians(yaw_deg + (180.0 if reversed_ else 0.0))) @ face_up
    centre = np.array([offset_mm[0], offset_mm[1], cfg.thickness_mm])
    return BoardPose(R=R, t=centre - R @ np.array([width / 2, height / 2, 0.0]))


def tilted_poses(
    cfg: BoardConfig, view_cfg: BoardViewConfig, count: int, rng: np.random.Generator
) -> list[BoardPose]:
    """Board poses for the lens and stereo captures: tilted, raised and moved about."""
    width, height = board_module.size_mm(cfg)
    poses = []
    for _ in range(count):
        tilt = np.radians(rng.uniform(*view_cfg.tilt_deg))
        direction = rng.uniform(0, 2 * np.pi)
        yaw = np.radians(rng.uniform(-view_cfg.yaw_deg, view_cfg.yaw_deg))
        face_up = np.array([[1.0, 0, 0], [0, -1.0, 0], [0, 0, -1.0]])
        R = _rotation(tilt * np.cos(direction), tilt * np.sin(direction), yaw) @ face_up
        centre = np.array(
            [
                view_cfg.centre_x_mm + rng.uniform(-view_cfg.spread_x_mm, view_cfg.spread_x_mm),
                rng.uniform(-view_cfg.spread_y_mm, view_cfg.spread_y_mm),
                rng.uniform(*view_cfg.height_mm),
            ]
        )
        poses.append(BoardPose(R=R, t=centre - R @ np.array([width / 2, height / 2, 0.0])))
    return poses


class BoardRenderer:
    def __init__(self, sim: SimRig, board_cfg: BoardConfig, view_cfg: BoardViewConfig) -> None:
        self.sim = sim
        self.board_cfg = board_cfg
        self.cfg = view_cfg
        scale = view_cfg.texture_px_per_mm
        margin = round(view_cfg.margin_mm * scale)
        pattern = board_module.draw(board_cfg, scale).astype(np.float32) / 255.0
        albedo = view_cfg.toner_albedo + (view_cfg.paper_albedo - view_cfg.toner_albedo) * pattern
        albedo = cv2.copyMakeBorder(
            albedo, margin, margin, margin, margin, cv2.BORDER_CONSTANT, value=view_cfg.paper_albedo
        )
        # Take out detail finer than a sensor pixel, so that sampling once per pixel
        # does not alias. (The lens blur is applied to the finished image.)
        self._albedo = cv2.GaussianBlur(albedo, (0, 0), view_cfg.prefilter_px * scale / 1.7)
        self._margin = margin
        self._normalised: dict[int, np.ndarray] = {}
        self._mats: dict[int, np.ndarray] = {}

    def _rays(self, cam_index: int) -> np.ndarray:
        """Undistorted normalised image coordinates of every pixel, (N, 2). Cached."""
        if cam_index not in self._normalised:
            cam = self.sim.truth.cameras[cam_index]
            width, height = cam.image_size
            us, vs = np.meshgrid(np.arange(width), np.arange(height))
            self._normalised[cam_index] = cam.normalise(np.column_stack([us.ravel(), vs.ravel()]))
        return self._normalised[cam_index]

    def expose(self, cam_index: int, pose: BoardPose | None) -> np.ndarray:
        """Light collected over the full sensor from one flash, float32 (height, width)."""
        sim = self.sim
        cam = sim.truth.cameras[cam_index]
        width, height = cam.image_size
        if cam_index not in self._mats:
            self._mats[cam_index] = sim.renderer.mat(cam_index, (0, 0, width, height))
        image = self._mats[cam_index].copy()
        if pose is not None:
            # A board point (X, Y, 0) is at R @ (X, Y, 0) + t in the camera frame, so
            # pixels map to the board plane through a homography.
            R = cam.R @ pose.R
            t = cam.R @ pose.t + cam.t
            to_board = np.linalg.inv(np.column_stack([R[:, 0], R[:, 1], t]))
            n = self._rays(cam_index)
            q = n @ to_board[:, :2].T + to_board[:, 2]
            in_front = q[:, 2] > 0
            w = np.where(in_front, q[:, 2], 1.0)
            bx, by = q[:, 0] / w, q[:, 1] / w
            scale = self.cfg.texture_px_per_mm
            map_x = (bx * scale + self._margin - 0.5).astype(np.float32).reshape(height, width)
            map_y = (by * scale + self._margin - 0.5).astype(np.float32).reshape(height, width)
            albedo = cv2.remap(
                self._albedo, map_x, map_y, cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT, borderValue=-1.0,
            )  # fmt: skip
            on_board = (albedo >= 0).ravel() & in_front
            index = np.nonzero(on_board)[0]
            points = pose.to_room(np.column_stack([bx[index], by[index], np.zeros(len(index))]))
            normal = pose.R[:, 2] if pose.R[2, 2] > 0 else -pose.R[:, 2]  # the lit face
            flat = image.ravel()
            flat[index] = sim.renderer.lit(points, normal, albedo.ravel()[index])
        cfg = sim.cfg.render
        image = image + cfg.ambient_dn
        if cfg.psf_sigma_px > 0:
            image = cv2.GaussianBlur(image, (0, 0), cfg.psf_sigma_px)
        return image

    def render(
        self, cam_index: int, pose: BoardPose | None, rng: np.random.Generator | None = None
    ) -> np.ndarray:
        """One full-sensor Mono8 image. Without `rng` it has no noise."""
        return self.sim.renderer.digitise(self.expose(cam_index, pose), rng)


def write_session(
    sim: SimRig,
    board_cfg: BoardConfig,
    folder: str | Path,
    *,
    views: int | None = None,
    seed: int = 0,
    room_offset_mm: tuple[float, float] = (0.0, 0.0),
    room_yaw_deg: float = 0.0,
    room_reversed: bool = False,
) -> Session:
    """Render a whole calibration session of the simulated unit into `folder`."""
    view_cfg = sim.cfg.board_views
    rng = np.random.default_rng(seed)
    renderer = BoardRenderer(sim, board_cfg, view_cfg)
    session = Session.create(
        folder,
        SessionInfo(
            cameras=[
                CameraInfo(
                    serial=cam.serial,
                    image_size=cam.image_size,
                    strip_height=cam.strip_height,
                    strip_offset_y=cam.strip_offset_y,
                )
                for cam in sim.truth.cameras
            ],
            notes="Rendered by the simulator.",
        ),
    )
    count = view_cfg.views if views is None else views
    for number, pose in enumerate(tilted_poses(board_cfg, view_cfg, count, rng)):
        for camera in (0, 1):
            write_image(session.view_path(number, camera), renderer.render(camera, pose, rng))
    room = flat_on_mat(
        board_cfg, offset_mm=room_offset_mm, yaw_deg=room_yaw_deg, reversed_=room_reversed
    )
    for camera in (0, 1):
        write_image(session.room_path(camera), renderer.render(camera, room, rng))
    return session
