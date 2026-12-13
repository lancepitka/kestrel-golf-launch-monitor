"""Pair ball images between the two cameras and turn each pair into a 3D point.

A point in the room is seen by both cameras along two rays, which meet there. Rays
to the wrong image pass far apart: two flash images of one ball are at least a ball
diameter apart along the flight path, and the cameras sit side by side across that
path. So the gap between the rays is the test: the pairing with the smallest gaps
wins, and a pair whose rays miss by more than the limit is dropped.
"""

from dataclasses import dataclass

import numpy as np

from kestrel.calibration.model import StereoRig

from .ball import BallImage
from .config import StereoConfig


@dataclass(frozen=True)
class StereoPoint:
    position_mm: np.ndarray  # room frame
    gap_mm: float  # closest approach of the two rays
    images: tuple[BallImage, BallImage]  # camera 0, camera 1


def match(
    rig: StereoRig, images0: list[BallImage], images1: list[BallImage], cfg: StereoConfig
) -> list[StereoPoint]:
    if not images0 or not images1:
        return []
    index0, index1 = np.meshgrid(np.arange(len(images0)), np.arange(len(images1)), indexing="ij")
    px0 = np.array([[images0[i].u, images0[i].v] for i in index0.ravel()])
    px1 = np.array([[images1[j].u, images1[j].v] for j in index1.ravel()])
    points, gaps = rig.triangulate(px0, px1)

    matched: list[StereoPoint] = []
    taken0: set[int] = set()
    taken1: set[int] = set()
    for k in np.argsort(gaps):  # closest-meeting rays first
        i, j = int(index0.ravel()[k]), int(index1.ravel()[k])
        if gaps[k] > cfg.max_ray_gap_mm:
            break
        if i in taken0 or j in taken1:
            continue
        taken0.add(i)
        taken1.add(j)
        matched.append(StereoPoint(points[k], float(gaps[k]), (images0[i], images1[j])))
    return sorted(matched, key=lambda p: p.position_mm[0])
