"""The club's approach in a shot bundle: which area, which frames, and when nothing is sent."""

import numpy as np
import pytest

from kestrel.capture.config import ClubCropConfig
from kestrel.capture.shot import add_club_crops, club_rect, look_for_club, reduce_block
from kestrel.protocol.bundle import BundleBuilder
from kestrel.protocol.messages import CROP_CLUB, CROP_CLUB_BACKGROUND, MODE_DOUBLE, Timing

TIMING = Timing(
    period_us=2050.0, exposure_us=1300.0, flash_offsets_us=(50.0, 1250.0), flash_width_us=20.0
)
STRIP = (0, 300, 1440, 480)
IMPACT = 100


def test_the_area_runs_from_behind_the_ball_to_just_past_it():
    cfg = ClubCropConfig()
    # 1.7 pixels per mm: 300 mm behind is 510 px, 30 mm ahead 51 px, 110 mm to a side 187 px.
    x, y, w, h = club_rect(STRIP, (700.0, 540.0), 1.7, True, cfg)
    assert (x, x + w) == (190, 750) and (y, y + h) == (353, 727)
    assert w % cfg.scale == 0 and h % cfg.scale == 0
    # The other way round when downrange is toward lower columns.
    x, y, w, h = club_rect(STRIP, (700.0, 540.0), 1.7, False, cfg)
    assert (x, x + w) == (649, 1209)
    # Cut off at the strip's edges: the real ball lies nearer the uprange edge than 300 mm.
    x, y, w, h = club_rect(STRIP, (437.0, 400.0), 1.7, True, cfg)
    assert x == 0 and x + w == 488 and y == 300 and y + h <= 587
    assert club_rect(STRIP, (-900.0, 540.0), 1.7, True, cfg) is None


def test_reducing_takes_the_mean_of_each_block():
    picture = np.arange(24, dtype=np.uint8).reshape(4, 6)
    small = reduce_block(picture, 2)
    assert small.shape == (2, 3) and small.dtype == np.uint8
    assert small[0, 0] == (0 + 1 + 6 + 7) // 4 and small[1, 2] == (16 + 17 + 22 + 23) // 4
    assert np.array_equal(reduce_block(picture, 1), picture)


class Camera:
    """Frames of one camera: a flat mat, and a bright block that comes in from the left."""

    def __init__(self, builder, cam, *, arrives=5, step=28, moving_early=False, missing=()):
        self.rect = (0, 300, 200, 80)
        self.arrives = arrives  # frames before impact at which the club comes into view
        self.step = step  # pixels it moves in a frame
        self.moving_early = moving_early
        self.missing = set(missing)
        self.frames = {
            index: builder.add_frame(
                cam, frame_index=index, frame_id=index, timestamp_ns=index, exposure_delay_us=20.0
            )
            for index in range(IMPACT - 15, IMPACT + 3)
        }

    def pixels(self, index):
        if index in self.missing:
            return None
        picture = np.full((80, 200), 50, np.uint8)
        back = IMPACT - index  # frames before impact
        if 0 < back <= self.arrives:
            x = 150 - self.step * back
            picture[20:60, max(0, x) : max(0, x + 30)] = 110
        if self.moving_early and back > 40:
            picture[10:40, 3 * back : 3 * back + 30] = 110  # something crossing the ground
        return picture

    def look(self, cfg):
        return look_for_club(
            self.frames, self.rect, cfg, impact=IMPACT, period_us=2050.0, pixels=self.pixels
        )


def builder():
    return BundleBuilder(
        shot_id="t", mode=MODE_DOUBLE, timing=TIMING, serials=("A", "B"), calibration_id="c"
    )


def crops(bundle, cam, kind):
    return {
        f.frame_index: c for f in bundle.shot.cameras[cam].frames for c in f.crops if c.kind == kind
    }


def test_both_cameras_get_the_same_frames_and_the_ground_before_the_swing():
    cfg = ClubCropConfig()
    b = builder()
    # Camera 0 sees the club for five frames, camera 1 only for the last four.
    looks = [Camera(b, 0, arrives=5).look(cfg), Camera(b, 1, arrives=4).look(cfg)]
    assert sorted(looks[0].seen) == [95, 96, 97, 98, 99] and sorted(looks[1].seen) == [
        96,
        97,
        98,
        99,
    ]
    assert add_club_crops(b, looks, cfg) == [96, 97, 98, 99]
    bundle = b.build()
    for cam in (0, 1):
        club = crops(bundle, cam, CROP_CLUB)
        assert sorted(club) == [96, 97, 98, 99]
        (ground,) = crops(bundle, cam, CROP_CLUB_BACKGROUND).items()
        # On the bundle's first frame, reduced like the rest, over the same area.
        assert ground[0] == IMPACT - 15
        for crop in [*club.values(), ground[1]]:
            assert (crop.x, crop.y, crop.w, crop.h, crop.scale) == (0, 300, 100, 40, 2)
        assert np.all(bundle.patch(ground[1]) == 50)  # the mat alone
        assert bundle.patch(club[99]).max() == 110


def test_a_slow_club_is_thinned_to_a_few_frames_spread_out():
    cfg = ClubCropConfig()  # looks at 8 frames, sends at most 4
    b = builder()
    looks = [Camera(b, cam, arrives=12, step=14).look(cfg) for cam in (0, 1)]
    assert len(looks[0].seen) == 8
    kept = add_club_crops(b, looks, cfg)
    # The earliest and the last before impact are always among them.
    assert kept == [92, 94, 97, 99]
    assert sorted(crops(b.build(), 1, CROP_CLUB)) == kept


def test_nothing_is_sent_without_a_clean_ground_or_with_too_little_club():
    cfg = ClubCropConfig()
    # Something was already moving over the ground when its picture was taken.
    assert Camera(builder(), 0, moving_early=True).look(cfg) is None
    # No club in view before impact at all.
    assert Camera(builder(), 0, arrives=0).look(cfg) is None
    # The ground frames are not to be had (dropped, or older than the ring).
    gone = range(IMPACT - 60, IMPACT - 40)
    assert Camera(builder(), 0, missing=gone).look(cfg) is None

    # One camera has nothing: nothing for either.
    b = builder()
    assert add_club_crops(b, [Camera(b, 0).look(cfg), None], cfg) == []
    # Only one frame in which both see the club: nothing to measure a movement from.
    b = builder()
    looks = [Camera(b, 0, arrives=5).look(cfg), Camera(b, 1, arrives=1).look(cfg)]
    assert add_club_crops(b, looks, cfg) == []
    assert not crops(b.build(), 0, CROP_CLUB) and not crops(b.build(), 0, CROP_CLUB_BACKGROUND)

    # A frame of the approach that was dropped is skipped; the rest still go.
    b = builder()
    looks = [Camera(b, 0, missing=[97]).look(cfg), Camera(b, 1).look(cfg)]
    assert add_club_crops(b, looks, cfg) == [95, 96, 98, 99]


@pytest.mark.parametrize("scale", [1, 2, 3, 4, 16, 17])
def test_a_reduced_picture_is_the_mean_of_its_blocks(scale):
    noise = np.random.default_rng(1).integers(0, 256, (101, 143), dtype=np.uint8)
    white = np.full((101, 143), 255, dtype=np.uint8)  # the largest sums there can be
    for image in (noise, white):
        small = reduce_block(image, scale)
        assert small.dtype == np.uint8 and small.shape == (101 // scale, 143 // scale)
        for y, x in np.ndindex(small.shape):
            block = image[y * scale : (y + 1) * scale, x * scale : (x + 1) * scale]
            assert small[y, x] == int(block.sum()) // scale**2
