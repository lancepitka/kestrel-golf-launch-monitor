"""Camera model shared by the simulator, the calibration tools and the analysis.

Conventions (project notes 10.3):
    Room frame   origin at the ball's rest point on the mat, +X downrange, +Y left, +Z up. mm.
    Camera frame OpenCV: +x along image columns, +y along rows, +z out of the lens.
    Pixels       full-sensor coordinates; integer values are pixel centres.

A camera maps a room point to pixels as  x_cam = R @ x_room + t,  then the OpenCV
pinhole + Brown-Conrady distortion model (k1, k2, p1, p2, k3).
"""

from dataclasses import dataclass

import cv2
import numpy as np

from kestrel.protocol import calibfile


@dataclass(frozen=True)
class Camera:
    serial: str
    K: np.ndarray  # (3, 3)
    dist: np.ndarray  # (5,)
    R: np.ndarray  # (3, 3) room -> camera
    t: np.ndarray  # (3,) mm
    image_size: tuple[int, int]  # width, height of the full sensor
    strip_offset_y: int
    strip_height: int

    @property
    def centre(self) -> np.ndarray:
        """The camera's optical centre in the room frame."""
        return -self.R.T @ self.t

    @property
    def strip_rect(self) -> tuple[int, int, int, int]:
        """The capture strip as (x, y, w, h) in full-sensor coordinates."""
        return 0, self.strip_offset_y, self.image_size[0], self.strip_height

    def to_camera(self, points_room: np.ndarray) -> np.ndarray:
        return np.atleast_2d(points_room) @ self.R.T + self.t

    def project(self, points_room: np.ndarray) -> np.ndarray:
        """Room points (N, 3) -> pixels (N, 2). Points behind the camera give NaN."""
        pc = self.to_camera(np.asarray(points_room, dtype=float))
        z = np.where(pc[:, 2] > 0, pc[:, 2], np.nan)
        x, y = pc[:, 0] / z, pc[:, 1] / z
        k1, k2, p1, p2, k3 = self.dist
        r2 = x * x + y * y
        radial = 1 + r2 * (k1 + r2 * (k2 + r2 * k3))
        xd = x * radial + 2 * p1 * x * y + p2 * (r2 + 2 * x * x)
        yd = y * radial + p1 * (r2 + 2 * y * y) + 2 * p2 * x * y
        u = self.K[0, 0] * xd + self.K[0, 1] * yd + self.K[0, 2]
        v = self.K[1, 1] * yd + self.K[1, 2]
        return np.stack([u, v], axis=1)

    def normalise(self, pixels: np.ndarray) -> np.ndarray:
        """Pixels (N, 2) -> undistorted normalised image coordinates (N, 2)."""
        pts = np.ascontiguousarray(pixels, dtype=np.float64).reshape(-1, 1, 2)
        return cv2.undistortPoints(pts, self.K, self.dist).reshape(-1, 2)

    def rays(self, pixels: np.ndarray) -> np.ndarray:
        """Unit direction vectors in the room frame for pixels (N, 2). All start at `centre`."""
        n = self.normalise(pixels)
        d_cam = np.column_stack([n, np.ones(len(n))])
        d_room = d_cam @ self.R  # R.T @ d for each row
        return d_room / np.linalg.norm(d_room, axis=1, keepdims=True)


@dataclass(frozen=True)
class StereoRig:
    cameras: tuple[Camera, Camera]
    calibration_id: str = ""

    @classmethod
    def from_calibration(cls, cal: calibfile.Calibration) -> "StereoRig":
        r0 = np.array(cal.room_R, dtype=float)
        t0 = np.array(cal.room_t, dtype=float)
        rs = np.array(cal.stereo_R, dtype=float)
        ts = np.array(cal.stereo_T, dtype=float)
        poses = [(r0, t0), (rs @ r0, rs @ t0 + ts)]
        cameras = tuple(
            Camera(
                serial=c.serial,
                K=np.array(c.K, dtype=float),
                dist=np.array(c.dist, dtype=float),
                R=r,
                t=t,
                image_size=tuple(c.image_size),
                strip_offset_y=c.strip_offset_y,
                strip_height=c.strip_height,
            )
            for c, (r, t) in zip(cal.cameras, poses, strict=True)
        )
        return cls(cameras=cameras, calibration_id=cal.calibration_id)

    def to_calibration(self, *, created: str, notes: str = "") -> calibfile.Calibration:
        c0, c1 = self.cameras
        stereo_r = c1.R @ c0.R.T
        stereo_t = c1.t - stereo_r @ c0.t
        return calibfile.Calibration(
            calibration_id=self.calibration_id,
            created=created,
            cameras=[
                calibfile.CameraCalibration(
                    serial=c.serial,
                    image_size=c.image_size,
                    K=c.K.tolist(),
                    dist=c.dist.tolist(),
                    strip_offset_y=c.strip_offset_y,
                    strip_height=c.strip_height,
                )
                for c in self.cameras
            ],
            stereo_R=stereo_r.tolist(),
            stereo_T=stereo_t.tolist(),
            room_R=c0.R.tolist(),
            room_t=c0.t.tolist(),
            notes=notes,
        )

    def triangulate(self, px0: np.ndarray, px1: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Matched pixels (N, 2) in each camera -> room points (N, 3) and ray gaps (N,) in mm.

        Each point is the midpoint of the shortest segment between the two viewing rays.
        The gap is that segment's length: a check that the two pixels really see one point.
        """
        c0, c1 = self.cameras
        o0, o1 = c0.centre, c1.centre
        d0 = c0.rays(np.atleast_2d(px0))
        d1 = c1.rays(np.atleast_2d(px1))
        w = o0 - o1
        b = np.einsum("ij,ij->i", d0, d1)
        d = d0 @ w
        e = d1 @ w
        denom = 1.0 - b * b  # rays are unit vectors; zero only if they are parallel
        s = (b * e - d) / denom
        u = (e - b * d) / denom
        p0 = o0 + s[:, None] * d0
        p1 = o1 + u[:, None] * d1
        return (p0 + p1) / 2, np.linalg.norm(p0 - p1, axis=1)
