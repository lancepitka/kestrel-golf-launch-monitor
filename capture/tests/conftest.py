"""Drawn frames for the capture tests: a textured mat, discs for balls, a grey slab for a hand."""

import numpy as np
import pytest

from kestrel.capture.geometry import CameraView

WIDTH, HEIGHT = 720, 240
STRIP_Y = 300  # the strip's first sensor row
RADIUS = 20.0
REST = (200.0, 420.0)  # full-sensor pixels


class Scene:
    """Makes frames of one small camera looking at a mat."""

    view = CameraView(
        serial="CAM-A",
        strip=(0, STRIP_Y, WIDTH, HEIGHT),
        rest_px=REST,
        ball_radius_px=RADIUS,
        px_per_mm=1.0,
        downrange=(1.0, 0.0),
    )
    views = (
        view,
        CameraView(
            serial="CAM-B",
            strip=view.strip,
            rest_px=REST,
            ball_radius_px=RADIUS,
            px_per_mm=1.0,
            downrange=(1.0, 0.0),
        ),
    )

    def __init__(self, seed: int = 0, mat_level: float = 60.0, texture: float = 0.25) -> None:
        self.rng = np.random.default_rng(seed)
        # Grain a few pixels across, fixed in place like a real mat.
        coarse = self.rng.normal(0.0, 1.0, (HEIGHT // 4, WIDTH // 4))
        mat = mat_level * (1.0 + texture * np.kron(coarse, np.ones((4, 4))))
        self.mat = mat.astype(np.float32)
        # A few noise fields used in turn: drawing fresh noise for every frame is slow.
        self._noise = self.rng.normal(0.0, 1.0, (8, HEIGHT, WIDTH)).astype(np.float32)
        self._count = 0

    def frame(self, balls=(), cover=None, noise: float = 2.5) -> np.ndarray:
        """`balls`: centres in full-sensor pixels. `cover`: (x, y, w, h, level), likewise."""
        image = self.mat.copy()
        reach = int(RADIUS) + 2
        for u, v in balls:
            v -= STRIP_Y
            x0, x1 = max(0, int(u) - reach), min(WIDTH, int(u) + reach + 1)
            y0, y1 = max(0, int(v) - reach), min(HEIGHT, int(v) + reach + 1)
            if x1 <= x0 or y1 <= y0:
                continue
            ys, xs = np.mgrid[y0:y1, x0:x1]
            image[y0:y1, x0:x1][(xs - u) ** 2 + (ys - v) ** 2 <= RADIUS**2] = 235.0
        if cover is not None:
            x, y, w, h, level = cover
            image[max(0, y - STRIP_Y) : y - STRIP_Y + h, max(0, x) : x + w] = level
        self._count += 1
        image += noise * self._noise[self._count % len(self._noise)]
        return np.clip(np.rint(image), 0, 255).astype(np.uint8)


@pytest.fixture
def scene() -> Scene:
    return Scene()
