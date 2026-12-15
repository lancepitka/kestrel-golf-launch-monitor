"""Calibration file schema (project notes 10.11). Stored as JSON.

Lengths are millimetres. Pixel quantities are in full-sensor coordinates.

Transforms:
    x_cam0 = room_R @ x_room + room_t        room frame -> camera 0
    x_cam1 = stereo_R @ x_cam0 + stereo_T    camera 0 -> camera 1

Camera 0 stands in for the "unit frame": the stereo pair stays valid if the unit is
bumped, and only room_R / room_t need solving again.
"""

import os
from pathlib import Path

import msgspec

SCHEMA_VERSION = 1

Mat3 = list[list[float]]


class CameraCalibration(msgspec.Struct, kw_only=True):
    serial: str
    image_size: tuple[int, int]  # width, height of the full sensor
    K: Mat3
    dist: list[float]  # OpenCV order: k1, k2, p1, p2, k3
    strip_offset_y: int  # OffsetY of the capture strip
    strip_height: int = 480


class Calibration(msgspec.Struct, kw_only=True):
    calibration_id: str
    created: str  # ISO 8601 date
    cameras: list[CameraCalibration]  # exactly two
    stereo_R: Mat3
    stereo_T: list[float]
    room_R: Mat3
    room_t: list[float]
    schema_version: int = SCHEMA_VERSION
    square_mm: float | None = None  # measured ChArUco square size
    rms_px: dict[str, float] = {}  # reprojection errors from the solve
    notes: str = ""


class CalibrationError(ValueError):
    pass


def loads(data: bytes | str) -> Calibration:
    try:
        cal = msgspec.json.decode(data, type=Calibration)
    except msgspec.MsgspecError as exc:
        raise CalibrationError(f"not a valid calibration file: {exc}") from exc
    if cal.schema_version != SCHEMA_VERSION:
        raise CalibrationError(
            f"calibration schema version {cal.schema_version} is not supported "
            f"(this build reads version {SCHEMA_VERSION})"
        )
    if len(cal.cameras) != 2:
        raise CalibrationError(f"expected 2 cameras, found {len(cal.cameras)}")
    return cal


def dumps(cal: Calibration) -> bytes:
    return msgspec.json.format(msgspec.json.encode(cal), indent=2)


def load(path: str | Path) -> Calibration:
    return loads(Path(path).read_bytes())


def save(cal: Calibration, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dumps(cal))
    return path


HISTORY_DIR = "calibration-history"


def install(cal: Calibration, path: str | Path) -> Path | None:
    """Write `cal` as the calibration in use, keeping the one it replaces.

    The file there before, if it holds another calibration, is copied into a
    `calibration-history` folder beside it under its own id. Returns where it went.
    The new file appears whole or not at all.
    """
    path = Path(path)
    kept = None
    if path.is_file():
        try:
            old_id = load(path).calibration_id
        except (CalibrationError, OSError):
            old_id = "unreadable"
        if old_id != cal.calibration_id:
            history = path.parent / HISTORY_DIR
            history.mkdir(parents=True, exist_ok=True)
            kept = history / f"{_plain(old_id)}.json"
            kept.write_bytes(path.read_bytes())
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".new")
    fresh.write_bytes(dumps(cal))
    os.replace(fresh, path)
    return kept


def _plain(name: str) -> str:
    """A file name from a calibration id, which may have come off the network."""
    cleaned = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)[:80].lstrip(".")
    return cleaned or "calibration"
