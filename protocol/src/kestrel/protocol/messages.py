"""Pi <-> PC messages (project notes 10.8).

Every message is a JSON header with a `type` tag and a `version` of [major, minor].
Both ends reject a major version they don't know. Image data travels as raw bytes
after the header (see framing.py); a crop refers to its pixels by offset and length
into that payload area.

All pixel coordinates are full-sensor coordinates (1440 x 1080), with the strip's
OffsetY already added, so the calibration applies directly.
"""

from typing import Any

import msgspec

PROTOCOL_VERSION: tuple[int, int] = (1, 0)

# Shot modes. The capture daemon chooses the mode; the analysis follows it.
MODE_DOUBLE = "double"  # two flashes per frame
MODE_SINGLE = "single"  # one flash per frame
MODE_PUTT = "putt"
MODES = (MODE_DOUBLE, MODE_SINGLE, MODE_PUTT)

CROP_BALL = "ball"
CROP_CLUB = "club"
# The same camera's view of the ball's flight path just before the shot, averaged over
# a few frames: mat only, apart from the ball at rest. The analysis subtracts it so the
# mat's texture does not disturb the ball fit. One per camera, on the frame it came from.
CROP_BACKGROUND = "background"


class _Msg(msgspec.Struct, kw_only=True):
    version: tuple[int, int] = PROTOCOL_VERSION


class Timing(msgspec.Struct, kw_only=True, frozen=True):
    """Strobe and exposure timing for a shot. Offsets are from the camera trigger edge."""

    period_us: float
    exposure_us: float
    flash_offsets_us: tuple[float, ...]  # one entry per flash in a frame
    flash_width_us: float

    def trigger_time_s(self, frame_index: int) -> float:
        """Time of a frame's trigger edge. Frame 0's trigger is time zero."""
        return frame_index * self.period_us * 1e-6

    def flash_times_s(self, frame_index: int) -> tuple[float, ...]:
        """Mid-point of each flash in a frame: the instant a ball image represents."""
        t0 = frame_index * self.period_us
        return tuple(
            (t0 + offset + self.flash_width_us / 2) * 1e-6 for offset in self.flash_offsets_us
        )


class Crop(msgspec.Struct, kw_only=True, frozen=True):
    kind: str  # CROP_BALL, CROP_CLUB or CROP_BACKGROUND
    x: int  # left column, full-sensor coordinates
    y: int  # top row, full-sensor coordinates
    w: int
    h: int
    offset: int  # byte offset of the pixels in the payload area
    length: int  # w * h for Mono8


class Frame(msgspec.Struct, kw_only=True):
    frame_index: int  # STM32 trigger counter; the trigger time is frame_index * period
    frame_id: int  # camera FrameID
    timestamp_ns: int  # camera timestamp
    exposure_delay_us: float | None = None  # measured trigger-to-exposure delay
    crops: list[Crop] = []


class CameraFrames(msgspec.Struct, kw_only=True):
    camera: int  # index into the calibration file's camera list
    serial: str
    frames: list[Frame] = []


class Hello(_Msg, kw_only=True, tag="hello"):
    software_version: str
    camera_serials: list[str]
    calibration_id: str = ""


class Status(_Msg, kw_only=True, tag="status"):
    ready: bool
    ball_detected: bool
    fps: float = 0.0
    dropped_frames: int = 0
    controller_faults: int = 0  # kestrel.protocol.controller.Fault bits
    mode: str = MODE_DOUBLE


class Shot(_Msg, kw_only=True, tag="shot"):
    shot_id: str
    mode: str
    timing: Timing
    cameras: list[CameraFrames]
    calibration_id: str = ""
    captured_at: str = ""  # ISO 8601, UTC
    pixel_format: str = "Mono8"
    # Free-form extras. The simulator stores the ground truth under meta["truth"];
    # the analysis must not read it.
    meta: dict[str, Any] = {}


class Replay(_Msg, kw_only=True, tag="replay"):
    """A short downsampled clip for the impact replay. The payload is n_frames * w * h."""

    shot_id: str
    camera: int
    width: int
    height: int
    n_frames: int
    fps: float


class SetMode(_Msg, kw_only=True, tag="set_mode"):
    """PC -> Pi. `club` is what the golf simulator reported; `mode` may be "" for automatic."""

    club: str = ""
    mode: str = ""


class Config(_Msg, kw_only=True, tag="config"):
    """PC -> Pi. Capture settings to change at run time."""

    values: dict[str, Any] = {}


Message = Hello | Status | Shot | Replay | SetMode | Config
