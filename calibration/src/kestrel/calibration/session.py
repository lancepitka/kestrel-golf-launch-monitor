"""A calibration capture session: a folder of full-frame images and a note of the cameras.

    session.json              the two cameras: serial, sensor size, and optionally the
                              capture strip they are set to
    view_000_cam0.png         the board tilted and raised, seen by camera 0
    view_000_cam1.png         the same moment, camera 1 (a view may have only one)
    ...
    room_cam0.png             the board lying flat on the mat, centred on the laser cross
    room_cam1.png

Images are 8-bit greyscale PNGs of the full sensor. The simulator writes this layout
(`kestrel-sim calibration-session`); the capture tool for the real cameras will too.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import cv2
import msgspec
import numpy as np

SESSION_FILE = "session.json"
SESSION_VERSION = 1
_VIEW = re.compile(r"view_(\d+)_cam([01])\.png$")


class SessionError(ValueError):
    pass


class CameraInfo(msgspec.Struct, kw_only=True):
    serial: str
    image_size: tuple[int, int]  # width, height of the full sensor
    strip_height: int = 480
    # The OffsetY the camera will capture shots with, if that is already settled.
    # Left out, the solve centres the strip on the target line.
    strip_offset_y: int | None = None


class SessionInfo(msgspec.Struct, kw_only=True):
    cameras: list[CameraInfo]  # camera 0 (left of the target line), camera 1
    version: int = SESSION_VERSION
    notes: str = ""


def read_image(path: Path) -> np.ndarray:
    """An 8-bit greyscale image. (Not cv2.imread: it cannot open every Windows path.)"""
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except OSError as exc:
        raise SessionError(f"cannot read {path}: {exc}") from exc
    image = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise SessionError(f"{path} is not an image this tool can read")
    return image


def write_image(path: Path, image: np.ndarray) -> None:
    ok, data = cv2.imencode(path.suffix, image)
    if not ok:
        raise SessionError(f"cannot encode {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    data.tofile(path)


@dataclass
class Session:
    folder: Path
    info: SessionInfo

    @classmethod
    def create(cls, folder: str | Path, info: SessionInfo) -> "Session":
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / SESSION_FILE).write_bytes(msgspec.json.format(msgspec.json.encode(info)))
        return cls(folder=folder, info=info)

    @classmethod
    def load(cls, folder: str | Path) -> "Session":
        folder = Path(folder)
        try:
            info = msgspec.json.decode((folder / SESSION_FILE).read_bytes(), type=SessionInfo)
        except FileNotFoundError as exc:
            raise SessionError(f"{folder} is not a calibration session: no {SESSION_FILE}") from exc
        except msgspec.MsgspecError as exc:
            raise SessionError(f"{folder / SESSION_FILE}: {exc}") from exc
        if info.version != SESSION_VERSION:
            raise SessionError(f"session version {info.version} is not supported")
        if len(info.cameras) != 2:
            raise SessionError(f"expected 2 cameras in {SESSION_FILE}, found {len(info.cameras)}")
        if info.cameras[0].image_size != info.cameras[1].image_size:
            raise SessionError("the two cameras must have the same sensor size")
        return cls(folder=folder, info=info)

    @property
    def image_size(self) -> tuple[int, int]:
        return tuple(self.info.cameras[0].image_size)

    def view_path(self, number: int, camera: int) -> Path:
        return self.folder / f"view_{number:03d}_cam{camera}.png"

    def room_path(self, camera: int) -> Path:
        return self.folder / f"room_cam{camera}.png"

    def views(self) -> dict[int, dict[int, Path]]:
        """{view number: {camera: image file}} for the views on disk."""
        found: dict[int, dict[int, Path]] = {}
        for path in sorted(self.folder.iterdir()):
            match = _VIEW.match(path.name)
            if match:
                found.setdefault(int(match.group(1)), {})[int(match.group(2))] = path
        return found

    def read(self, path: Path) -> np.ndarray:
        image = read_image(path)
        width, height = self.image_size
        if image.shape != (height, width):
            raise SessionError(
                f"{path.name} is {image.shape[1]} x {image.shape[0]}; the session's cameras "
                f"are {width} x {height}. Calibration images must be the full sensor."
            )
        return image
