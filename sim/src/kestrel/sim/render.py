"""Renders what each camera would see: Mono8 images of the ball on the mat under the strobe.

Model, per camera frame:
    - The sensor adds up the light from every flash inside the exposure. With two
      flashes a moving ball appears twice, each image sitting on a mat that the other
      flash lit, so the ball's contrast is lower than with one flash.
    - Mat: matte, with a grain texture fixed in the room, lit by the strobe's footprint.
    - Ball: a sphere, ray-cast per pixel. Matte shading plus a gloss highlight from a
      point light at the LED cluster, with the marker pattern turned by the ball's
      rotation at that instant. Because the light is next to the lens, the ball
      darkens toward its edge.
    - Motion blur across each flash, lens blur, shot noise, read noise, 8-bit clipping.

    - Club (only if the shot has one): flat matte patches from kestrel.sim.club,
      behind the ball as the cameras see it.

Not modelled: dimples, shadows, lens vignetting, defocus. The optical settings in
RenderConfig are estimates until real frames exist.
"""

import cv2
import numpy as np

from kestrel.calibration.model import StereoRig
from kestrel.protocol.messages import Timing

from .config import RenderConfig
from .patterns import Pattern
from .shot import BALL_RADIUS_MM, ShotTruth

Rect = tuple[int, int, int, int]  # x, y, w, h in full-sensor coordinates

# Extent of the mat texture in the room frame, mm, and its resolution.
_MAT_X = (-700.0, 1000.0)
_MAT_Y = (-500.0, 500.0)
_MAT_MM_PER_TEXEL = 1.0
_SPRITE_CACHE_SIZE = 64


def intersect(a: Rect, b: Rect) -> Rect | None:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1 - x0, y1 - y0


class Renderer:
    def __init__(
        self, rig: StereoRig, cfg: RenderConfig, pattern: Pattern, *, mat_seed: int = 0
    ) -> None:
        self.rig = rig
        self.cfg = cfg
        self.pattern = pattern
        c0, c1 = rig.cameras
        self.light = (c0.centre + c1.centre) / 2 + np.array(cfg.light_offset_mm)
        rest = np.array([[0.0, 0.0, BALL_RADIUS_MM]])
        # Brightness is defined at the ball's rest point, so normalise the falloff there.
        self._ref_distance = float(np.linalg.norm(self.light - rest[0]))
        self._norm = 1.0
        self._norm = 1.0 / float(self._falloff(rest)[0])  # _falloff reads the 1.0 set above
        self._mat_texture = self._make_mat_texture(mat_seed)
        self._backgrounds: dict[int, np.ndarray] = {}
        self._sprites: dict[tuple, tuple[Rect, np.ndarray, np.ndarray] | None] = {}

    # ------------------------------------------------------------------ light

    def _falloff(self, points: np.ndarray) -> np.ndarray:
        """Strobe strength at room points (N, 3): beam footprint times inverse square."""
        cfg = self.cfg
        to_point = points - self.light
        dist = np.linalg.norm(to_point, axis=1)
        # Follow the light ray on to the mat to find where in the beam footprint it falls.
        scale = -self.light[2] / np.minimum(to_point[:, 2], -1e-6)
        fx = self.light[0] + to_point[:, 0] * scale
        fy = self.light[1] + to_point[:, 1] * scale
        beam = np.exp(
            -0.5 * ((fx - cfg.beam_centre_x_mm) / cfg.beam_sigma_x_mm) ** 2
            - 0.5 * (fy / cfg.beam_sigma_y_mm) ** 2
        )
        return self._norm * beam * (self._ref_distance / dist) ** 2

    # ------------------------------------------------------------------ mat

    def _make_mat_texture(self, seed: int) -> np.ndarray:
        cfg = self.cfg
        w = int((_MAT_X[1] - _MAT_X[0]) / _MAT_MM_PER_TEXEL)
        h = int((_MAT_Y[1] - _MAT_Y[0]) / _MAT_MM_PER_TEXEL)
        noise = np.random.default_rng(seed).normal(0, 1, (h, w)).astype(np.float32)
        sigma = max(cfg.mat_grain_mm / _MAT_MM_PER_TEXEL, 0.5)
        noise = cv2.GaussianBlur(noise, (0, 0), sigma)
        noise /= float(noise.std()) or 1.0
        return np.clip(1.0 + cfg.mat_texture * noise, 0.0, None).astype(np.float32)

    def mat(self, cam_index: int, rect: Rect) -> np.ndarray:
        """The mat inside `rect` as one flash lights it: float32 (h, w)."""
        cam = self.rig.cameras[cam_index]
        cfg = self.cfg
        x0, y0, w, h = rect
        us, vs = np.meshgrid(np.arange(x0, x0 + w), np.arange(y0, y0 + h))
        dirs = cam.rays(np.column_stack([us.ravel(), vs.ravel()]))
        origin = cam.centre
        reach = -origin[2] / dirs[:, 2]
        points = origin + reach[:, None] * dirs  # where each pixel's ray meets the mat
        map_x = ((points[:, 0] - _MAT_X[0]) / _MAT_MM_PER_TEXEL).astype(np.float32).reshape(h, w)
        map_y = ((points[:, 1] - _MAT_Y[0]) / _MAT_MM_PER_TEXEL).astype(np.float32).reshape(h, w)
        texture = cv2.remap(
            self._mat_texture, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT
        )
        to_light = self.light - points
        cos_incidence = to_light[:, 2] / np.linalg.norm(to_light, axis=1)
        level = cfg.flash_level_dn * cfg.mat_albedo * cos_incidence * self._falloff(points)
        return (texture * level.reshape(h, w)).astype(np.float32)

    def background(self, cam_index: int) -> np.ndarray:
        """The mat as one flash lights it: float32 (strip_height, width) for the capture strip."""
        if cam_index not in self._backgrounds:
            cam = self.rig.cameras[cam_index]
            self._backgrounds[cam_index] = self.mat(cam_index, cam.strip_rect)
        return self._backgrounds[cam_index]

    def lit(self, points: np.ndarray, normal: np.ndarray, albedo: np.ndarray) -> np.ndarray:
        """Brightness of matte surface points (N, 3) facing `normal`, from one flash."""
        to_light = self.light - points
        cos_incidence = np.clip(to_light @ normal / np.linalg.norm(to_light, axis=1), 0, None)
        return self.cfg.flash_level_dn * albedo * cos_incidence * self._falloff(points)

    # ------------------------------------------------------------------ ball

    def _ball_sprite(
        self, cam_index: int, centre: np.ndarray, rotation: np.ndarray, clip: Rect
    ) -> tuple[Rect, np.ndarray, np.ndarray] | None:
        """One ball image from one instant of one flash.

        Returns (rect, coverage, light): the pixels the ball touches, the fraction of
        each that it covers, and the light it sends to each (already weighted by
        coverage). None if the ball is outside `clip`.
        """
        key = (cam_index, centre.tobytes(), rotation.tobytes(), clip)
        if key in self._sprites:
            return self._sprites[key]

        cam = self.rig.cameras[cam_index]
        cfg = self.cfg
        s = cfg.supersample
        depth = float(cam.to_camera(centre)[0, 2])
        result = None
        if depth > BALL_RADIUS_MM:
            u, v = cam.project(centre[None])[0]
            radius_px = cam.K[0, 0] * BALL_RADIUS_MM / depth * 1.05 + 2
            box = (
                int(np.floor(u - radius_px)),
                int(np.floor(v - radius_px)),
                int(2 * radius_px) + 2,
                int(2 * radius_px) + 2,
            )
            rect = intersect(box, clip)
            if rect is not None:
                result = self._cast(cam, centre, rotation, rect, s)

        if len(self._sprites) >= _SPRITE_CACHE_SIZE:
            self._sprites.clear()
        self._sprites[key] = result
        return result

    def _cast(self, cam, centre, rotation, rect: Rect, s: int):
        cfg = self.cfg
        x0, y0, w, h = rect
        # Sub-pixel sample positions: s x s samples spread evenly inside each pixel.
        us = x0 - 0.5 + (np.arange(w * s) + 0.5) / s
        vs = y0 - 0.5 + (np.arange(h * s) + 0.5) / s
        uu, vv = np.meshgrid(us, vs)
        dirs = cam.rays(np.column_stack([uu.ravel(), vv.ravel()]))
        origin = cam.centre

        oc = origin - centre
        b = dirs @ oc
        disc = b * b - (oc @ oc - BALL_RADIUS_MM**2)
        hit = disc > 0
        if not hit.any():
            return None
        d = dirs[hit]
        points = origin + (-b[hit] - np.sqrt(disc[hit]))[:, None] * d
        normals = (points - centre) / BALL_RADIUS_MM

        ink = self.pattern.ink(normals @ rotation)  # rotation is body -> room
        albedo = cfg.ball_albedo * (1 - ink) + cfg.marker_albedo * ink
        to_light = self.light - points
        to_light /= np.linalg.norm(to_light, axis=1, keepdims=True)
        diffuse = np.clip(np.einsum("ij,ij->i", normals, to_light), 0.0, None)
        half = to_light - d
        half /= np.linalg.norm(half, axis=1, keepdims=True)
        gloss = (
            cfg.specular * np.clip(np.einsum("ij,ij->i", normals, half), 0.0, None) ** cfg.shininess
        )
        value = cfg.flash_level_dn * self._falloff(points) * (albedo * diffuse + gloss)

        light = np.zeros(hit.shape, dtype=np.float32)
        light[hit] = value
        coverage = hit.astype(np.float32)
        light = light.reshape(h, s, w, s).mean(axis=(1, 3))
        coverage = coverage.reshape(h, s, w, s).mean(axis=(1, 3))
        return rect, coverage, light

    # ------------------------------------------------------------------ club

    def club_layer(self, cam_index: int, club, t: float, rect: Rect):
        """The club at one instant inside `rect`: (coverage, light), each (h, w), or None."""
        cam = self.rig.cameras[cam_index]
        x0, y0, w, h = rect
        s = self.cfg.supersample
        coverage = light = None
        up = np.array([0.0, 0.0, 1.0])
        for corners, albedo in club.polygons(t):
            if float(cam.to_camera(corners)[:, 2].min()) <= 1.0:
                continue  # behind the camera
            px = cam.project(corners)
            if (
                px[:, 0].max() < x0
                or px[:, 0].min() > x0 + w
                or px[:, 1].max() < y0
                or px[:, 1].min() > y0 + h
            ):
                continue
            if coverage is None:
                coverage = np.zeros((h * s, w * s), dtype=np.float32)
                light = np.zeros_like(coverage)
            # Sub-pixel sample i sits at pixel coordinate x0 - 0.5 + (i + 0.5) / s.
            samples = np.rint((px - [x0 - 0.5, y0 - 0.5]) * s - 0.5).astype(np.int32)
            mask = np.zeros(coverage.shape, dtype=np.uint8)
            cv2.fillConvexPoly(mask, samples, 1)
            on = mask.astype(bool)
            coverage[on] = 1.0
            light[on] = float(self.lit(corners.mean(axis=0)[None], up, np.array([albedo]))[0])
        if coverage is None:
            return None
        return (
            coverage.reshape(h, s, w, s).mean(axis=(1, 3)),
            light.reshape(h, s, w, s).mean(axis=(1, 3)),
        )

    # ------------------------------------------------------------------ frame

    def expose(
        self,
        cam_index: int,
        shot: ShotTruth | None,
        frame_index: int,
        timing: Timing,
        rect: Rect | None = None,
    ) -> tuple[np.ndarray, Rect]:
        """The light one camera frame collects inside `rect`, before noise and digitising.

        Returns (image, rect): float32 counts and the region covered, which is `rect`
        clipped to the capture strip. `shot` None means there is no ball: mat only.
        """
        cam = self.rig.cameras[cam_index]
        cfg = self.cfg
        strip = cam.strip_rect
        rect = strip if rect is None else intersect(rect, strip)
        if rect is None:
            raise ValueError("the requested region is outside the capture strip")
        x0, y0, w, h = rect
        background = self.background(cam_index)[
            y0 - strip[1] : y0 - strip[1] + h, x0 - strip[0] : x0 - strip[0] + w
        ]

        flashes = len(timing.flash_offsets_us)
        image = cfg.ambient_dn + flashes * background
        if shot is None:
            return image, rect
        delta = np.zeros((h, w), dtype=np.float32)
        touched = False
        steps = max(1, cfg.motion_samples)
        trigger = timing.trigger_time_s(frame_index)
        for offset_us in timing.flash_offsets_us:
            for step in range(steps):
                t = trigger + (offset_us + timing.flash_width_us * (step + 0.5) / steps) * 1e-6
                # What this flash lights, back to front: the mat, the club, the ball.
                under = background
                layer = (
                    None if shot.club is None else self.club_layer(cam_index, shot.club, t, rect)
                )
                if layer is not None:
                    under = background * (1.0 - layer[0]) + layer[1]
                    delta += (under - background) / steps
                    touched = True
                sprite = self._ball_sprite(cam_index, shot.position(t), shot.rotation(t), rect)
                if sprite is None:
                    continue
                (sx, sy, sw, sh), coverage, light = sprite
                rows = slice(sy - y0, sy - y0 + sh)
                cols = slice(sx - x0, sx - x0 + sw)
                # Where the ball is, its light replaces that of whatever is behind it.
                delta[rows, cols] += (light - coverage * under[rows, cols]) / steps
                touched = True
        if touched:
            if cfg.psf_sigma_px > 0:
                delta = cv2.GaussianBlur(delta, (0, 0), cfg.psf_sigma_px)
            image = image + delta
        return image, rect

    def digitise(self, image: np.ndarray, rng: np.random.Generator | None = None) -> np.ndarray:
        """Collected light -> Mono8: shot and read noise (if `rng` is given), then clipping."""
        cfg = self.cfg
        if rng is not None:
            variance = np.clip(image, 0, None) / cfg.electrons_per_dn + cfg.read_noise_dn**2
            image = image + rng.standard_normal(image.shape, dtype=np.float32) * np.sqrt(variance)
        return np.clip(np.rint(image), 0, 255).astype(np.uint8)

    def render(
        self,
        cam_index: int,
        shot: ShotTruth | None,
        frame_index: int,
        timing: Timing,
        rect: Rect | None = None,
        rng: np.random.Generator | None = None,
    ) -> tuple[np.ndarray, Rect]:
        """Render one camera frame, or the part of it inside `rect`.

        Returns (image, rect): a uint8 array and the region it covers, which is `rect`
        clipped to the capture strip. Without `rng` the image has no noise.
        """
        image, rect = self.expose(cam_index, shot, frame_index, timing, rect)
        return self.digitise(image, rng), rect
