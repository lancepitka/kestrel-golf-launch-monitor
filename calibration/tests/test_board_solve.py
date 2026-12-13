"""The calibration board and the three solves, on exact geometry: no simulator.

A rig is built by hand, board corners are projected through it with a little noise,
and the solves must get the rig back.
"""

import cv2
import numpy as np
import pytest

from kestrel.calibration import board as board_module
from kestrel.calibration import solve
from kestrel.calibration.board import BoardFinder, BoardView
from kestrel.calibration.config import CalibrateConfig
from kestrel.calibration.model import Camera, StereoRig
from kestrel.calibration.session import CameraInfo, Session, SessionError, SessionInfo, write_image

CFG = CalibrateConfig()
SIZE = (1440, 1080)
OBJECT = board_module.corner_positions(CFG.board)
WIDTH, HEIGHT = board_module.size_mm(CFG.board)
FACE_UP = np.array([[1.0, 0, 0], [0, -1.0, 0], [0, 0, -1.0]])  # the board's z points down


def turn(rx: float, ry: float, rz: float) -> np.ndarray:
    return cv2.Rodrigues(np.array([0, 0, rz]))[0] @ cv2.Rodrigues(np.array([rx, ry, 0.0]))[0]


def make_rig(downrange_mm: float = 450.0) -> StereoRig:
    """Two cameras 300 mm apart, 2.7 m up, pitched 6 degrees, each a little off its design."""
    cameras = []
    looking_down = np.array([[1.0, 0, 0], [0, -1.0, 0], [0, 0, -1.0]])
    for index, (side, focal, cx, cy, tilt) in enumerate(
        [
            (+1, 4650.0, 712.0, 547.0, (0.004, 0.11, 0.006)),
            (-1, 4622.0, 728.0, 533.0, (-0.005, 0.1, -0.004)),
        ]
    ):
        R = turn(*tilt) @ looking_down
        centre = np.array([downrange_mm + 2.0 * side, side * 150.0 + 1.5, 2700.0 - 3.0 * side])
        cameras.append(
            Camera(
                serial=f"CAM{index}",
                K=np.array([[focal, 0, cx], [0, focal, cy], [0, 0, 1.0]]),
                dist=np.array([-0.02, 0.0, 0.0, 0.0, 0.0]),
                R=R,
                t=-R @ centre,
                image_size=SIZE,
                strip_offset_y=0,
                strip_height=480,
            )
        )
    return solve.centre_strips(StereoRig(cameras=tuple(cameras), calibration_id="truth"))


def see(cam: Camera, R: np.ndarray, centre, rng=None, noise_px: float = 0.1) -> BoardView:
    """The board with its centre at `centre` (room, mm), turned by R, as `cam` sees it."""
    t = np.asarray(centre, dtype=float) - R @ np.array([WIDTH / 2, HEIGHT / 2, 0.0])
    pixels = cam.project(OBJECT @ R.T + t)
    inside = (
        (pixels[:, 0] > 8)
        & (pixels[:, 0] < SIZE[0] - 9)
        & (pixels[:, 1] > 8)
        & (pixels[:, 1] < SIZE[1] - 9)
    )
    ids = np.nonzero(inside)[0]
    pixels = pixels[ids]
    if rng is not None:
        pixels = pixels + rng.normal(0, noise_px, pixels.shape)
    return BoardView(ids=ids, pixels=pixels, markers=0)


def tilted_views(rig: StereoRig, count: int, seed: int = 0):
    rng = np.random.default_rng(seed)
    views = ({}, {})
    for number in range(count):
        tilt, direction = np.radians(rng.uniform(20, 40)), rng.uniform(0, 2 * np.pi)
        R = (
            turn(tilt * np.cos(direction), tilt * np.sin(direction), rng.uniform(-0.4, 0.4))
            @ FACE_UP
        )
        centre = [166 + rng.uniform(-150, 150), rng.uniform(-80, 80), rng.uniform(200, 400)]
        for camera in (0, 1):
            views[camera][number] = see(rig.cameras[camera], R, centre, rng)
    return views


def on_mat(rig: StereoRig, *, yaw_deg=0.0, offset=(0.0, 0.0), rng=None):
    R = turn(0, 0, np.radians(yaw_deg)) @ FACE_UP
    centre = [offset[0], offset[1], CFG.board.thickness_mm]
    return tuple(see(cam, R, centre, rng) for cam in rig.cameras)


@pytest.fixture(scope="module")
def rig() -> StereoRig:
    return make_rig()


@pytest.fixture(scope="module")
def solved(rig):
    views = tilted_views(rig, 20)
    lenses = tuple(solve.solve_lens(views[c], OBJECT, SIZE, CFG.lens) for c in (0, 1))
    stereo = solve.solve_stereo(views[0], views[1], OBJECT, lenses, SIZE, CFG.stereo, CFG.lens)
    return views, lenses, stereo


def assemble(rig, stereo, room) -> StereoRig:
    return solve.assemble(
        stereo, room, serials=("CAM0", "CAM1"), image_size=SIZE, strip_height=480,
        strip_offsets=None, calibration_id="solved",
    )  # fmt: skip


# ----------------------------------------------------------------------------- board


def test_board_geometry():
    assert OBJECT.shape == (15 * 7, 3)  # inner corners of 16 x 8 squares
    assert (WIDTH, HEIGHT) == (640.0, 320.0)
    assert np.allclose(OBJECT[0], [40, 40, 0]) and np.allclose(OBJECT[-1], [600, 280, 0])
    assert np.allclose(OBJECT[1] - OBJECT[0], [40, 0, 0])
    image = board_module.draw(CFG.board, 2.0)
    assert image.shape == (640, 1280) and image.dtype == np.uint8
    with pytest.raises(board_module.BoardError):
        board_module.make_board(CalibrateConfig().board.__class__(dictionary="DICT_NOPE"))


def test_a_measured_square_size_scales_the_board():
    cfg = CalibrateConfig()
    cfg.board.square_mm = 39.8
    assert board_module.size_mm(cfg.board) == pytest.approx((636.8, 318.4))
    assert np.allclose(board_module.corner_positions(cfg.board)[1], [79.6, 39.8, 0])


def drawn_view(homography: np.ndarray, px_per_mm: float = 4.0) -> np.ndarray:
    """The board drawn into a camera-sized image through `homography` (board mm -> pixels)."""
    texture = cv2.GaussianBlur(board_module.draw(CFG.board, px_per_mm), (0, 0), 1.2)
    # Texture pixel (i, j) is centred at board ((i + 0.5) / s, (j + 0.5) / s).
    to_mm = np.array(
        [[1 / px_per_mm, 0, 0.5 / px_per_mm], [0, 1 / px_per_mm, 0.5 / px_per_mm], [0, 0, 1]]
    )
    return cv2.warpPerspective(
        texture, homography @ to_mm, SIZE, flags=cv2.INTER_LINEAR, borderValue=120
    )


def test_the_board_is_found_to_a_fraction_of_a_pixel():
    homography = np.array([[1.9, 0.25, 90.0], [-0.2, 1.8, 310.0], [1.5e-4, -0.5e-4, 1.0]])
    image = drawn_view(homography)
    finder = BoardFinder(CFG.board)
    view = finder.find(image)
    assert len(view) == 105 and view.markers == 64
    expected = cv2.perspectiveTransform(OBJECT[view.ids, :2].reshape(-1, 1, 2), homography)
    error = np.linalg.norm(view.pixels - expected.reshape(-1, 2), axis=1)
    assert error.max() < 0.3 and np.sqrt(np.mean(error**2)) < 0.12

    # A crop of the sensor reports the same sensor coordinates.
    part = finder.find(np.ascontiguousarray(image[200:900, 300:1300]), origin=(300, 200))
    assert 30 < len(part) < 105
    both, at_full, at_part = np.intersect1d(view.ids, part.ids, return_indices=True)
    assert np.abs(view.pixels[at_full] - part.pixels[at_part]).max() < 0.2


def test_an_image_without_the_board():
    finder = BoardFinder(CFG.board)
    noise = np.random.default_rng(0).integers(90, 130, (1080, 1440)).astype(np.uint8)
    view = finder.find(noise)
    assert len(view) == 0 and view.pixels.shape == (0, 2)
    with pytest.raises(board_module.BoardError):
        finder.find(noise.astype(np.float32))


def test_a_board_drawn_the_old_way_needs_the_setting():
    # OpenCV before 4.6 laid out boards with an even number of rows differently. A
    # finder told the wrong layout gets no usable corners rather than wrong ones.
    old = CalibrateConfig()
    old.board.legacy_pattern = True
    texture = board_module.draw(old.board, 2.0)
    canvas = np.full((1080, 1440), 120, dtype=np.uint8)
    canvas[220:860, 80:1360] = texture
    assert len(BoardFinder(old.board).find(canvas)) == 105
    assert len(BoardFinder(CFG.board).find(canvas)) < CFG.lens.min_corners


# ----------------------------------------------------------------------------- solves


def test_the_lens_solve_recovers_each_camera(rig, solved):
    _, lenses, _ = solved
    for lens, cam in zip(lenses, rig.cameras, strict=True):
        assert lens.rms_px == pytest.approx(0.14, abs=0.03)  # 0.1 px of noise on each axis
        assert lens.K[0, 0] == pytest.approx(cam.K[0, 0], rel=0.002)
        assert lens.K[1, 1] == pytest.approx(lens.K[0, 0])  # square pixels
        assert np.abs(lens.K[:2, 2] - cam.K[:2, 2]).max() < 5.0
        assert lens.dist[0] == pytest.approx(-0.02, abs=0.004) and np.all(lens.dist[1:] == 0)
        assert len(lens.view_rms_px) == 20 and not lens.dropped and lens.corners > 1200


def test_the_stereo_solve_recovers_the_pair(rig, solved):
    _, _, stereo = solved
    c0, c1 = rig.cameras
    assert stereo.baseline_mm == pytest.approx(np.linalg.norm(c0.centre - c1.centre), abs=0.3)
    true_R = c1.R @ c0.R.T
    angle = np.degrees(np.arccos((np.trace(stereo.R @ true_R.T) - 1) / 2))
    assert angle < 0.05
    assert stereo.rms_px < 0.2 and len(stereo.views) == 20


def test_the_whole_calibration_measures_like_the_truth(rig, solved):
    _, _, stereo = solved
    room = solve.solve_room(*on_mat(rig, rng=np.random.default_rng(5)), stereo, CFG.board, CFG.room)
    assert room.rms_px < 0.2 and min(room.corners) > 50
    result = assemble(rig, stereo, room)
    diff = solve.compare(rig, result)
    assert diff["position_max_mm"] < 0.6
    assert diff["length_max_pct"] < 0.1  # 0.15 mph on a drive
    assert diff["vla_max_deg"] < 0.08 and diff["hla_max_deg"] < 0.08
    for found, true in zip(result.cameras, rig.cameras, strict=True):
        assert np.linalg.norm(found.centre - true.centre) < 4.0
        assert found.strip_offset_y == pytest.approx(true.strip_offset_y, abs=4)
        assert found.strip_offset_y % 2 == 0
    # The file form holds everything.
    again = StereoRig.from_calibration(result.to_calibration(created="2026-12-12"))
    assert solve.compare(result, again)["position_max_mm"] < 1e-6


def test_the_board_may_be_laid_either_way_round(rig, solved):
    _, _, stereo = solved
    one = solve.solve_room(*on_mat(rig), stereo, CFG.board, CFG.room)
    other = solve.solve_room(*on_mat(rig, yaw_deg=180.0), stereo, CFG.board, CFG.room)
    assert np.allclose(one.R, other.R, atol=1e-4) and np.allclose(one.t, other.t, atol=0.05)
    # Room +X points from the ball toward the unit, +Z up toward the cameras.
    result = assemble(rig, stereo, one)
    assert result.cameras[0].centre[0] > 300 and result.cameras[0].centre[2] > 2600
    assert result.cameras[0].centre[1] > 0 > result.cameras[1].centre[1]


def test_a_board_laid_off_the_cross_moves_the_origin_with_it(rig, solved):
    _, _, stereo = solved
    square = assemble(rig, stereo, solve.solve_room(*on_mat(rig), stereo, CFG.board, CFG.room))
    askew = assemble(
        rig,
        stereo,
        solve.solve_room(
            *on_mat(rig, yaw_deg=2.0, offset=(15.0, -10.0)), stereo, CFG.board, CFG.room
        ),
    )
    # The ball's rest point as the second calibration has it, in the first one's frame.
    pixels = [cam.project(np.zeros((1, 3))) for cam in askew.cameras]
    origin, _ = square.triangulate(*pixels)
    assert np.allclose(origin[0], [15.0, -10.0, 0.0], atol=0.05)
    ahead = [cam.project(np.array([[100.0, 0.0, 0.0]])) for cam in askew.cameras]
    point, _ = square.triangulate(*ahead)
    direction = np.degrees(np.arctan2(point[0, 1] - origin[0, 1], point[0, 0] - origin[0, 0]))
    assert direction == pytest.approx(2.0, abs=0.01)


def test_downrange_can_be_away_from_the_unit(rig, solved):
    _, _, stereo = solved
    cfg = CalibrateConfig()
    cfg.room.downrange = "away_from_unit"
    result = assemble(rig, stereo, solve.solve_room(*on_mat(rig), stereo, CFG.board, cfg.room))
    assert result.cameras[0].centre[0] < -300  # the unit is now uprange of the ball
    assert result.cameras[0].centre[1] < 0  # and camera 0 on the right: left and right swap too
    cfg.room.downrange = "sideways"
    with pytest.raises(solve.CalibrationFailed, match="not understood"):
        solve.solve_room(*on_mat(rig), stereo, CFG.board, cfg.room)


def test_a_unit_straight_overhead_cannot_tell_downrange():
    overhead = make_rig(downrange_mm=20.0)
    views = tilted_views(overhead, 12, seed=2)
    lenses = tuple(solve.solve_lens(views[c], OBJECT, SIZE, CFG.lens) for c in (0, 1))
    stereo = solve.solve_stereo(views[0], views[1], OBJECT, lenses, SIZE, CFG.stereo, CFG.lens)
    with pytest.raises(solve.CalibrationFailed, match="which way is downrange"):
        solve.solve_room(*on_mat(overhead), stereo, CFG.board, CFG.room)


def test_the_room_solve_works_from_one_camera(rig, solved):
    _, _, stereo = solved
    view0, view1 = on_mat(rig)
    nothing = BoardView(ids=np.zeros(0, dtype=int), pixels=np.zeros((0, 2)), markers=0)
    both = solve.solve_room(view0, view1, stereo, CFG.board, CFG.room)
    for pair in ((view0, nothing), (nothing, view1)):
        one = solve.solve_room(*pair, stereo, CFG.board, CFG.room)
        assert np.allclose(one.t, both.t, atol=2.0) and np.allclose(one.R, both.R, atol=2e-3)
    with pytest.raises(solve.CalibrationFailed, match="not found"):
        solve.solve_room(nothing, nothing, stereo, CFG.board, CFG.room)


def test_bad_views_are_dropped_and_too_few_is_an_error(rig, solved):
    views, _, _ = solved
    spoiled = dict(views[0])
    rng = np.random.default_rng(1)
    bad = spoiled[3]
    spoiled[3] = BoardView(
        ids=bad.ids, pixels=bad.pixels + rng.normal(0, 6.0, bad.pixels.shape), markers=0
    )
    spoiled[5] = BoardView(ids=bad.ids[:5], pixels=bad.pixels[:5], markers=0)
    spoiled[6] = BoardView(ids=np.zeros(0, dtype=int), pixels=np.zeros((0, 2)), markers=0)
    lens = solve.solve_lens(spoiled, OBJECT, SIZE, CFG.lens)
    assert set(lens.dropped) == {3, 5, 6}
    assert lens.dropped[5] == "only 5 corners" and lens.dropped[6] == "board not found"
    assert lens.dropped[3].startswith("error ") and lens.rms_px < 0.2
    # A view one camera dropped is not used for the stereo solve either.
    clean = solve.solve_lens(views[1], OBJECT, SIZE, CFG.lens)
    stereo = solve.solve_stereo(
        spoiled, views[1], OBJECT, (lens, clean), SIZE, CFG.stereo, CFG.lens
    )
    assert not {3, 5, 6} & set(stereo.views) and len(stereo.views) == 17

    few = {number: views[0][number] for number in range(4)}
    with pytest.raises(solve.CalibrationFailed, match="4 usable views"):
        solve.solve_lens(few, OBJECT, SIZE, CFG.lens)
    with pytest.raises(solve.CalibrationFailed, match="stereo solve needs"):
        solve.solve_stereo(few, {9: views[1][9]}, OBJECT, (lens, clean), SIZE, CFG.stereo, CFG.lens)
    cfg = CalibrateConfig()
    cfg.lens.distortion = "fisheye"
    with pytest.raises(solve.CalibrationFailed, match="lens.distortion"):
        solve.solve_lens(views[0], OBJECT, SIZE, cfg.lens)


def test_two_calibrations_compared(rig):
    same = solve.compare(rig, rig)
    assert same["position_max_mm"] < 1e-6 and same["vla_max_deg"] < 1e-6
    # The same unit hung 10 mm lower reads every height 10 mm more, and nothing else.
    lower = StereoRig(
        cameras=tuple(
            Camera(
                **{
                    **{f: getattr(c, f) for f in c.__dataclass_fields__},
                    "t": c.t - c.R @ [0, 0, 10.0],
                }
            )
            for c in rig.cameras
        )
    )
    diff = solve.compare(rig, lower)
    assert diff["height_max_mm"] == pytest.approx(10.0, abs=1e-6)
    assert diff["position_max_mm"] == pytest.approx(10.0, abs=1e-6)
    assert diff["length_max_pct"] < 1e-6 and diff["vla_max_deg"] < 1e-6


# ----------------------------------------------------------------------------- session


def test_a_session_folder(tmp_path):
    info = SessionInfo(
        cameras=[CameraInfo(serial="A", image_size=SIZE), CameraInfo(serial="B", image_size=SIZE)]
    )
    session = Session.create(tmp_path / "s", info)
    frame = np.zeros((1080, 1440), dtype=np.uint8)
    write_image(session.view_path(0, 0), frame)
    write_image(session.view_path(0, 1), frame)
    write_image(session.view_path(7, 1), frame)
    write_image(session.folder / "notes.png", frame)  # ignored
    loaded = Session.load(session.folder)
    assert loaded.info == info and loaded.image_size == SIZE
    assert {n: sorted(files) for n, files in loaded.views().items()} == {0: [0, 1], 7: [1]}
    assert loaded.read(loaded.view_path(7, 1)).shape == (1080, 1440)

    write_image(session.room_path(0), frame[:480])
    with pytest.raises(SessionError, match="full sensor"):
        loaded.read(session.room_path(0))
    with pytest.raises(SessionError, match="not a calibration session"):
        Session.load(tmp_path / "nowhere")
    (session.folder / "session.json").write_text('{"cameras": []}')
    with pytest.raises(SessionError, match="expected 2 cameras"):
        Session.load(session.folder)
