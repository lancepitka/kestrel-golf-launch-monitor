"""Per-camera ring buffer of recent frames, and the bookkeeping that numbers them.

Frames are stored by trigger index (project notes 10.4: frame N on both cameras is
trigger N), so the same index in the two rings is the same instant, and a frame that
never arrived is simply an empty slot.
"""

import numpy as np

from .interfaces import CameraFrame


class FrameRing:
    """The last `capacity` frames of one camera, in memory allocated once.

    One thread writes. Others read by index and must check `has(index)` again after
    copying pixels out: if the writer has come round to that slot meanwhile, the copy
    is not that frame.
    """

    def __init__(self, capacity: int, height: int, width: int) -> None:
        if capacity < 2:
            raise ValueError("a ring needs room for at least two frames")
        self.capacity = capacity
        self.pixels = np.zeros((capacity, height, width), dtype=np.uint8)  # zeros: touch every page
        self._index = np.full(capacity, -1, dtype=np.int64)
        self._frame_id = np.zeros(capacity, dtype=np.int64)
        self._timestamp_ns = np.zeros(capacity, dtype=np.int64)
        self._host_ns = np.zeros(capacity, dtype=np.int64)
        self.latest = -1  # highest index written

    def clear(self) -> None:
        self._index.fill(-1)
        self.latest = -1

    def write(self, index: int, frame: CameraFrame) -> None:
        slot = index % self.capacity
        self._index[slot] = -1  # not a valid frame while it is being overwritten
        np.copyto(self.pixels[slot], frame.image)
        self._frame_id[slot] = frame.frame_id
        self._timestamp_ns[slot] = frame.timestamp_ns
        self._host_ns[slot] = frame.host_ns
        self._index[slot] = index
        if index > self.latest:
            self.latest = index

    def has(self, index: int) -> bool:
        return index >= 0 and int(self._index[index % self.capacity]) == index

    def image(self, index: int) -> np.ndarray | None:
        """The frame's pixels in place (no copy), or None if the ring does not hold it."""
        return self.pixels[index % self.capacity] if self.has(index) else None

    def info(self, index: int) -> tuple[int, int, int] | None:
        """(frame_id, timestamp_ns, host_ns) of a held frame."""
        if not self.has(index):
            return None
        slot = index % self.capacity
        info = int(self._frame_id[slot]), int(self._timestamp_ns[slot]), int(self._host_ns[slot])
        return info if self.has(index) else None

    @property
    def oldest(self) -> int:
        """The lowest index that can still be held."""
        return max(0, self.latest - self.capacity + 1)


class FrameIndexer:
    """Works out which trigger each camera frame belongs to.

    The first frame after the trigger train starts is trigger 0. After that the step
    from one frame to the next is the camera's timestamp difference in frame periods,
    which stays right whether the camera skipped a trigger (FrameID does not advance)
    or the link lost a frame (FrameID does).

    Hardware assumption, to confirm on the real cameras: the timestamp is in
    nanoseconds and marks the same point of every frame.
    """

    def __init__(self, period_ns: int) -> None:
        self.period_ns = period_ns
        self.dropped = 0  # frames the camera exposed that never arrived
        self.missed = 0  # triggers the camera did not act on
        self.confused = 0  # FrameID and timestamp disagreed
        self._last: tuple[int, int, int] | None = None

    def reset(self, period_ns: int | None = None) -> None:
        if period_ns is not None:
            self.period_ns = period_ns
        self._last = None

    def index(self, frame_id: int, timestamp_ns: int) -> int:
        if self._last is None:
            index = 0
        else:
            last_index, last_id, last_ns = self._last
            by_time = round((timestamp_ns - last_ns) / self.period_ns)
            by_id = frame_id - last_id
            if by_id < 1 or by_time < by_id:
                # The clock says fewer periods passed than frames were exposed, or the
                # FrameID went backwards. Believe the larger step and count it.
                self.confused += 1
            steps = max(1, by_time, by_id)
            self.dropped += max(0, by_id - 1)
            self.missed += max(0, steps - max(by_id, 1))
            index = last_index + steps
        self._last = (index, frame_id, timestamp_ns)
        return index


class TelemetryLog:
    """The control board's recent per-frame records, looked up by trigger index."""

    def __init__(self, capacity: int = 4096) -> None:
        self.capacity = capacity
        self._index = np.full(capacity, -1, dtype=np.int64)
        self._delay_us = np.full((capacity, 2), np.nan)
        self._strobe = np.zeros(capacity, dtype=np.int32)
        self.latest = -1

    def clear(self) -> None:
        self._index.fill(-1)
        self.latest = -1

    def add(self, index: int, delays_us: tuple[float | None, float | None], strobe: int) -> None:
        slot = index % self.capacity
        self._index[slot] = index
        self._delay_us[slot] = [np.nan if d is None else d for d in delays_us]
        self._strobe[slot] = strobe
        self.latest = max(self.latest, index)

    def exposure_delay_us(self, index: int, camera: int) -> float | None:
        slot = index % self.capacity
        if index < 0 or int(self._index[slot]) != index:
            return None
        value = float(self._delay_us[slot, camera])
        return None if np.isnan(value) else value

    def strobe(self, index: int) -> int | None:
        """The strobe's peak current reading for that frame. None if there is no record."""
        slot = index % self.capacity
        if index < 0 or int(self._index[slot]) != index:
            return None
        return int(self._strobe[slot])

    def exposed(self, index: int, camera: int) -> bool | None:
        """Whether the board saw the camera expose that frame. None if there is no record."""
        slot = index % self.capacity
        if index < 0 or int(self._index[slot]) != index:
            return None
        return not np.isnan(self._delay_us[slot, camera])
