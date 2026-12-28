"""Analysis service settings. Defaults here; overrides in config/analysis.toml."""

from typing import Literal

import msgspec

from kestrel.protocol.config import Section, load_config

Side = Literal["left", "right"]


class OpenGolfSimConfig(Section):
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 3111
    # Which way OpenGolfSim treats a positive value. Both were confirmed by watching
    # fake shots in the app on 2026-12-13. Its docs do not state the sign of
    # horizontalLaunchAngle, and their example comment for spinAxis says the opposite.
    hla_positive: Side = "right"
    spin_axis_positive: Side = "right"
    # Sent when a shot has no measured spin.
    fallback_spin_rpm: float = 2500.0
    connect_timeout_s: float = 3.0
    reconnect_s: float = 2.0
    # The app reads whatever arrives together as one JSON document and rejects two
    # messages that arrive in the same packet, so messages are sent this far apart.
    send_gap_s: float = 0.1
    # The app repeats a shot it has taken. Wait this long for that; a shot the app
    # rejects is sent once more.
    ack_timeout_s: float = 1.0


class GSProConfig(Section):
    """GSPro Open Connect v1 (project notes 10.10). Off until it has been tried on GSPro."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 921
    device_id: str = "kestrel"
    # Which way GSPro treats a positive value. Not in its documentation; these are
    # the convention other connectors use. Confirm with `kestrel-fake-shot --sink gspro`.
    hla_positive: Side = "right"
    spin_axis_positive: Side = "right"
    fallback_spin_rpm: float = 2500.0  # sent when a shot has no measured spin
    # Club data, when the shot has it. Path and face use the same sign as hla_positive.
    club_data: bool = True
    estimated_face: bool = True  # also send a face angle that was estimated, not seen
    heartbeat_s: float = 5.0
    connect_timeout_s: float = 3.0
    reconnect_s: float = 2.0


class SinksConfig(Section):
    opengolfsim: OpenGolfSimConfig = msgspec.field(default_factory=OpenGolfSimConfig)
    gspro: GSProConfig = msgspec.field(default_factory=GSProConfig)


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


class PuttConfig(Section):
    """Measuring a putt: a ball rolling along the mat (launch.fit_putt)."""

    min_move_mm: float = 50.0  # as for a full shot
    min_points: int = 3
    max_frames: int = 10  # frames analysed, evenly spaced
    outlier_mm: float = 2.5
    max_rms_mm: float = 1.5
    # The roll slows the ball. With `decel_min_points` positions or more the rate is
    # measured; with fewer, or if the measurement falls outside 0..max_decel_mps2,
    # `decel_mps2` is assumed.
    decel_mps2: float = 0.6
    decel_min_points: int = 5
    max_decel_mps2: float = 3.0
    max_lift_mm: float = 10.0  # a "putt" that rises more than this off the mat is flagged


class SpinConfig(Section):
    """Spin from the ball's markings (kestrel.analysis.spin)."""

    enabled: bool = True
    # Which ball images are used.
    min_move_mm: float = 50.0  # not while the ball is still over the place it lay
    max_views: int = 10  # consecutive ball images per camera
    # Share of the ball that must be readable: inside the crop and clear of the
    # frame's other image of the ball, which overlaps it on slow shots with two flashes.
    min_visible_fraction: float = 0.5
    overlap_clearance: float = 1.08  # in ball radii, around the other image's centre
    # Reading the ink.
    limb_cos: float = 0.35  # the ball's rim is not used: beyond about 70 degrees from centre
    saturation_dn: float = 250.0
    shading_iterations: int = 4
    shading_outlier_sigma: float = 2.5
    highlight_excess: float = 0.25  # this much brighter than a clean ball = gloss, ignored
    # A pixel darker than a clean ball by `ink_low` (as a fraction) starts to count as
    # ink, and by `ink_high` counts fully. Depends on the pen: check at 850 nm.
    ink_low: float = 0.15
    ink_high: float = 0.45
    blur_px: float = 1.0  # softens the ink map so that a near miss still scores
    point_cos: float = 0.45  # inked pixels nearer the rim than this are not used as points
    max_points: int = 160  # inked pixels kept per ball image
    refine_points: int = 100  # of those, used while refining
    min_points: int = 40  # in all images together; fewer and the ball counts as unmarked
    # The search. Limits are about the launch direction, in rpm.
    backspin_rpm: tuple[float, float] = (-3000.0, 13000.0)
    sidespin_rpm: tuple[float, float] = (-5000.0, 5000.0)  # positive curves the ball left
    riflespin_rpm: tuple[float, float] = (-2000.0, 2000.0)
    coarse_step_deg: float = 4.0  # grid spacing, as rotation between the closest images
    # The grid is first sifted on very little data, then its best entries are scored
    # again on more.
    sift_pairs: int = 2  # image pairs, in all
    sift_points: int = 24  # inked pixels per image
    sift_keep: int = 300  # grid entries that go on to the second scoring
    coarse_pairs: int = 3  # image pairs per camera in the second scoring
    coarse_points: int = 60  # inked pixels per image in the second scoring
    candidates: int = 3  # coarse results that are refined
    keep_fraction: float = 0.8  # candidates scoring below this share of the best are dropped
    min_candidates: int = 1
    level_pairs: int = 4  # image pairs per camera at each refinement level
    reach_growth: float = 3.0  # each level's pairs span this many times the last level's
    # Step sizes tried at each level, as fractions of coarse_step_deg of rotation over
    # that level's longest gap; and at the last level, which sets the precision.
    level_fractions: tuple[float, ...] = (0.5, 0.25)
    final_fractions: tuple[float, ...] = (0.5, 0.25, 0.12, 0.06)
    climb_steps: int = 8
    overlap_floor: float = 0.15
    batch_points: int = 1_000_000  # limits memory: candidates x points worked on at once
    # Accepting the answer.
    min_score: float = 0.4  # share of ink that must land on ink
    min_margin: float = 0.1  # lead over the best clearly different spin
    distinct_deg: float = 8.0  # "clearly different": this much rotation between images
    # The two cameras' answers must agree within the larger of these.
    agree_rpm: float = 200.0
    agree_fraction: float = 0.06


class UnitConfig(Section):
    """The capture unit. This PC connects to it; the unit listens (project notes 10.8)."""

    host: str = "127.0.0.1"  # its name or address on the network
    port: int = 5378
    key: str = ""  # its pairing key, which provision.sh showed when the unit was set up
    reconnect_s: float = 2.0
    # A unit not heard from for this long is taken to be gone, and connected to again.
    # It reports several times a second, so this only matters if it lost power or the
    # network went: the connection would otherwise look open for minutes.
    silence_s: float = 10.0


class ServiceConfig(Section):
    # No longer used: the service listened here when the unit connected to it (before
    # 2026-12-20). Kept so that a settings file from then still loads.
    host: str | None = None
    port: int | None = None
    calibration_file: str = "config/calibration.json"
    shot_dir: str = "captures/shots"
    save_shots: bool = True
    # Worker processes that fit ball images, so the crops of one shot are done side by
    # side. 0 = one per CPU core, up to 8. 1 = no extra processes.
    workers: int = 0


class ViewerConfig(Section):
    """The replay page (viewer.py): the numbers and a slow-motion clip of the last shot."""

    enabled: bool = True
    host: str = "127.0.0.1"  # "0.0.0.0" lets other devices on the network watch; no login
    port: int = 5379
    keep_shots: int = 12  # shots, with their clips, kept for the page
    playback_fps: float = 10.0  # clip frames shown per second
    units: Literal["imperial", "metric"] = "imperial"  # mph and yards, or m/s and metres
    # The page in a bare browser window (Edge or Chrome) that the service opens at the
    # same place every time it starts. The window closes itself when the service stops.
    open_window: bool = True
    browser: str = ""  # path of the browser; "" = find Edge, then Chrome
    window: tuple[int, int, int, int] = (40, 40, 900, 560)  # x, y, width, height in pixels
    # At start, wait this long for a window left open from last time before opening one.
    reuse_wait_s: float = 4.0


class SetupConfig(Section):
    """The Setup page (setup.py): live view, guided calibration, ball check, health."""

    enabled: bool = True
    # The page is served with the replay page ([viewer] host and port). Looking is
    # open to whoever can reach it. Changing anything (setup mode, taking views,
    # installing a calibration) is allowed from this PC only, unless this is set:
    # then any device that can reach the page can do it. There is no login.
    remote: bool = False
    # Host names, besides this PC's own name and plain addresses, that the page may
    # be opened under when changes are made (a guard against hostile web pages).
    hostnames: tuple[str, ...] = ()
    rate_hz: float = 4.0  # stills the Pi sends per second in setup mode
    # With no Setup page open for this long, setup mode is left and shots are taken again.
    idle_timeout_s: float = 600.0
    # A calibration session is a folder of pictures under this one. Not in git.
    session_dir: str = "captures/calibration"
    calibrate_config: str = ""  # the calibration tool's settings; "" = config/calibrate.toml
    preview_scale: int = 2  # the live view is the sensor reduced by this much each way
    jpeg_quality: int = 80
    # Guided calibration.
    views_wanted: int = 20  # tilted views to take (project notes section 9)
    auto_take: bool = True  # take a view by itself when the board is new and held still
    still_px: float = 1.0  # the board's corners moved less than this between two stills
    still_frames: int = 3  # for this many stills in a row
    new_view_px: float = 40.0  # and at least this far from where they were in the last view
    average: int = 3  # stills averaged into each picture that is kept
    # A much-reduced picture changing by more than this between two stills means
    # something was put down, taken away or moved: the averaging starts again.
    change_dn: int = 12
    coverage_grid: tuple[int, int] = (6, 4)  # columns, rows: where the board has been seen
    # The live view's sharpness is measured in a square this wide, in sensor pixels, round
    # the ball's spot or the point clicked in the picture. A ball is about 73 across.
    focus_box_px: int = 240
    # Exposure warnings on the live view.
    clipped_dn: int = 250  # a pixel at or above this counts as clipped
    clipped_warn_pct: float = 1.0
    dim_dn: float = 60.0  # the brightest part of the picture should be above this
    # How long to wait for the Pi to confirm a calibration it was sent.
    install_timeout_s: float = 15.0


class PlacementConfig(Section):
    """Aiming the cameras and choosing the ball's spot, on the Setup page (placement.py)."""

    # The unit as designed (project notes section 4). Used for the aiming guides shown
    # before there is a calibration, and for nothing that is measured.
    height_mm: float = 2700.0  # lens above the mat: set this to the real one
    baseline_mm: float = 300.0  # between the cameras, across the target line
    downrange_mm: float = 450.0  # the cameras are this far ahead of the ball
    pitch_deg: float = 6.0  # and lean back toward it by this much
    aim_ok_mm: float = 25.0  # the board on the ball's spot appears within this of the guide
    aim_ok_deg: float = 1.0
    height_ok_mm: float = 100.0
    # Which spots suit a ball. The whole ready zone must be in view, and this much of the
    # mat behind the ball, where the club comes in.
    club_room_mm: float = 250.0
    zone_mm: float = 60.0  # the ready zone, if the unit does not say what its own is
    # Launches a spot is judged by: every pair of these. The worst of them counts.
    launch_deg: tuple[float, ...] = (8.0, 30.0)
    direction_deg: tuple[float, ...] = (-6.0, 6.0)
    max_flight_mm: float = 1500.0  # no flight is followed further than this
    fast_mps: float = 80.0  # a very fast drive, for how many frames its ball is seen in
    frame_period_us: float = 2050.0  # as [timing] period_us in capture.toml
    flight_slack_mm: float = 20.0  # flights this close in length are as good as each other
    keep_within_mm: float = 25.0  # a better spot this near is not worth moving to


class ClubConfig(Section):
    """Club head speed and path from the frames before impact (club.py). No stickers."""

    enabled: bool = True
    threshold_dn: float = 6.0  # a pixel this far from the pre-swing picture is club
    blur_px: float = 1.0  # smoothing before matching, in crop pixels; 0 = none
    # The mat's grain is what is finer than this many crop pixels. Inside the club's
    # outline it is put back (see club.py). 0 = leave it.
    grain_px: int = 21
    shaft_mm: float = 14.0  # anything narrower than this is shaft, not head
    part_fraction: float = 0.4  # nor is a piece smaller than this share of the biggest
    # The head is the rows where the club is at least this share as deep, along the
    # target line, as where it is deepest. A stub of shaft is shallower.
    row_fraction: float = 0.6
    # At the ball, the head's middle is within this of the ball's line; further
    # back, wider by what `max_path_deg` allows.
    band_mm: float = 70.0
    min_column_px: int = 3  # head pixels a column needs to count as head
    min_area_px: int = 150  # head pixels a frame needs to be used
    # The fine match looks this far around the rough step: `search_px` at least, or
    # this fraction of one frame's movement if that is more.
    search_px: int = 4
    search_fraction: float = 0.2
    max_path_deg: float = 15.0  # the steepest path across the target line that is looked for
    min_span_px: int = 12  # a head showing fewer columns than this is too little to match
    heights_mm: tuple[float, float] = (0.0, 120.0)  # the top of the head is between these
    stereo_slack_px: int = 3  # looked for this far off the line those heights give
    max_ray_gap_mm: float = 15.0  # the two cameras' matches must meet this closely
    min_score: float = 0.5  # a step with a match worse than this (0..1) is not used
    # What is believed. Anything outside these is left out of the result.
    max_spread: float = 0.08  # disagreement between steps, as a fraction of the speed
    # The attack angle comes from a change in height of a few mm, which one step
    # between two frames does not give well enough. With fewer steps than this it
    # is left out. A fast swing is in view for two frames only: one step.
    attack_min_steps: int = 2
    min_speed_mps: float = 5.0
    max_speed_mps: float = 75.0
    min_smash: float = 0.8  # ball speed / club speed
    max_smash: float = 1.75
    # Face angle is estimated, not seen: the ball starts this share of the way from
    # the club's path to where the face points (about 0.85 driver, 0.75 irons).
    face_share: float = 0.8


class UpdateConfig(Section):
    """Software updates (update.py): the capture unit's from this PC, and this app's own.

    Both happen only when asked for on the Setup page. Nothing is signed: see update.py.
    """

    # The capture unit's release bundle: a file, or a folder to look in for
    # kestrel-pi-*.tar.gz. "" = the pi folder of the installed app, or dist/ in a
    # source tree (where `uv run kestrel-pi-bundle` writes it).
    pi_bundle: str = ""
    chunk_bytes: int = 1024 * 1024  # the bundle goes to the unit in pieces of this size
    reply_timeout_s: float = 15.0  # the unit must say that it will take a bundle within this
    # After the whole bundle is sent, the unit must be back on the new release within
    # this. Longer than the unit's own limit (its launcher gives a new release 120 s to
    # reach this PC), so that the unit's account of a failure arrives first.
    restart_timeout_s: float = 240.0
    # Where this app asks for its newest release. "" = it never asks.
    releases_url: str = (
        "https://api.github.com/repos/lancepitka/kestrel-golf-launch-monitor/releases/latest"
    )
    download_dir: str = "updates"  # where a downloaded installer is put
    http_timeout_s: float = 15.0


class AnalysisConfig(Section):
    service: ServiceConfig = msgspec.field(default_factory=ServiceConfig)
    unit: UnitConfig = msgspec.field(default_factory=UnitConfig)
    viewer: ViewerConfig = msgspec.field(default_factory=ViewerConfig)
    setup: SetupConfig = msgspec.field(default_factory=SetupConfig)
    placement: PlacementConfig = msgspec.field(default_factory=PlacementConfig)
    update: UpdateConfig = msgspec.field(default_factory=UpdateConfig)
    ball: BallDetectConfig = msgspec.field(default_factory=BallDetectConfig)
    stereo: StereoConfig = msgspec.field(default_factory=StereoConfig)
    launch: LaunchConfig = msgspec.field(default_factory=LaunchConfig)
    putt: PuttConfig = msgspec.field(default_factory=PuttConfig)
    spin: SpinConfig = msgspec.field(default_factory=SpinConfig)
    club: ClubConfig = msgspec.field(default_factory=ClubConfig)
    sinks: SinksConfig = msgspec.field(default_factory=SinksConfig)


def load(path: str | None = None) -> AnalysisConfig:
    return load_config(path, AnalysisConfig, default_name="analysis.toml")
