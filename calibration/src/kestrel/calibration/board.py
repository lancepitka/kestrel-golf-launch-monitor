"""The ChArUco calibration board: its geometry, a drawing of it, and finding it in an image.

Board frame: origin at one corner of the board, x along the long side, y along the
short side, z = 0 on the printed surface, mm. The "corners" used for calibration are
the points where four squares meet, numbered by OpenCV.
"""

from dataclasses import dataclass

import cv2
import numpy as np

from .config import BoardConfig


class BoardError(ValueError):
    pass


def make_board(cfg: BoardConfig) -> "cv2.aruco.CharucoBoard":
    code = getattr(cv2.aruco, cfg.dictionary, None)
    if not isinstance(code, int):
        raise BoardError(f"unknown ArUco dictionary '{cfg.dictionary}'")
    board = cv2.aruco.CharucoBoard(
        tuple(cfg.squares),
        float(cfg.square_mm),
        float(cfg.square_mm * cfg.marker_fraction),
        cv2.aruco.getPredefinedDictionary(code),
    )
    board.setLegacyPattern(cfg.legacy_pattern)
    return board


def size_mm(cfg: BoardConfig) -> tuple[float, float]:
    return cfg.squares[0] * cfg.square_mm, cfg.squares[1] * cfg.square_mm


def corner_positions(cfg: BoardConfig) -> np.ndarray:
    """Every inner corner in the board frame, (N, 3) mm, indexed by OpenCV's corner id."""
    return np.asarray(make_board(cfg).getChessboardCorners(), dtype=np.float64).reshape(-1, 3)


def draw(cfg: BoardConfig, px_per_mm: float) -> np.ndarray:
    """The board as a Mono8 image, white squares 255 and black 0, no margin.

    Pixel (i, j) covers board x from i / px_per_mm to (i + 1) / px_per_mm.
    """
    width, height = size_mm(cfg)
    size = (round(width * px_per_mm), round(height * px_per_mm))
    return make_board(cfg).generateImage(size, marginSize=0, borderBits=1)


@dataclass(frozen=True)
class BoardView:
    """The board as found in one image."""

    ids: np.ndarray  # (N,) corner ids
    pixels: np.ndarray  # (N, 2) full-sensor pixel coordinates; integers are pixel centres
    markers: int  # ArUco markers recognised

    def __len__(self) -> int:
        return len(self.ids)


_NOTHING = BoardView(ids=np.zeros(0, dtype=int), pixels=np.zeros((0, 2)), markers=0)


class BoardFinder:
    """Finds the board's corners in images. Build once and reuse."""

    def __init__(self, cfg: BoardConfig) -> None:
        self.cfg = cfg
        self.board = make_board(cfg)
        self.object_points = corner_positions(cfg)
        marker = cv2.aruco.DetectorParameters()
        marker.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
        charuco = cv2.aruco.CharucoParameters()
        charuco.tryRefineMarkers = True
        self._detector = cv2.aruco.CharucoDetector(self.board, charuco, marker)

    def find(self, image: np.ndarray, origin: tuple[int, int] = (0, 0)) -> BoardView:
        """Board corners in a Mono8 image whose top-left pixel is `origin` on the sensor."""
        if image.ndim != 2 or image.dtype != np.uint8:
            raise BoardError("calibration images must be 8-bit greyscale")
        corners, ids, _, marker_ids = self._detector.detectBoard(image)
        markers = 0 if marker_ids is None else len(marker_ids)
        if ids is None or len(ids) == 0:
            return BoardView(ids=_NOTHING.ids, pixels=_NOTHING.pixels, markers=markers)
        pixels = np.asarray(corners, dtype=np.float64).reshape(-1, 2) + np.array(origin, float)
        return BoardView(
            ids=np.asarray(ids).reshape(-1).astype(int), pixels=pixels, markers=markers
        )
