"""The simulated ceiling unit: nominal geometry, and a perturbed copy used as ground truth.

Nominal layout (project notes section 4): two parallel cameras `baseline_mm` apart
across the target line, `downrange_mm` ahead of the ball, `height_mm` above the mat,
pitched so they look back toward the golfer. Image columns run along the target line
and rows across it, so the stereo baseline is along the rows.

Camera 0 is on the +Y side (left of the target line when facing the target).
"""

import numpy as np

from kestrel.calibration.model import Camera, StereoRig

from .config import RigConfig, RigErrorConfig


def _rotation(rx: float, ry: float, rz: float) -> np.ndarray:
    """Small-angle-friendly rotation matrix from XYZ rotations in radians."""
    cx, sx, cy, sy, cz, sz = np.cos(rx), np.sin(rx), np.cos(ry), np.sin(ry), np.cos(rz), np.sin(rz)
    mx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
    my = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
    mz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])
    return mz @ my @ mx


def nominal_orientation(pitch_deg: float) -> np.ndarray:
    """Room -> camera rotation for a camera looking down, pitched back toward the golfer."""
    p = np.radians(pitch_deg)
    x_cam = np.array([np.cos(p), 0.0, -np.sin(p)])  # image columns: downrange
    y_cam = np.array([0.0, -1.0, 0.0])  # image rows: toward -Y (right of the target line)
    z_cam = np.array([-np.sin(p), 0.0, -np.cos(p)])  # optical axis: down and back
    return np.stack([x_cam, y_cam, z_cam])


def nominal_rig(cfg: RigConfig, calibration_id: str = "sim-nominal") -> StereoRig:
    width, height = cfg.sensor_px
    focal_px = cfg.focal_mm * 1000.0 / cfg.pixel_um
    cx, cy = (width - 1) / 2, (height - 1) / 2
    K = np.array([[focal_px, 0, cx], [0, focal_px, cy], [0, 0, 1.0]])
    R = nominal_orientation(cfg.pitch_deg)
    cameras = []
    for serial, side in zip(cfg.serials, (+1, -1), strict=True):
        centre = np.array([cfg.downrange_mm, side * cfg.baseline_mm / 2, cfg.height_mm])
        cameras.append(
            Camera(
                serial=serial,
                K=K.copy(),
                dist=np.zeros(5),
                R=R.copy(),
                t=-R @ centre,
                image_size=(width, height),
                strip_offset_y=0,
                strip_height=cfg.strip_height,
            )
        )
    return _with_strip_offsets(StereoRig(cameras=tuple(cameras), calibration_id=calibration_id))


def _with_strip_offsets(rig: StereoRig) -> StereoRig:
    """Centre each camera's capture strip on the target line at mat level."""
    cameras = []
    for cam in rig.cameras:
        height = cam.image_size[1]
        # The target line near the middle of the view, where the optical axis meets the mat.
        axis = cam.R[2]
        c = cam.centre
        hit_x = c[0] - c[2] * axis[0] / axis[2]
        v = cam.project(np.array([[hit_x, 0.0, 0.0]]))[0, 1]
        offset = int(round(v - cam.strip_height / 2))
        offset = int(np.clip(offset, 0, height - cam.strip_height))
        offset -= offset % 2  # the camera's OffsetY increment is assumed to be 2 (verify)
        cameras.append(_replace(cam, strip_offset_y=offset))
    return StereoRig(cameras=tuple(cameras), calibration_id=rig.calibration_id)


def _replace(cam: Camera, **changes) -> Camera:
    fields = {name: getattr(cam, name) for name in cam.__dataclass_fields__}
    fields.update(changes)
    return Camera(**fields)


def true_rig(cfg: RigConfig, errors: RigErrorConfig, calibration_id: str = "sim-truth") -> StereoRig:
    """The nominal rig with mounting and lens errors applied. This is what the renderer uses.

    The strip offsets stay at their nominal values: on the real unit they are chosen
    from the design geometry (or a calibration), not from the unknown true pose.
    """
    nominal = nominal_rig(cfg)
    rng = np.random.default_rng(errors.seed)
    cameras = []
    for cam in nominal.cameras:
        centre = cam.centre + rng.normal(0, errors.position_mm, 3)
        tilt = _rotation(*np.radians(rng.normal(0, errors.rotation_deg, 3)))
        R = tilt @ cam.R
        K = cam.K.copy()
        K[0, 0] = K[1, 1] = K[0, 0] * (1 + rng.normal(0, errors.focal_pct / 100))
        K[0, 2] += rng.normal(0, errors.principal_px)
        K[1, 2] += rng.normal(0, errors.principal_px)
        dist = np.array([errors.k1, 0.0, 0.0, 0.0, 0.0])
        cameras.append(_replace(cam, K=K, dist=dist, R=R, t=-R @ centre))
    return StereoRig(cameras=tuple(cameras), calibration_id=calibration_id)
