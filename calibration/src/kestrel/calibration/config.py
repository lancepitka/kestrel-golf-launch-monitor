"""Calibration tool settings. Defaults here; overrides in config/calibrate.toml.

(The file the tool writes, config/calibration.json, is the unit's calibration. This
is how the tool is told about the board and the lenses.)
"""

import msgspec

from kestrel.protocol.config import Section, load_config


class BoardConfig(Section):
    """The ChArUco board (project notes section 9)."""

    squares: tuple[int, int] = (16, 8)  # along the long side, along the short side
    # Measure across 10 squares of the printed board and divide by 10.
    square_mm: float = 40.0
    marker_fraction: float = 0.75  # marker side / square side (30 mm in 40 mm)
    dictionary: str = "DICT_5X5_100"
    # OpenCV changed the layout of boards with an even number of rows in version 4.6.
    # Set this if the printed board was drawn by an older version.
    legacy_pattern: bool = False
    # Printed surface above the mat when the board lies flat on it: backer plus print.
    thickness_mm: float = 6.2


class LensConfig(Section):
    """Per-camera lens calibration."""

    focal_mm: float = 16.0  # nominal, the starting point for the solve
    pixel_um: float = 3.45
    # Distortion terms solved for: "none", "k1", "k1k2" or "full" (k1 k2 p1 p2 k3).
    # The lens is specified under 0.1 %, so more terms mostly fit noise.
    distortion: str = "k1"
    fix_principal_point: bool = False  # keep it at the image centre
    min_corners: int = 12  # a view showing fewer board corners is not used
    min_views: int = 6
    # A view whose own error is above this, or this many times the median, is dropped
    # and the solve repeated: a blurred or badly lit capture.
    max_view_rms_px: float = 1.0
    max_view_rms_ratio: float = 3.0
    target_rms_px: float = 0.3  # warn above this (project notes section 9)


class StereoConfig(Section):
    min_corners: int = 12  # board corners seen by both cameras in a view
    min_views: int = 4
    # Solve the lenses again together with the camera-to-camera transform, starting
    # from the per-camera answers. Off: the per-camera answers are kept as they are.
    refine_lenses: bool = False
    target_rms_px: float = 0.3


class RoomConfig(Section):
    """The room frame, from the board lying flat on the mat.

    The board's centre goes on the laser cross (where the ball rests) with its long
    centre line on the laser line. Which way round does not matter.
    """

    # The target line is the board's long axis; this says which way along it is
    # downrange: "toward_unit" (the unit hangs downrange of the ball, section 4) or
    # "away_from_unit".
    downrange: str = "toward_unit"
    # With the unit nearly overhead the rule above cannot tell. Refuse below this.
    min_unit_offset_mm: float = 100.0
    min_corners: int = 12
    strip_increment: int = 2  # the camera's OffsetY step (assumed; verify on the camera)


class CalibrateConfig(Section):
    board: BoardConfig = msgspec.field(default_factory=BoardConfig)
    lens: LensConfig = msgspec.field(default_factory=LensConfig)
    stereo: StereoConfig = msgspec.field(default_factory=StereoConfig)
    room: RoomConfig = msgspec.field(default_factory=RoomConfig)


def load(path: str | None = None) -> CalibrateConfig:
    return load_config(path, CalibrateConfig, default_name="calibrate.toml")
