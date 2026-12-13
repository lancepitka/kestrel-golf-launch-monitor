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


class SimConfig(Section):
    rig: RigConfig = msgspec.field(default_factory=RigConfig)
    rig_errors: RigErrorConfig = msgspec.field(default_factory=RigErrorConfig)
    timing: TimingConfig = msgspec.field(default_factory=TimingConfig)
    camera: CameraConfig = msgspec.field(default_factory=CameraConfig)
    render: RenderConfig = msgspec.field(default_factory=RenderConfig)
    bundle: BundleConfig = msgspec.field(default_factory=BundleConfig)
    pattern: str = "dots24"  # ball marker pattern; see kestrel.sim.patterns


def load(path: str | None = None) -> SimConfig:
    return load_config(path, SimConfig, default_name="sim.toml")
