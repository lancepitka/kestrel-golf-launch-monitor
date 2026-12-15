"""What the simulated cameras see in setup mode: the full sensor, with whatever a
person setting the unit up has put under it.

    nothing            the empty mat
    the board          held up at one of a list of tilted poses, or lying flat on the mat
    balls              at rest on the mat

The capture daemon passes on what the PC's Setup page says it is waiting for
(`expecting`), and this puts that in view, as a person following the page would.
Nothing here moves: a new scene simply replaces the last, once its pictures have been
worked out. Until then the cameras go on showing the one before.
"""

import threading

import cv2
import numpy as np

from kestrel.calibration import config as calibration_config
from kestrel.calibration.config import BoardConfig

from .board import BoardPose, BoardRenderer, flat_on_mat, tilted_poses
from .bundles import SimRig
from .shot import BALL_RADIUS_MM, random_orientation

POOL = 3  # differently noisy copies of a scene that a camera cycles through


class SetupScene:
    def __init__(
        self,
        sim: SimRig,
        board_cfg: BoardConfig | None = None,
        *,
        seed: int = 0,
        poses: int = 40,
    ) -> None:
        self.sim = sim
        # The same board the calibration tool is told about, unless one is given.
        self.board_cfg = board_cfg or calibration_config.load().board
        self._renderer = BoardRenderer(sim, self.board_cfg, sim.cfg.board_views)
        rng = np.random.default_rng((seed, 7))
        self.poses = tilted_poses(self.board_cfg, sim.cfg.board_views, poses, rng)
        self.room_pose = flat_on_mat(self.board_cfg)
        self.ball_spots_mm: list[tuple[float, float]] = [(0.0, 0.0), (120.0, 35.0)]
        self._orientations = [random_orientation(rng) for _ in self.ball_spots_mm]
        self._seed = seed
        self._rendering = threading.Lock()  # one scene is worked out at a time
        self.board: BoardPose | None = None
        self.balls: list[tuple[float, float]] = []
        self.version = 0
        self._pools: tuple[list[np.ndarray], list[np.ndarray]] | None = None

    # ------------------------------------------------------------------ what is in view

    def show(
        self, board: BoardPose | None = None, balls: list[tuple[float, float]] | None = None
    ) -> None:
        """Replace what is in view. Returns when both cameras' pictures are ready."""
        with self._rendering:
            self._set(board, list(balls or []))

    def _set(self, board: BoardPose | None, balls: list[tuple[float, float]]) -> None:
        version = self.version + 1
        pools = []
        for camera in (0, 1):
            light = self.exposure(camera, board, balls)
            pool = []
            for k in range(POOL):
                rng = np.random.default_rng((self._seed, camera, version, k))
                frame = self.sim.renderer.digitise(light, rng)
                frame.flags.writeable = False
                pool.append(frame)
            pools.append(pool)
        self.board, self.balls, self.version = board, balls, version
        self._pools = (pools[0], pools[1])

    def expecting(self, text: str) -> None:
        """Put in view what the Setup page says it is waiting for."""
        words = text.split()
        what = words[0] if words else ""
        number = int(words[1]) if len(words) > 1 and words[1].isdigit() else 0
        if what == "views":
            self.show(board=self.poses[number % len(self.poses)])
        elif what == "room":
            self.show(board=self.room_pose)
        elif what == "balls":
            self.show(balls=self.ball_spots_mm[: max(1, number)])
        elif what in ("mat", "live"):
            self.show()
        # Anything else: leave the scene as it is.

    # ------------------------------------------------------------------ pictures

    def exposure(
        self, camera: int, board: BoardPose | None, balls: list[tuple[float, float]]
    ) -> np.ndarray:
        """The light one flash puts on the full sensor: float32, no noise."""
        sim = self.sim
        image = self._renderer.expose(camera, board)
        if not balls:
            return image
        cam = sim.truth.cameras[camera]
        width, height = cam.image_size
        ambient = sim.cfg.render.ambient_dn
        delta = np.zeros_like(image)
        for (x, y), orientation in zip(balls, self._orientations, strict=False):
            centre = np.array([x, y, BALL_RADIUS_MM])
            sprite = sim.renderer._ball_sprite(camera, centre, orientation, (0, 0, width, height))
            if sprite is None:
                continue
            (sx, sy, sw, sh), coverage, light = sprite
            rows, cols = slice(sy, sy + sh), slice(sx, sx + sw)
            # Where the ball is, its light replaces that of the mat behind it.
            delta[rows, cols] += light - coverage * (image[rows, cols] - ambient)
        if sim.cfg.render.psf_sigma_px > 0:
            delta = cv2.GaussianBlur(delta, (0, 0), sim.cfg.render.psf_sigma_px)
        return image + delta

    def image(self, camera: int, index: int = 0) -> np.ndarray:
        """What `camera` captures on trigger `index`: the full sensor, Mono8. Read-only."""
        if self._pools is None:
            with self._rendering:
                if self._pools is None:  # nothing has been put in view yet: the empty mat
                    self._set(None, [])
        return self._pools[camera][index % POOL]
