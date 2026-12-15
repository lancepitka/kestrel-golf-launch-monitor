"""A simulated camera: the capture daemon's FrameSource, fed by the simulated world.

It behaves like a triggered machine-vision camera as the daemon sees one:
    - a frame becomes available one frame period after its trigger;
    - FrameID counts exposed frames, so a frame lost on the way leaves a gap, and a
      trigger the camera ignored does not;
    - the timestamp is the camera's own clock: an arbitrary offset and a small rate
      error, different for each camera;
    - with a real-time clock, a reader that falls more than `buffer_frames` behind
      loses the oldest frames, as a full driver buffer would.

It delivers its capture strip, or, when set to the full sensor for setup mode, the
world's setup scene (scene.py).
"""

import time

from kestrel.capture.interfaces import CameraFrame

from .world import SimWorld


class SimCamera:
    def __init__(
        self,
        world: SimWorld,
        index: int,
        *,
        buffer_frames: int = 64,
        clock_offset_ns: int | None = None,
        clock_drift_ppm: float | None = None,
    ) -> None:
        cam = world.sim.truth.cameras[index]
        self.world = world
        self.index = index
        self.serial = cam.serial
        self.width = cam.image_size[0]
        self.height = cam.strip_height
        self.offset_y = cam.strip_offset_y
        self.buffer_frames = buffer_frames
        self.dropped = 0  # frames this camera exposed but did not deliver
        self._offset_ns = (
            clock_offset_ns if clock_offset_ns is not None else 5_000_000_000 * (index + 1) + 12_345
        )
        self._drift = (
            clock_drift_ppm if clock_drift_ppm is not None else (18.0, -23.0)[index]
        ) / 1e6
        self._full_sensor = False
        self._active = False
        self._started_ns = 0
        self._run_id = -1
        self._next = 0
        self._frame_id = 0

    def start(self) -> None:
        self._started_ns = self.world.clock.now_ns()
        self._active = True

    def stop(self) -> None:
        self._active = False

    def close(self) -> None:
        self._active = False

    def set_region(self, height: int, offset_y: int) -> None:
        """The full sensor, or back to the simulated unit's own capture strip."""
        cam = self.world.sim.truth.cameras[self.index]
        if (height, offset_y) == (cam.image_size[1], 0):
            self._full_sensor = True
        elif (height, offset_y) == (cam.strip_height, cam.strip_offset_y):
            self._full_sensor = False
        else:
            raise ValueError(
                f"the simulated camera delivers the full sensor or rows "
                f"{cam.strip_offset_y}+{cam.strip_height}, not rows {offset_y}+{height}"
            )
        self.height, self.offset_y = height, offset_y

    def read(self, timeout_s: float) -> CameraFrame | None:
        world = self.world
        clock = world.clock
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            run = world.run
            if not self._active or run.timing is None:
                time.sleep(min(remaining, 0.005))
                continue
            if run.id != self._run_id:
                self._run_id = run.id
                self._next = 0
            index = self._next
            trigger_ns = run.trigger_ns(index)
            if trigger_ns < self._started_ns:
                self._next += 1  # triggered before acquisition began
                continue
            if run.stopped_ns is not None and trigger_ns > run.stopped_ns:
                time.sleep(min(remaining, 0.005))  # the train stopped before this trigger
                continue
            due_ns = trigger_ns + run.period_ns
            if clock.now_ns() < due_ns:
                clock.wait_until(due_ns, min(remaining, 0.05))
                continue  # look again: the run may have changed while waiting

            if clock.real_time and self.buffer_frames > 0:
                behind = (clock.now_ns() - due_ns) // run.period_ns
                if behind > self.buffer_frames:
                    lost = int(behind - self.buffer_frames)
                    self._next += lost
                    self._frame_id += lost
                    self.dropped += lost
                    continue
            self._next += 1
            fault = world.fault(self.index, run, index)
            if fault == "miss":
                continue
            self._frame_id += 1
            if fault == "drop":
                self.dropped += 1
                continue
            delay_us = world.exposure_delay_us(self.index, run, index) or 0.0
            exposed_ns = trigger_ns + round(delay_us * 1000)
            return CameraFrame(
                frame_id=self._frame_id,
                timestamp_ns=self._offset_ns + round(exposed_ns * (1.0 + self._drift)),
                host_ns=time.monotonic_ns(),
                image=(
                    world.scene.image(self.index, index)
                    if self._full_sensor
                    else world.image(self.index, run, index)
                ),
            )
