"""Shot bundle: a SHOT message together with its image patches.

The bundle is what the Pi sends for each shot and what the analysis consumes. Saved
to disk as a `.kshot` file it is byte-for-byte the frame that went over the wire, so
any saved shot can be re-analysed later.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import framing
from .messages import CameraFrames, Crop, Frame, Shot, Timing


class BundleError(ValueError):
    """The bundle's header and payload do not agree."""


@dataclass
class ShotBundle:
    shot: Shot
    payload: bytes | memoryview

    def patch(self, crop: Crop) -> np.ndarray:
        """The crop's pixels as a read-only (h, w) uint8 array. No copy is made."""
        return np.frombuffer(
            self.payload, dtype=np.uint8, count=crop.length, offset=crop.offset
        ).reshape(crop.h, crop.w)

    def validate(self) -> None:
        if self.shot.pixel_format != "Mono8":
            raise BundleError(f"unsupported pixel format {self.shot.pixel_format!r}")
        size = len(self.payload)
        for cam in self.shot.cameras:
            for frame in cam.frames:
                for crop in frame.crops:
                    if (
                        crop.scale < 1
                        or crop.w <= 0
                        or crop.h <= 0
                        or crop.length != crop.w * crop.h
                    ):
                        raise BundleError(f"crop {crop} has an inconsistent size")
                    if crop.offset < 0 or crop.offset + crop.length > size:
                        raise BundleError(f"crop {crop} runs outside the {size} byte payload")

    def to_bytes(self) -> bytes:
        return framing.encode_frame(self.shot, self.payload)

    @classmethod
    def from_message(cls, message: object, payload: bytes | memoryview) -> "ShotBundle":
        if not isinstance(message, Shot):
            raise BundleError(f"expected a SHOT message, got {type(message).__name__}")
        bundle = cls(message, payload)
        bundle.validate()
        return bundle

    @classmethod
    def from_bytes(cls, data: bytes | memoryview) -> "ShotBundle":
        return cls.from_message(*framing.decode_frame(data))

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.to_bytes())
        return path

    @classmethod
    def load(cls, path: str | Path) -> "ShotBundle":
        return cls.from_bytes(Path(path).read_bytes())


@dataclass
class BundleBuilder:
    """Assembles a bundle frame by frame."""

    shot_id: str
    mode: str
    timing: Timing
    serials: tuple[str, ...]
    calibration_id: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    captured_at: str = ""

    def __post_init__(self) -> None:
        self._cameras = [
            CameraFrames(camera=i, serial=serial) for i, serial in enumerate(self.serials)
        ]
        self._payload = bytearray()

    def add_frame(
        self,
        camera: int,
        *,
        frame_index: int,
        frame_id: int,
        timestamp_ns: int,
        exposure_delay_us: float | None = None,
    ) -> Frame:
        frame = Frame(
            frame_index=frame_index,
            frame_id=frame_id,
            timestamp_ns=timestamp_ns,
            exposure_delay_us=exposure_delay_us,
        )
        self._cameras[camera].frames.append(frame)
        return frame

    def add_crop(
        self, frame: Frame, kind: str, x: int, y: int, pixels: np.ndarray, scale: int = 1
    ) -> Crop:
        """Append a patch. `x`, `y` are the patch's top-left in full-sensor coordinates.

        `scale`: sensor pixels per pixel of the patch, for a patch that was reduced.
        """
        if pixels.ndim != 2 or pixels.dtype != np.uint8:
            raise BundleError("patches must be 2-D uint8 (Mono8)")
        h, w = pixels.shape
        crop = Crop(
            kind=kind,
            x=int(x),
            y=int(y),
            w=w,
            h=h,
            offset=len(self._payload),
            length=w * h,
            scale=int(scale),
        )
        self._payload += np.ascontiguousarray(pixels).tobytes()
        frame.crops.append(crop)
        return crop

    def build(self) -> ShotBundle:
        shot = Shot(
            shot_id=self.shot_id,
            mode=self.mode,
            timing=self.timing,
            cameras=self._cameras,
            calibration_id=self.calibration_id,
            captured_at=self.captured_at or datetime.now(UTC).isoformat(timespec="milliseconds"),
            meta=self.meta,
        )
        bundle = ShotBundle(shot, bytes(self._payload))
        bundle.validate()
        return bundle
