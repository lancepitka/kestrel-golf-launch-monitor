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

# 1.1: where a replay clip lies and its timing. 1.2: reduced crops, and the club's approach.
# 1.3: setup mode (stills of the full sensor), installing a calibration, more in Status.
# 1.4: the capture unit's software sent from the PC (update_begin, update_chunk,
# update_commit), and Status.update.
PROTOCOL_VERSION: tuple[int, int] = (1, 4)
SETUP_SINCE: tuple[int, int] = (1, 3)  # a peer older than this knows no setup messages
UPDATE_SINCE: tuple[int, int] = (1, 4)  # nor, older than this, any update messages

# Shot modes. The capture daemon chooses the mode; the analysis follows it.
MODE_DOUBLE = "double"  # two flashes per frame
MODE_SINGLE = "single"  # one flash per frame
MODE_PUTT = "putt"
MODES = (MODE_DOUBLE, MODE_SINGLE, MODE_PUTT)

# What the capture daemon is doing (Status.state).
STATE_CAPTURE = "capture"  # watching the mat for shots
STATE_SETUP = "setup"  # setup mode: sending stills of the full sensor, no shots
STATE_NO_BOARD = "no_board"  # it has no control board: setup mode only
STATE_UNCALIBRATED = "uncalibrated"  # it has no calibration file: setup mode only

# Where the capture unit is with a software update (UpdateReport.state).
UPDATE_IDLE = "idle"
UPDATE_RECEIVING = "receiving"  # the bundle is arriving
UPDATE_INSTALLING = "installing"  # it is being checked and unpacked
UPDATE_RESTARTING = "restarting"  # it is installed; the daemon is about to restart into it
UPDATE_FAILED = "failed"  # see UpdateReport.error; the running release is untouched

CROP_BALL = "ball"
CROP_CLUB = "club"
# The same camera's view of the ball's flight path just before the shot, averaged over
# a few frames: mat only, apart from the ball at rest. The analysis subtracts it so the
# mat's texture does not disturb the ball fit. One per camera, on the frame it came from.
CROP_BACKGROUND = "background"
# The ground the club head comes through on its way to the ball, in the last frames
# before impact (CROP_CLUB, reduced: see Crop.scale), and the same ground before the
# swing (CROP_CLUB_BACKGROUND, one per camera, on the bundle's first frame though it
# was taken earlier). All of one camera's cover the same area.
CROP_CLUB_BACKGROUND = "club_background"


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
    kind: str  # CROP_BALL, CROP_BACKGROUND, CROP_CLUB or CROP_CLUB_BACKGROUND
    x: int  # left column, full-sensor coordinates
    y: int  # top row, full-sensor coordinates
    w: int
    h: int
    offset: int  # byte offset of the pixels in the payload area
    length: int  # w * h for Mono8
    # Sensor pixels per crop pixel, each way. A reduced crop covers w * scale by
    # h * scale sensor pixels from (x, y), and each of its pixels is the mean of a block.
    scale: int = 1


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


class UpdateReport(msgspec.Struct, kw_only=True, frozen=True):
    """The capture unit's installed software, and how an update is going (Status.update)."""

    # Started by the kestrel launcher from an installed release, so the PC can update
    # it. False for a daemon run by hand from a source tree.
    managed: bool = False
    release: str = ""  # the installed release that is running
    state: str = UPDATE_IDLE  # one of the UPDATE_ constants
    incoming: str = ""  # the release being received or installed
    transfer: str = ""  # UpdateBegin.transfer of the bundle that `state` is about
    received: int = 0  # bytes of it so far
    size: int = 0
    # Why the last update was refused or failed. Also set when the launcher went back
    # to the release before, because the new one did not reach the PC.
    error: str = ""


class Status(_Msg, kw_only=True, tag="status"):
    ready: bool
    ball_detected: bool
    fps: float = 0.0
    dropped_frames: int = 0
    controller_faults: int = 0  # kestrel.protocol.controller.Fault bits
    mode: str = MODE_DOUBLE
    state: str = STATE_CAPTURE  # one of STATE_... above
    calibration_id: str = ""  # the calibration the daemon is using now; "" if none
    error: str = ""  # why the last setup request or calibration could not be acted on
    # Counters and readings for the Setup page's health panel: free-form, for people.
    stats: dict[str, Any] = {}
    update: UpdateReport | None = None  # None from a daemon older than protocol 1.4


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
    """A short reduced clip of a shot, for people to watch. Sent after the shot.

    The payload is n_frames * width * height bytes of Mono8, frame after frame.
    """

    shot_id: str
    camera: int
    width: int
    height: int
    n_frames: int
    fps: float  # frames of the clip per second of what happened
    x: int = 0  # the clip's top left corner, full-sensor coordinates
    y: int = 0
    scale: int = 1  # sensor pixels per clip pixel, each way
    first_frame: int = 0  # trigger counter of the clip's first frame
    stride: int = 1  # captured frames from one clip frame to the next
    impact: int = 0  # which frame of the clip is the frame of impact


class CameraStill(msgspec.Struct, kw_only=True, frozen=True):
    camera: int  # 0 or 1, in the order of Hello.camera_serials
    serial: str
    width: int
    height: int
    offset_y: int  # sensor row of the picture's first row: 0 for the full sensor
    frame_id: int
    offset: int  # byte offset of the pixels in the payload area
    length: int  # width * height for Mono8; 0 if the camera delivered nothing in time


class Still(_Msg, kw_only=True, tag="still"):
    """Pi -> PC, in setup mode: one frame from each camera, taken at about the same time.

    The triggers run slowly with one flash per frame. The payload is each camera's
    pixels, Mono8, one after the other.
    """

    sequence: int  # counts the stills of one stay in setup mode, from 1
    cameras: list[CameraStill]
    timing: Timing


class Setup(_Msg, kw_only=True, tag="setup"):
    """PC -> Pi. Go into setup mode, change how it runs, or go back to watching for shots.

    In setup mode the cameras deliver the full sensor and no shots are taken.
    """

    active: bool
    rate_hz: float = 4.0  # stills sent per second
    # What the Setup page is waiting to see ("views 7", "room", "mat", "balls"). The
    # daemon only logs it; the simulated rig puts that in front of its cameras.
    expecting: str = ""


class InstallCalibration(_Msg, kw_only=True, tag="install_calibration"):
    """PC -> Pi. Use this calibration from now on and keep it for the next start.

    The daemon answers with a Status: its calibration_id is this one if it worked,
    and otherwise `error` says why not.
    """

    calibration_id: str
    document: str  # the calibration file's text (calibfile.dumps)


class UpdateBegin(_Msg, kw_only=True, tag="update_begin"):
    """PC -> Pi. A software bundle for the capture unit follows, in UpdateChunk messages.

    The daemon reports how it is going in Status.update. An UpdateBegin while another
    bundle is arriving starts again from nothing.
    """

    release: str  # the bundle's version
    size: int  # bytes
    sha256: str  # of the whole bundle, in hex
    # Any text, new for each attempt. The daemon repeats it in Status.update, so the
    # PC can tell a report on this attempt from one on an earlier attempt.
    transfer: str = ""


class UpdateChunk(_Msg, kw_only=True, tag="update_chunk"):
    """PC -> Pi. The frame's payload is the bundle's bytes from `offset`. Sent in order."""

    release: str
    offset: int


class UpdateCommit(_Msg, kw_only=True, tag="update_commit"):
    """PC -> Pi. The whole bundle has been sent: check it, install it, restart into it.

    The daemon installs the release beside the one that is running and restarts. If
    the new one has not said hello to the PC within the launcher's time limit, the
    launcher goes back to the release before, which then reports the failure.
    """

    release: str


class SetMode(_Msg, kw_only=True, tag="set_mode"):
    """PC -> Pi. `club` is what the golf simulator reported; `mode` may be "" for automatic."""

    club: str = ""
    mode: str = ""


class Config(_Msg, kw_only=True, tag="config"):
    """PC -> Pi. Capture settings to change at run time."""

    values: dict[str, Any] = {}


Message = (
    Hello
    | Status
    | Shot
    | Replay
    | Still
    | Setup
    | InstallCalibration
    | UpdateBegin
    | UpdateChunk
    | UpdateCommit
    | SetMode
    | Config
)
