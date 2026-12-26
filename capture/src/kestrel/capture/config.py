"""Capture daemon settings. Defaults here; overrides in config/capture.toml.

The brightness thresholds are guesses from the simulator until real frames exist.
"""

import msgspec

from kestrel.protocol.config import Section, load_config
from kestrel.protocol.messages import MODE_DOUBLE
from kestrel.protocol.timing import TimingConfig


class LinkConfig(Section):
    """Where the PC's analysis service finds this unit (it connects; the unit listens)."""

    # The address to listen on: "0.0.0.0" for every network, or "127.0.0.1" for this
    # computer only (the simulated rig beside the service on one PC).
    listen: str = "127.0.0.1"
    port: int = 5378
    # The pairing key the PC must prove it holds (kestrel.protocol.pairing). It may be
    # empty only while listening on this computer alone.
    key: str = ""
    status_interval_s: float = 1.0


class HardwareConfig(Section):
    # "sim": the simulated rig in kestrel.sim. "galaxy": Daheng cameras and the STM32.
    # "replay": a raw recording played back (kestrel-capture --recording).
    backend: str = "sim"
    calibration_file: str = "config/calibration.json"
    # Serial port of the control board: /dev/ttyAMA0 on the Pi (the UART on its 40-pin
    # header), or the COM port of a Nucleo's ST-LINK. Any pyserial URL works, such as
    # socket://127.0.0.1:5380. "none": there is no control board yet ([no_board] below).
    controller_port: str = ""
    controller_baud: int = 921600  # the UART link (project notes 10.5)
    controller_timeout_s: float = 0.5
    ring_seconds: float = 1.0  # how much of each camera's past is kept in memory
    camera_timeout_s: float = 0.25
    # After stopping the triggers, frames still on their way are thrown away until
    # none arrives for this long.
    drain_quiet_s: float = 0.05
    # One camera may run this many frames behind the other before its frames are
    # treated as lost.
    max_camera_lag_frames: int = 64
    # Clear a latched strobe fault and carry on without being told to. Off: an
    # overcurrent trip probably means something is wrong with the hardware.
    auto_clear_faults: bool = False


class CameraConfig(Section):
    """The Daheng cameras (project notes 10.6). Read by the "galaxy" backend only."""

    width: int = 1440
    sensor_height: int = 1080  # the full sensor, for calibration captures
    strip_height: int = 480  # rows captured per frame when measuring shots
    gain_db: float = 0.0  # to be tuned once on the real unit
    # Fixed: the camera's automatic adjustment is turned off. 15, the value the camera
    # comes with, puts darkness at about 3 counts of 255, clear of zero. Below zero:
    # leave the level as the camera has it.
    black_level: float = 15.0
    trigger_line: str = "Line2"  # input from the control board (3.3 V logic)
    exposure_out_line: str = "Line3"  # ExposureActive back to the control board
    buffer_frames: int = 64  # the driver's acquisition buffers, per camera
    # DeviceLinkThroughputLimit in bytes per second. 0: no limit. (The camera's own is
    # 300 MB/s, too low for 488 fps.) Set one only if both cameras drop frames on the Pi.
    throughput_limit_bps: int = 0


class NoBoardConfig(Section):
    """The cameras with no control board (hardware.controller_port = "none"): no triggers
    and no strobe, so they run by themselves on the light in the room. For focusing and
    aiming on the Setup page. No shots are taken."""

    rate_fps: float = 20.0
    # 0: the camera adjusts it by itself, up to the longest that this rate allows.
    exposure_us: float = 0.0
    # Below 0: the camera adjusts it by itself.
    gain_db: float = -1.0


class GrabConfig(Section):
    """Still pictures for calibration and checks (kestrel-grab)."""

    period_ms: float = 20.0  # slow triggers: the full sensor cannot keep up with 488 fps
    settle_frames: int = 5  # frames thrown away after the triggers start
    average: int = 4  # frames averaged into each picture
    timeout_s: float = 2.0  # give up if a camera delivers nothing for this long


class ReadyConfig(Section):
    """Finding a ball at rest on the mat."""

    placement_mm: float = 60.0  # the ball may sit this far from the calibrated rest point
    min_contrast_dn: float = 40.0  # the ball is at least this much brighter than the mat,
    mat_sigmas: float = 5.0  # and at least this many times the mat's own unevenness
    search_every: int = 8  # look for a ball on every Nth frame while there is none
    settle_ms: float = 250.0  # the ball must stay put this long before a shot is accepted
    still_px: float = 1.5
    reference_frames: int = 8  # frames averaged into the picture of the ball at rest


class ImpactConfig(Section):
    """Noticing that the ball at rest has been disturbed. Checked on every frame."""

    roi_scale: float = 1.25  # half-size of the watched square, in ball radii
    subsample: int = 2
    change_dn: float = 30.0  # a pixel has changed if it differs from the reference by this
    trigger_fraction: float = 0.15  # changed pixels, as a fraction of the square


class ShotConfig(Section):
    """Cutting a shot out of the ring buffers."""

    pre_impact_ms: float = 30.0
    post_impact_ms: float = 60.0
    crop_px: int = 128  # smallest crop around the ball
    crop_margin_px: int = 28  # kept clear around the ball images in a crop
    max_crop_px: int = 420  # a crop is never wider than this
    rest_frames: int = 3  # frames of the ball at rest sent with the shot
    background_frames: int = 4  # pre-shot frames averaged into the background crop
    track_scale: int = 4  # the ball is followed on frames reduced by this factor
    track_threshold_dn: float = 25.0  # brighter than the pre-shot frame by this = ball
    min_move_mm: float = 50.0  # a ball image this far from the rest point is in flight
    gone_frames: int = 3  # frames with nothing in view before the shot is closed early
    keep_last: int = 5  # bundles kept in memory after sending


class ClubCropConfig(Section):
    """The club head on its way to the ball, sent with the shot for club data (shot.py).

    For each camera: the ground the head comes through, in the last frames before
    impact, reduced, and the same ground before the swing. Not sent for a putt.
    """

    enabled: bool = True
    frames: int = 8  # frames before impact that are looked at
    max_sent: int = 4  # of those showing the club, at most this many go in, spread out
    # The picture of the ground before the swing: the mean of `ground_frames` frames
    # from `ground_ms` before impact, when the club is still far away on its way down.
    ground_ms: float = 100.0
    ground_frames: int = 4
    scale: int = 2  # sent reduced by this factor each way
    reach_mm: float = 300.0  # the area starts this far uprange of the ball,
    ahead_mm: float = 30.0  # ends this far past it,
    half_width_mm: float = 110.0  # and is this wide to each side of it
    # A frame goes in only if the club is in it: at least `min_changed_px` reduced
    # pixels differ from the pre-swing picture by more than `threshold_dn`. By the
    # same measure, nothing is sent if something was already moving in that picture.
    threshold_dn: float = 8.0
    min_changed_px: int = 60


class PuttConfig(Section):
    """Putting mode (project notes 10.4): one flash, and a longer, thinner shot."""

    post_impact_ms: float = 600.0  # a putt is followed this long, or until it leaves both views
    frame_stride: int = 8  # after impact, every Nth frame goes into the bundle


class RecordConfig(Section):
    """Keeping the raw strips around each shot, for regression tests (record.py)."""

    enabled: bool = False
    folder: str = "captures/raw"
    pre_ms: float = 40.0  # kept before impact; at least shot.pre_impact_ms
    post_ms: float = 10.0  # kept after the shot is closed
    disturbances: bool = False  # also record when the ball was disturbed but not struck
    max_frames: int = 160  # per camera in one recording (220 MB); a slow putt is cut short
    # Recording stops when the folder holds this much. A shot is about 75 MB.
    max_total_mb: float = 2000.0


class ClipConfig(Section):
    """The impact replay clip sent to the PC after each shot (clip.py)."""

    enabled: bool = True
    camera: int = 0
    scale: int = 2  # the strip is reduced by this much each way
    pre_frames: int = 8  # before impact: the ball at rest and the club arriving
    post_frames: int = 16  # at least this many after impact, for the follow-through
    max_frames: int = 32  # a longer shot (a putt) is thinned to every Nth frame
    wait_s: float = 0.3  # how long to wait for the last frames before giving up


class ReplayConfig(Section):
    """Playing a raw recording back through the daemon (backends/replay.py)."""

    lead_s: float = 0.5  # the first frame is repeated this long: the ball lying still
    tail_s: float = 0.1  # the last frame is repeated this long
    speed: float = 1.0  # below 1: slower than it happened, for a slow computer
    # The recording to play when none is named on the command line: lets the service on
    # a Pi with no cameras run on one (backend = "replay").
    recording: str = ""
    loop: bool = False  # play it again and again, instead of stopping after one shot


class LightsConfig(Section):
    """The laser and the red and green LED strips, driven by the Pi (lights.py)."""

    # "auto": the Pi's pins on a Raspberry Pi 5, nothing elsewhere. "pi": the Pi's pins.
    # "none": drive nothing.
    driver: str = "auto"
    # "until_ready": on until a ball is ready to hit, then off. "on": always on while
    # the daemon runs. "off": never.
    laser: str = "until_ready"
    brightness_percent: float = 100.0  # of the strip that is lit
    pwm_hz: int = 1000


class ModeConfig(Section):
    """Choosing the flash mode (project notes 10.4)."""

    default: str = MODE_DOUBLE
    # Club names or ids from the golf simulator that get one flash per frame. Compared
    # without regard to case. OpenGolfSim's ids are not confirmed yet.
    single_flash_clubs: tuple[str, ...] = ("PW", "GW", "AW", "SW", "LW", "CHIP")
    putt_clubs: tuple[str, ...] = ("PT", "PUTTER", "PUTT")


class CaptureConfig(Section):
    link: LinkConfig = msgspec.field(default_factory=LinkConfig)
    hardware: HardwareConfig = msgspec.field(default_factory=HardwareConfig)
    camera: CameraConfig = msgspec.field(default_factory=CameraConfig)
    no_board: NoBoardConfig = msgspec.field(default_factory=NoBoardConfig)
    grab: GrabConfig = msgspec.field(default_factory=GrabConfig)
    timing: TimingConfig = msgspec.field(default_factory=TimingConfig)
    ready: ReadyConfig = msgspec.field(default_factory=ReadyConfig)
    impact: ImpactConfig = msgspec.field(default_factory=ImpactConfig)
    shot: ShotConfig = msgspec.field(default_factory=ShotConfig)
    modes: ModeConfig = msgspec.field(default_factory=ModeConfig)
    putt: PuttConfig = msgspec.field(default_factory=PuttConfig)
    club: ClubCropConfig = msgspec.field(default_factory=ClubCropConfig)
    record: RecordConfig = msgspec.field(default_factory=RecordConfig)
    clip: ClipConfig = msgspec.field(default_factory=ClipConfig)
    replay: ReplayConfig = msgspec.field(default_factory=ReplayConfig)
    lights: LightsConfig = msgspec.field(default_factory=LightsConfig)


def load(path: str | None = None) -> CaptureConfig:
    return load_config(path, CaptureConfig, default_name="capture.toml")
