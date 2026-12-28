"""The hardware the capture daemon talks to, as interfaces.

Each has a real backend (Daheng cameras through gxipy, the STM32 over a serial port) and
a simulated one in `kestrel.sim`. The daemon only ever sees these types, so the same
code runs on the Pi and on a development PC with no hardware.
"""

from dataclasses import dataclass
from typing import Protocol

import numpy as np

Rect = tuple[int, int, int, int]  # x, y, w, h in full-sensor pixel coordinates


@dataclass(frozen=True)
class CameraFrame:
    frame_id: int  # the camera's FrameID: counts every frame it exposed since acquisition began
    timestamp_ns: int  # the camera's own clock. Not comparable between cameras.
    host_ns: int  # time.monotonic_ns() when the frame reached this process
    # The capture strip, (height, width) uint8. Only valid until the next read() on the
    # same camera: copy what is kept.
    image: np.ndarray


class FrameSource(Protocol):
    """One camera, already set to Mono8, external trigger and the capture strip."""

    serial: str
    width: int
    height: int  # rows in the capture strip
    offset_y: int  # sensor row of the strip's first row

    def start(self) -> None:
        """Begin acquisition. The camera then waits for trigger edges."""

    def stop(self) -> None: ...

    def read(self, timeout_s: float) -> CameraFrame | None:
        """The next frame, in the order exposed, or None if none arrives in time."""

    def close(self) -> None: ...


class ByteLink(Protocol):
    """A serial-port-like byte stream to the control board."""

    def write(self, data: bytes) -> object: ...

    def read(self, size: int) -> bytes:
        """Up to `size` bytes. Returns as soon as any are available, or b"" after a short wait."""

    def close(self) -> None: ...


@dataclass
class Hardware:
    """Everything the daemon needs opened: two cameras and the link to the control board."""

    cameras: tuple[FrameSource, FrameSource]
    controller: ByteLink
    description: str = ""
    # There is no control board: the cameras run by themselves on whatever light there is.
    # Good for setup mode, never for shots.
    setup_only: bool = False

    def close(self) -> None:
        for camera in self.cameras:
            camera.close()
        self.controller.close()
