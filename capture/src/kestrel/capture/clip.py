"""The impact replay clip (project notes 10.7): a short, reduced film of a shot.

It is for people to watch, not for measurement: one camera's whole strip, reduced,
from a little before impact until the club has gone through. It is cut from the ring
after the shot bundle has been sent, so it never delays the ball data.

The frames are as the camera took them. With two flashes per frame the ball appears
twice in each, which is what the measurement sees too.
"""

import numpy as np

from kestrel.protocol import messages

from .config import ClipConfig
from .geometry import CameraView
from .ring import FrameRing
from .shot import reduce_block


def clip_indices(impact: int, closed: int, cfg: ClipConfig) -> tuple[list[int], int]:
    """The frames of a clip, and how many captured frames lie between two of them.

    The clip runs from `pre_frames` before impact to the end of the shot, and at least
    `post_frames` past impact so that the club's follow-through is in it. A long shot
    (a putt) is thinned to every Nth frame so that the clip is never more than
    `max_frames` long. The frame of impact is always one of them, with at least two
    before it.
    """
    last = max(closed, impact + cfg.post_frames)
    stride = 1
    while True:
        before = max(2, cfg.pre_frames // stride)
        after = (last - impact) // stride
        if before + 1 + after <= max(4, cfg.max_frames):
            break
        stride += 1
    return [impact + stride * k for k in range(-before, after + 1)], stride


reduce_strip = reduce_block  # the strip reduced: every block of pixels becomes its mean


def build_clip(
    ring: FrameRing,
    view: CameraView,
    cfg: ClipConfig,
    *,
    shot_id: str,
    camera: int,
    impact: int,
    closed: int,
    period_us: float,
) -> tuple[messages.Replay, bytes] | None:
    """Cut the clip of one shot out of a camera's ring. None if its frames have gone.

    A frame the ring does not hold (lost on its way from the camera) is filled with
    the one before it, so the film keeps its timing.
    """
    indices, stride = clip_indices(impact, closed, cfg)
    frames: list[np.ndarray] = []
    for index in indices:
        image = ring.image(index)
        small = None if image is None else reduce_strip(image, cfg.scale)
        if small is None or not ring.has(index):  # lost, or overwritten while it was read
            if not frames:
                continue  # nothing to repeat yet: the clip starts later
            small = frames[-1]
        frames.append(small)
    missing = len(indices) - len(frames)
    if not frames or missing > len(indices) // 2:
        return None
    height, width = frames[0].shape
    message = messages.Replay(
        shot_id=shot_id,
        camera=camera,
        width=width,
        height=height,
        n_frames=len(frames),
        fps=1e6 / (period_us * stride),
        x=view.strip[0],
        y=view.strip[1],
        scale=cfg.scale,
        first_frame=indices[missing],
        stride=stride,
        impact=max(0, indices.index(impact) - missing),
    )
    return message, b"".join(frame.tobytes() for frame in frames)
