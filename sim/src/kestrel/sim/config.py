"""Simulator settings. Defaults here; overrides in config/sim.toml.

The geometry defaults are the nominal design from project notes sections 3 and 4.
Optical and sensor values (albedos, noise, blur) are guesses until real frames
exist; they are settings so they can be matched to the hardware later.
"""

import msgspec

from kestrel.protocol.config import Section, load_config
from kestrel.protocol.timing import TimingConfig


class RigConfig(Section):
    """Nominal geometry of the ceiling unit."""

    baseline_mm: float = 300.0  # camera spacing across the target line
    height_mm: float = 2700.0  # lens above the mat
    downrange_mm: float = 450.0  # camera line ahead of the ball
    pitch_deg: float = 6.0  # downrange edge up; cameras look back toward the golfer
    focal_mm: float = 16.0
    pixel_um: float = 3.45
    sensor_px: tuple[int, int] = (1440, 1080)
    strip_height: int = 480
    serials: tuple[str, str] = ("SIM-CAM0", "SIM-CAM1")


class RigErrorConfig(Section):
    """How far the simulated unit differs from nominal. Drawn once from `seed`.

    The renderer uses the perturbed rig as ground truth, so anything that assumes
    the nominal geometry instead of a calibration is caught.
    """

    seed: int = 7
    position_mm: float = 3.0  # std of each camera's position error, per axis
    rotation_deg: float = 0.4  # std of each camera's mounting rotation, per axis
    focal_pct: float = 0.5
    principal_px: float = 6.0
    k1: float = -0.02  # radial distortion; the lens is specified under 0.1 %


class CameraConfig(Section):
    exposure_delay_us: float = 12.85  # trigger edge to exposure start
    exposure_jitter_us: float = 3.9  # up to one sensor row
    # A simulated camera holds this many frames for a reader that has fallen behind,
    # then loses the oldest. The real camera's and driver's depth is not known yet.
    buffer_frames: int = 64


class RenderConfig(Section):
    # Brightness, in 8-bit counts, of a white matte surface square to the light at
    # the ball's rest point, from one flash.
    flash_level_dn: float = 200.0
    ball_albedo: float = 0.85
    marker_albedo: float = 0.08  # ink
    specular: float = 0.35  # gloss highlight strength, as a fraction of flash_level_dn
    shininess: float = 60.0
    mat_albedo: float = 0.15
    mat_texture: float = 0.3  # relative contrast of the mat's grain
    mat_grain_mm: float = 3.0
    # Strobe footprint on the mat (Gaussian), centred downrange of the ball.
    beam_centre_x_mm: float = 166.0
    beam_sigma_x_mm: float = 450.0
    beam_sigma_y_mm: float = 300.0
    # LED cluster position relative to the midpoint between the cameras.
    light_offset_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    ambient_dn: float = 2.0  # room light that gets through the filter, per exposure
    psf_sigma_px: float = 0.7  # lens blur
    supersample: int = 2  # samples per pixel edge
    motion_samples: int = 3  # sub-steps across one flash
    electrons_per_dn: float = 10.0  # sets the shot noise
    read_noise_dn: float = 1.0


class BundleConfig(Section):
    """How the simulator cuts a shot into the bundle the capture daemon would send."""

    pre_impact_ms: float = 30.0
    post_impact_ms: float = 60.0
    crop_px: int = 128  # ball crops are at least this size; wider if two flash images need it
    rest_frames: int = 3  # frames of the resting ball kept before impact
    centre_jitter_px: float = 4.0  # how roughly the capture daemon centres a crop
    background_frames: int = 4  # pre-shot frames averaged into the background crop; 0 = none
    # Putting: the bundle covers this long after impact and holds every Nth frame.
    putt_post_impact_ms: float = 600.0
    putt_frame_stride: int = 8


class ClubConfig(Section):
    """The simulator's club head (kestrel.sim.club). Its shape and brightness are guesses."""

    length_mm: float = 95.0  # heel to toe
    depth_mm: float = 40.0  # face to back, as seen from above
    top_mm: float = 40.0  # height of the top of the head above the mat at impact
    albedo: float = 0.3
    shaft_mm: float = 11.0  # width of the shaft; 0 = none
    shaft_albedo: float = 0.45
    lie_deg: float = 60.0
    handed: str = "right"
    # Dot stickers along the top line, for club measurements.
    dots: int = 2
    dot_mm: float = 10.0  # diameter
    dot_spacing_mm: float = 50.0
    dot_setback_mm: float = 10.0  # behind the face
    dot_albedo: float = 0.9
    # Ball speed / head speed, and the share of its speed the head keeps after impact.
    smash: float = 1.4
    follow_fraction: float = 0.7
    putt_smash: float = 1.7
    putt_follow_fraction: float = 0.9
    putt_follow_mm: float = 250.0  # a putter stops this far past the ball


class PuttConfig(Section):
    """A putt in the simulator: a ball rolling on the mat."""

    # How fast the roll slows the ball. About 0.55 on a green of stimp 10; a hitting
    # mat is probably slower (a higher number). To be measured on the real mat.
    roll_decel_mps2: float = 0.6


class SessionConfig(Section):
    """What happens on the simulated mat while the capture daemon runs against it.

    kind:
        "range"  a ball is put down, struck after `address_s`, and replaced, over and over
        "idle"   one ball is put down and left alone
        "empty"  nothing is put on the mat
    """

    kind: str = "range"
    first_ball_s: float = 1.0  # after the triggers start
    address_s: float = 3.0  # the ball lies still this long before it is struck
    between_s: float = 3.0  # from a shot to the next ball
    shots: int = 0  # stop after this many; 0 = keep going
    place_error_mm: float = 8.0  # how far from the rest point a ball may be put down
    speed_mps: tuple[float, float] = (40.0, 75.0)  # used with two flashes per frame
    slow_speed_mps: tuple[float, float] = (8.0, 34.0)  # used with one flash per frame
    vla_deg: tuple[float, float] = (6.0, 28.0)
    hla_deg: tuple[float, float] = (-6.0, 6.0)
    spin_rpm: tuple[float, float] = (1500.0, 8000.0)
    club: bool = True  # each shot is drawn with a club head (the [club] section)
    seed: int = 1


class BoardViewConfig(Section):
    """The calibration captures: how the board is held up to the cameras, and its print."""

    views: int = 20  # tilted and raised views, each seen by both cameras
    tilt_deg: tuple[float, float] = (20.0, 40.0)  # project notes section 9
    height_mm: tuple[float, float] = (200.0, 400.0)  # board centre above the mat
    yaw_deg: float = 25.0  # turned in its own plane by up to this, either way
    centre_x_mm: float = 166.0  # where the cameras look, downrange of the ball
    spread_x_mm: float = 150.0
    spread_y_mm: float = 80.0
    paper_albedo: float = 0.8
    toner_albedo: float = 0.05
    margin_mm: float = 20.0  # white border around the pattern
    texture_px_per_mm: float = 4.0
    prefilter_px: float = 0.5  # blur standing in for the sensor pixel's own area


class SimConfig(Section):
    rig: RigConfig = msgspec.field(default_factory=RigConfig)
    rig_errors: RigErrorConfig = msgspec.field(default_factory=RigErrorConfig)
    timing: TimingConfig = msgspec.field(default_factory=TimingConfig)
    camera: CameraConfig = msgspec.field(default_factory=CameraConfig)
    render: RenderConfig = msgspec.field(default_factory=RenderConfig)
    bundle: BundleConfig = msgspec.field(default_factory=BundleConfig)
    putt: PuttConfig = msgspec.field(default_factory=PuttConfig)
    club: ClubConfig = msgspec.field(default_factory=ClubConfig)
    session: SessionConfig = msgspec.field(default_factory=SessionConfig)
    board_views: BoardViewConfig = msgspec.field(default_factory=BoardViewConfig)
    pattern: str = "dots24"  # ball marker pattern; see kestrel.sim.patterns


def load(path: str | None = None) -> SimConfig:
    return load_config(path, SimConfig, default_name="sim.toml")
