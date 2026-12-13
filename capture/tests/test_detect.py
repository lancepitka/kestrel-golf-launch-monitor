"""The frame-rate checks: is there a ball, has it been disturbed, where is it now."""

import math

import numpy as np

from kestrel.capture.config import ImpactConfig, ReadyConfig
from kestrel.capture.detect import RestWatch, bright_box, find_ball, reduce

REST = (200.0, 420.0)


def test_finds_a_ball_near_the_rest_point(scene):
    for centre in [(200.0, 420.0), (231.5, 398.0), (165.0, 455.5)]:
        found = find_ball(scene.frame(balls=[centre]), scene.view, ReadyConfig())
        assert found is not None
        assert math.dist(found, centre) < 1.0


def test_an_empty_mat_is_not_a_ball(scene):
    assert find_ball(scene.frame(), scene.view, ReadyConfig()) is None


def test_a_strongly_textured_mat_is_not_a_ball(scene):
    # Bright grains well above a fixed contrast step; the threshold has to follow the mat.
    rough = type(scene)(seed=3, texture=0.4)
    assert (rough.frame() > 60 + ReadyConfig().min_contrast_dn).mean() > 0.02
    assert find_ball(rough.frame(), rough.view, ReadyConfig()) is None
    found = find_ball(rough.frame(balls=[REST]), rough.view, ReadyConfig())
    assert found is not None and math.dist(found, REST) < 1.0


def test_a_ball_far_from_the_rest_point_is_not_looked_for(scene):
    assert find_ball(scene.frame(balls=[(520.0, 420.0)]), scene.view, ReadyConfig()) is None


def test_things_that_are_not_one_ball_are_refused(scene):
    cfg = ReadyConfig()
    hand = scene.frame(cover=(150, 380, 110, 90, 200.0))
    assert find_ball(hand, scene.view, cfg) is None
    two = scene.frame(balls=[(185.0, 420.0), (232.0, 424.0)])
    assert find_ball(two, scene.view, cfg) is None
    ball_under_club = scene.frame(balls=[REST], cover=(60, 400, 120, 40, 190.0))
    assert find_ball(ball_under_club, scene.view, cfg) is None


def watch_on(scene, centre=REST) -> RestWatch:
    watch = RestWatch(scene.view, centre, ImpactConfig())
    for _ in range(8):
        watch.add_reference(scene.frame(balls=[centre]))
    assert watch.finish_reference()
    return watch


def test_a_ball_at_rest_looks_like_its_reference(scene):
    watch = watch_on(scene)
    assert max(watch.changed(scene.frame(balls=[REST])) for _ in range(50)) < 0.01


def test_a_ball_that_has_gone_or_moved_does_not(scene):
    watch = watch_on(scene)
    trigger = ImpactConfig().trigger_fraction
    assert watch.changed(scene.frame()) > 0.4
    assert watch.changed(scene.frame(balls=[(REST[0] + 2 * 20.0, REST[1])])) > 0.4
    # Half a radius of movement is already enough to notice.
    assert watch.changed(scene.frame(balls=[(REST[0] + 10.0, REST[1])])) > trigger
    # A hand over the ball.
    assert watch.changed(scene.frame(balls=[REST], cover=(150, 380, 110, 90, 150.0))) > trigger


def test_a_watch_with_no_reference_frames_is_not_usable(scene):
    assert not RestWatch(scene.view, REST, ImpactConfig()).finish_reference()


def test_the_tracker_boxes_what_has_appeared(scene):
    before = reduce(scene.frame(balls=[REST]), 4)
    after = scene.frame(balls=[(400.0, 430.0), (470.0, 434.0)])
    box = bright_box(reduce(after, 4), before, 25.0, 4)
    x, y, w, h = box
    # Both new ball images, to within the reduced frame's resolution. Rows are strip rows.
    assert abs(x - 380) <= 4 and abs(x + w - 490) <= 4
    assert abs(y - (410 - 300)) <= 4 and abs(y + h - (454 - 300)) <= 4


def test_the_tracker_sees_nothing_when_nothing_is_new(scene):
    before = reduce(scene.frame(balls=[REST]), 4)
    assert bright_box(reduce(scene.frame(balls=[REST]), 4), before, 25.0, 4) is None
    assert bright_box(reduce(scene.frame(), 4), before, 25.0, 4) is None  # darker is not new


def test_the_tracker_leaves_out_the_place_where_the_ball_lay(scene):
    # A ball with a dark mark on it: once it has gone, the mat is brighter than the mark was.
    marked = scene.frame(balls=[REST]).copy()
    marked[110:130, 190:210] = 5
    before = reduce(marked, 4)
    after = reduce(scene.frame(balls=[(500.0, 420.0)]), 4)
    fooled = bright_box(after, before, 25.0, 4)
    assert fooled[0] < 220  # the box stretches back to the rest point
    ignore = (
        slice((120 - 26) // 4, (120 + 26) // 4 + 1),
        slice((200 - 26) // 4, (200 + 26) // 4 + 1),
    )
    box = bright_box(after, before, 25.0, 4, ignore)
    assert abs(box[0] - 480) <= 4 and abs(box[2] - 40) <= 8


def test_reduce_keeps_every_nth_pixel_as_signed():
    image = np.arange(64, dtype=np.uint8).reshape(8, 8)
    small = reduce(image, 4)
    assert small.dtype == np.int16 and small.tolist() == [[0, 4], [32, 36]]
