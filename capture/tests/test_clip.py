"""The impact replay clip: which frames, how they are reduced, and what is sent."""

import numpy as np

from kestrel.capture.clip import build_clip, clip_indices, reduce_strip
from kestrel.capture.config import ClipConfig
from kestrel.capture.geometry import CameraView
from kestrel.capture.interfaces import CameraFrame
from kestrel.capture.ring import FrameRing

VIEW = CameraView(
    serial="A",
    strip=(0, 300, 16, 8),
    rest_px=(4.0, 304.0),
    ball_radius_px=2.0,
    px_per_mm=1.7,
    downrange=(1.0, 0.0),
)


def ring_with(indices, capacity=512) -> FrameRing:
    ring = FrameRing(capacity, 8, 16)
    for index in indices:
        image = np.full((8, 16), index % 251, dtype=np.uint8)
        ring.write(index, CameraFrame(frame_id=index, timestamp_ns=0, host_ns=0, image=image))
    return ring


def test_a_full_shot_is_filmed_frame_by_frame_past_the_follow_through():
    cfg = ClipConfig()
    # The ball was gone 9 frames after impact; the club is followed for 16.
    indices, stride = clip_indices(impact=100, closed=109, cfg=cfg)
    assert stride == 1 and indices == list(range(92, 117))
    # A shot that was followed for longer is filmed to its end.
    indices, stride = clip_indices(impact=100, closed=121, cfg=cfg)
    assert stride == 1 and indices[0] == 92 and indices[-1] == 121


def test_a_putt_is_thinned_and_keeps_the_frame_of_impact():
    cfg = ClipConfig()
    indices, stride = clip_indices(impact=1000, closed=1293, cfg=cfg)  # followed for 600 ms
    assert stride == 10 and len(indices) == cfg.max_frames == 32
    assert 1000 in indices and indices[0] == 980  # two before impact, to see the putter arrive
    assert indices[-1] == 1290 and set(np.diff(indices)) == {10}
    for closed in range(1100, 1300, 7):
        assert len(clip_indices(impact=1000, closed=closed, cfg=cfg)[0]) <= cfg.max_frames


def test_the_strip_is_reduced_by_averaging_blocks():
    image = np.arange(8 * 16, dtype=np.uint8).reshape(8, 16)
    small = reduce_strip(image, 2)
    assert small.shape == (4, 8) and small.dtype == np.uint8
    assert small[0, 0] == (0 + 1 + 16 + 17) // 4
    assert reduce_strip(image, 1).tolist() == image.tolist()
    assert reduce_strip(image[:7, :15], 2).shape == (
        3,
        7,
    )  # odd sizes lose their last row and column


def test_the_clip_message_says_where_and_when_its_frames_are():
    ring = ring_with(range(60, 140))
    message, payload = build_clip(
        ring, VIEW, ClipConfig(), shot_id="s1", camera=0, impact=100, closed=109, period_us=2050.0
    )
    assert (message.width, message.height, message.n_frames) == (8, 4, 25)
    assert len(payload) == 25 * 8 * 4
    assert (message.x, message.y, message.scale) == (0, 300, 2)
    assert (message.first_frame, message.stride, message.impact) == (92, 1, 8)
    assert message.fps == 1e6 / 2050.0
    frames = np.frombuffer(payload, dtype=np.uint8).reshape(25, 4, 8)
    assert [int(f[0, 0]) for f in frames] == list(range(92, 117))  # each frame holds its number


def test_a_lost_frame_is_filled_with_the_one_before_it():
    ring = ring_with([i for i in range(60, 140) if i not in (95, 96)])
    message, payload = build_clip(
        ring, VIEW, ClipConfig(), shot_id="s1", camera=0, impact=100, closed=109, period_us=2050.0
    )
    frames = np.frombuffer(payload, dtype=np.uint8).reshape(message.n_frames, 4, 8)
    assert message.n_frames == 25 and message.impact == 8
    assert [int(f[0, 0]) for f in frames[:6]] == [92, 93, 94, 94, 94, 97]


def test_a_clip_whose_frames_the_ring_no_longer_holds_is_not_made():
    # The frames the club's follow-through would be in have not arrived yet.
    ring = ring_with(range(60, 112))
    message, payload = build_clip(
        ring, VIEW, ClipConfig(), shot_id="s1", camera=0, impact=100, closed=109, period_us=2050.0
    )
    frames = np.frombuffer(payload, dtype=np.uint8).reshape(message.n_frames, 4, 8)
    assert [int(f[0, 0]) for f in frames[-6:]] == [111] * 6  # the last frame held, repeated

    # Nothing at all from the time of the shot: no clip.
    gone = ring_with(range(600, 700), capacity=64)
    assert (
        build_clip(
            gone, VIEW, ClipConfig(), shot_id="s1", camera=0, impact=100, closed=109,
            period_us=2050.0,
        )
        is None
    )  # fmt: skip
