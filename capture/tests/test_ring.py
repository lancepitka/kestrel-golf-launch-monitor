"""Ring buffer, frame numbering and telemetry log."""

import numpy as np
import pytest

from kestrel.capture.interfaces import CameraFrame
from kestrel.capture.ring import FrameIndexer, FrameRing, TelemetryLog

PERIOD_NS = 2_050_000


def frame(value: int, frame_id: int = 0, timestamp_ns: int = 0) -> CameraFrame:
    return CameraFrame(
        frame_id=frame_id,
        timestamp_ns=timestamp_ns,
        host_ns=123,
        image=np.full((4, 6), value, dtype=np.uint8),
    )


def test_ring_holds_the_last_frames_by_trigger_index():
    ring = FrameRing(8, 4, 6)
    assert ring.latest == -1 and not ring.has(0) and ring.image(0) is None
    for index in range(20):
        ring.write(index, frame(index, frame_id=100 + index, timestamp_ns=index * PERIOD_NS))
    assert ring.latest == 19 and ring.oldest == 12
    assert not ring.has(11)  # overwritten
    assert ring.has(12) and ring.has(19) and not ring.has(20) and not ring.has(-1)
    assert int(ring.image(15)[0, 0]) == 15
    assert ring.info(15) == (115, 15 * PERIOD_NS, 123)
    assert ring.info(3) is None


def test_ring_copies_the_pixels_it_is_given():
    ring = FrameRing(4, 4, 6)
    source = frame(7)
    ring.write(0, source)
    source.image[:] = 99  # the camera reuses its buffer
    assert int(ring.image(0).max()) == 7


def test_a_frame_that_never_arrived_is_an_empty_slot():
    ring = FrameRing(8, 4, 6)
    ring.write(0, frame(1))
    ring.write(2, frame(3))
    assert ring.has(0) and not ring.has(1) and ring.has(2)
    ring.clear()
    assert ring.latest == -1 and not ring.has(0) and not ring.has(2)


def test_ring_needs_room():
    with pytest.raises(ValueError):
        FrameRing(1, 4, 6)


def test_frames_are_numbered_from_the_first_one():
    indexer = FrameIndexer(PERIOD_NS)
    # The camera's FrameID and clock both start anywhere.
    numbers = [indexer.index(500 + i, 9_000_000_000 + i * PERIOD_NS) for i in range(5)]
    assert numbers == [0, 1, 2, 3, 4]
    assert (indexer.dropped, indexer.missed, indexer.confused) == (0, 0, 0)


def test_a_frame_lost_on_the_way_leaves_a_gap_in_the_numbers():
    indexer = FrameIndexer(PERIOD_NS)
    assert indexer.index(10, 0) == 0
    # FrameID 11 never arrived: the camera exposed it, the link lost it.
    assert indexer.index(12, 2 * PERIOD_NS) == 2
    assert (indexer.dropped, indexer.missed) == (1, 0)


def test_a_trigger_the_camera_ignored_also_leaves_a_gap():
    indexer = FrameIndexer(PERIOD_NS)
    assert indexer.index(10, 0) == 0
    # FrameID goes up by one, but two periods passed: one trigger made no frame.
    assert indexer.index(11, 2 * PERIOD_NS) == 2
    assert (indexer.dropped, indexer.missed) == (0, 1)
    assert indexer.index(12, 3 * PERIOD_NS) == 3


def test_numbering_tolerates_a_camera_clock_that_runs_fast_or_slow():
    for ppm in (-100, 100):
        indexer = FrameIndexer(PERIOD_NS)
        rate = 1 + ppm / 1e6
        last = 0
        for i in range(0, 5000, 7):  # frames lost in sixes, for good measure
            last = indexer.index(i, round(i * PERIOD_NS * rate))
        assert last == 4998 and indexer.confused == 0


def test_numbering_starts_again_after_a_reset():
    indexer = FrameIndexer(PERIOD_NS)
    indexer.index(1, 0)
    indexer.index(2, PERIOD_NS)
    indexer.reset(4_000_000)
    assert indexer.index(40, 77) == 0
    assert indexer.index(41, 77 + 4_000_000) == 1


def test_a_clock_that_disagrees_with_the_frame_id_is_counted():
    indexer = FrameIndexer(PERIOD_NS)
    indexer.index(1, 0)
    # Three frames exposed in what the clock says was one period.
    assert indexer.index(4, PERIOD_NS) == 3
    assert indexer.confused == 1


def test_telemetry_is_looked_up_by_trigger_index():
    log = TelemetryLog(capacity=16)
    log.add(5, (12.9, None), 310)
    assert log.exposure_delay_us(5, 0) == pytest.approx(12.9)
    assert log.exposure_delay_us(5, 1) is None
    assert log.exposed(5, 0) is True and log.exposed(5, 1) is False
    assert log.exposed(6, 0) is None and log.exposure_delay_us(6, 0) is None
    log.add(21, (13.0, 13.1), 300)  # same slot as 5
    assert log.exposed(5, 0) is None and log.exposed(21, 1) is True
    log.clear()
    assert log.exposed(21, 0) is None and log.latest == -1
