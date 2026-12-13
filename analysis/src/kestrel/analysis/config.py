"""Analysis service settings. Defaults here; overrides in config/analysis.toml."""

from typing import Literal

import msgspec

from kestrel.protocol.config import Section, load_config

Side = Literal["left", "right"]


class OpenGolfSimConfig(Section):
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 3111
    # Which way OpenGolfSim treats a positive value. Its docs do not state the sign of
    # horizontalLaunchAngle, and give spinAxis only in an example comment. Confirm both
    # with `kestrel-fake-shot` and correct them in config/analysis.toml.
    hla_positive: Side = "right"
    spin_axis_positive: Side = "left"
    # Sent when a shot has no measured spin.
    fallback_spin_rpm: float = 2500.0
    connect_timeout_s: float = 3.0
    reconnect_s: float = 2.0


class SinksConfig(Section):
    opengolfsim: OpenGolfSimConfig = msgspec.field(default_factory=OpenGolfSimConfig)


class BallDetectConfig(Section):
    """Finding ball images in a crop and fitting a circle to each."""

    blob_sigma_px: float = 1.5  # smoothing before thresholding
    edge_sigma_px: float = 0.8  # smoothing before the edge search
    # Threshold between the mat level and the brightest pixels, as a fraction.
    threshold_fraction: float = 0.35
    min_contrast_dn: float = 25.0  # below this the crop is taken to hold no ball
    # Accepted blob radius relative to a ball at mat level. A rising ball looks bigger.
    radius_min_ratio: float = 0.75
    radius_max_ratio: float = 1.7
    max_aspect: float = 1.2  # wider than this is two overlapping images
    rays: int = 180  # radial edge profiles per ball
    # Edge search window as a fraction of the radius found so far: the blob's radius
    # for the first search, the fitted circle's for the second.
    search_inner: float = 0.85
    search_outer_first: float = 1.35
    search_outer: float = 1.15
    step_px: float = 0.25
    # The ball's edge is taken to be where its brightness has fallen to this fraction
    # of the way from the level just inside the search window to the level outside.
    limb_fraction: float = 0.1
    outlier_px: float = 0.35  # edge points this far off the circle are always dropped
    # Share of the radial lines that must agree with the fitted circle. Marker dots near
    # the edge take many lines out, so a good ball image often scores only 0.4 to 0.6.
    min_inlier_fraction: float = 0.25
    max_rms_px: float = 0.6
    min_visible_fraction: float = 0.9  # of the edge inside the crop, else "clipped"
    # Disc-model fit.
    model_window: float = 1.2  # fit out to this many radii
    model_blur_px: float = 0.9  # lens blur assumed by the model
    model_iterations: int = 4
    # Stop once a step moves the centre and radius less than this. Each step leaves an
    # error far smaller than its own size, so this is not the accuracy of the result.
    model_converged_px: float = 0.05
    model_outlier_sigma: float = 3.0  # pixels this far off the model are dropped
    # ...except, before the first step, pixels within this distance of the edge.
    model_edge_guard_px: float = 3.0
    outside_weight: float = 0.25  # weight of mat pixels relative to ball pixels
    saturation_dn: float = 250.0  # pixels at or above this are ignored


class StereoConfig(Section):
    # The two cameras' rays to the same ball image must pass this close to each other.
    # Rays to different flash images miss by 40 mm or more, so this can be loosened a
    # long way before images are confused; it is mainly a check on the calibration.
    max_ray_gap_mm: float = 3.0


class LaunchConfig(Section):
    # A ball image counts as in flight once it is this far from where the ball lay.
    # More than one ball diameter (42.7 mm), so the image is clear of the rest position.
    min_move_mm: float = 50.0
    min_points: int = 3
    # A slow ball is in view for dozens of frames, far more than the fit needs. Above
    # this many frames in flight, an evenly spaced selection is analysed.
    max_frames: int = 8
    outlier_mm: float = 2.5
    # Drag is too small to measure over half a metre, so it is assumed.
    drag_cd: float = 0.25
    max_rms_mm: float = 1.5  # above this the shot is flagged


class ServiceConfig(Section):
    host: str = "0.0.0.0"
    port: int = 5378  # the Pi connects here
    calibration_file: str = "config/calibration.json"
    shot_dir: str = "captures/shots"
    save_shots: bool = True
    # Worker processes that fit ball images, so the crops of one shot are done side by
    # side. 0 = one per CPU core, up to 8. 1 = no extra processes.
    workers: int = 0


class AnalysisConfig(Section):
    service: ServiceConfig = msgspec.field(default_factory=ServiceConfig)
    ball: BallDetectConfig = msgspec.field(default_factory=BallDetectConfig)
    stereo: StereoConfig = msgspec.field(default_factory=StereoConfig)
    launch: LaunchConfig = msgspec.field(default_factory=LaunchConfig)
    sinks: SinksConfig = msgspec.field(default_factory=SinksConfig)


def load(path: str | None = None) -> AnalysisConfig:
    return load_config(path, AnalysisConfig, default_name="analysis.toml")
