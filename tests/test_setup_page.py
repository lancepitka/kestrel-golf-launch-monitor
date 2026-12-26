"""The Setup page: the tool behind it, fed stills of the simulated unit's setup scene;
its web requests; and a whole first setup, from a unit with no calibration to a
measured shot, through the real capture daemon and analysis service."""

import asyncio
import functools
import json

import cv2
import numpy as np
import pytest

from kestrel.analysis import placement
from kestrel.analysis.ballcheck import BALL_RADIUS_MM, with_origin_at
from kestrel.analysis.config import AnalysisConfig, PlacementConfig, UpdateConfig, ViewerConfig
from kestrel.analysis.service import AnalysisService
from kestrel.analysis.setup import SetupRefused, SetupTool
from kestrel.analysis.update import AppUpdate, UnitUpdate
from kestrel.analysis.viewer import Viewer
from kestrel.calibration import solve
from kestrel.calibration.config import LensConfig
from kestrel.calibration.model import StereoRig
from kestrel.calibration.session import Session
from kestrel.capture.config import CaptureConfig
from kestrel.capture.daemon import CaptureDaemon
from kestrel.protocol import calibfile, messages
from kestrel.protocol.result import BallLaunch
from kestrel.sim.backend import open_hardware
from kestrel.sim.scene import SetupScene
from kestrel.sim.world import ManualClock

TIMING = messages.Timing(
    period_us=20000.0, exposure_us=1300.0, flash_offsets_us=(20.0,), flash_width_us=20.0
)


def scenario(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 300))

    return wrapper


@pytest.fixture(scope="module")
def scene(sim) -> SetupScene:
    return SetupScene(sim)


class FakeService:
    """What the Setup tool needs of the analysis service, with a capture unit connected."""

    def __init__(self, rig: StereoRig | None = None) -> None:
        self.rig = rig
        self.pi_connected = True
        self.unit_address, self.unit_problem = "127.0.0.1:5378", ""
        self.pi_supports_setup = True
        self.pi_hello = messages.Hello(software_version="pi", camera_serials=["a", "b"])
        self.pi_status = messages.Status(ready=False, ball_detected=False, state="setup")
        self.sent: list[messages.Message] = []
        self.installed: list[calibfile.Calibration] = []
        self.pi_supports_update = False
        updates = UpdateConfig(pi_bundle="no-such-folder", releases_url="")
        self.unit_update = UnitUpdate(updates, self)
        self.app_update = AppUpdate(updates)

    @property
    def calibration(self):
        return None if self.rig is None else self.rig.to_calibration(created="2026-12-01")

    @property
    def pi_stats(self):
        return self.pi_status.stats

    def simulators(self):
        return [{"name": "opengolfsim", "connected": True}]

    def send_to_pi(self, message) -> bool:
        self.sent.append(message)
        return True

    async def install(self, calibration) -> str:
        self.installed.append(calibration)
        self.rig = StereoRig.from_calibration(calibration)
        return "The capture unit has it too."

    async def send_calibration(self, calibration) -> str:
        return "The capture unit has it too."


class Feed:
    """Stills of the setup scene, as the capture daemon would send them."""

    def __init__(self, tool: SetupTool, scene: SetupScene, *, swapped: bool = False) -> None:
        self.tool, self.scene, self.swapped = tool, scene, swapped
        self.sequence = 0

    async def still(self, count: int = 1) -> None:
        cams = self.scene.sim.truth.cameras
        for _ in range(count):
            self.sequence += 1
            order = (1, 0) if self.swapped else (0, 1)
            images = [self.scene.image(index, self.sequence) for index in order]
            described, offset = [], 0
            for slot, (index, image) in enumerate(zip(order, images, strict=True)):
                described.append(
                    messages.CameraStill(
                        camera=slot,
                        serial=cams[index].serial,
                        width=image.shape[1],
                        height=image.shape[0],
                        offset_y=0,
                        frame_id=self.sequence,
                        offset=offset,
                        length=image.size,
                    )  # fmt: skip
                )
                offset += image.size
            self.tool.on_still(
                messages.Still(sequence=self.sequence, cameras=described, timing=TIMING),
                b"".join(image.tobytes() for image in images),
            )
            await self.tool._examining

    async def follow(self) -> None:
        """Put in view what the tool last told the capture unit it is waiting for."""
        asked = [m for m in self.tool.service.sent if isinstance(m, messages.Setup)]
        await asyncio.to_thread(self.scene.expecting, asked[-1].expecting)


def tool_for(tmp_path, service: FakeService, **overrides) -> SetupTool:
    cfg = AnalysisConfig()
    cfg.setup.session_dir = str(tmp_path / "sessions")
    for name, value in overrides.items():
        setattr(cfg.setup, name, value)
    return SetupTool(cfg, service)


async def take_views(tool: SetupTool, feed: Feed, count: int) -> None:
    await tool.do("step", {"step": "views"})
    while len(tool.views) < count:
        before = len(tool.views)
        await feed.follow()
        await feed.still(4)
        assert len(tool.views) == before + 1, tool.state()["hint"]


@scenario
async def test_views_are_taken_by_themselves_and_solve_to_a_good_calibration(sim, scene, tmp_path):
    service = FakeService()
    tool = tool_for(tmp_path, service)
    feed = Feed(tool, scene)
    with pytest.raises(SetupRefused):
        await tool.do("no_such_thing", {})
    await tool.do("start", {})
    assert service.sent[-1] == messages.Setup(active=True, rate_hz=4.0, expecting="live")

    # The live view: how bright, how even and how sharp, once there are two to compare.
    await asyncio.to_thread(scene.show)
    await feed.still()
    assert tool.state()["cameras"][0]["sharpness"] is None
    await feed.still()
    state = tool.state()
    camera = state["cameras"][0]
    assert camera["present"] and camera["size"] == [1440, 1080] and camera["corners"] == 0
    assert 10 < camera["mean"] < 80 and camera["sharpness"] > 0 and len(camera["levels"]) == 4
    assert camera["warnings"] == ["the picture is dim: is the strobe on and aimed at the mat?"]
    picture = cv2.imdecode(np.frombuffer(tool.jpeg(0), np.uint8), cv2.IMREAD_COLOR)
    assert picture.shape == (540, 720, 3)
    full_size = cv2.imdecode(np.frombuffer(tool.jpeg(1, (700.0, 500.0)), np.uint8), 0)
    assert full_size.shape == (540, 720)
    assert np.abs(full_size.astype(int) - scene.image(1, 2)[230:770, 340:1060]).mean() < 3

    # Board views: each is taken once the board has been still for three stills, and
    # the capture unit is told which one is wanted next.
    await tool.do("step", {"step": "views"})
    await feed.follow()
    await feed.still(2)
    assert not tool.views and tool.state()["hint"] == "Hold it still…"
    assert tool.state()["cameras"][0]["corners"] > 40
    await feed.still(1)
    assert len(tool.views) == 1 and service.sent[-1].expecting == "views 1"
    # The board has not moved: nothing more is taken, however long it is held there.
    await feed.still(5)
    assert len(tool.views) == 1 and "move the board" in tool.state()["hint"]
    await take_views(tool, feed, 9)

    state = tool.state()
    session = Session.load(state["session"]["folder"])
    assert len(session.views()) == 9 and all(len(files) == 2 for files in session.views().values())
    assert [c.serial for c in session.info.cameras] == [c.serial for c in sim.truth.cameras]
    assert session.info.cameras[0].strip_offset_y is None  # a first calibration places the strips
    covered = np.array(state["session"]["coverage"])
    assert covered.shape == (2, 4, 6) and (covered > 0).mean() > 0.5
    assert sum(state["session"]["tilts"]["ways"]) == 9  # every one was tilted

    # A view can be taken back, and taken again by hand.
    await tool.do("undo_view", {})
    assert len(tool.views) == 8 and len(session.views()) == 8
    await tool.do("auto", {"on": False})
    await feed.follow()
    await feed.still(3)
    assert len(tool.views) == 8
    await tool.do("take_view", {})
    assert len(tool.views) == 9
    await tool.do("auto", {"on": True})

    # The board on the mat, then the solve.
    with pytest.raises(SetupRefused, match="flat on the mat"):
        await tool.do("solve", {"kind": "full"})
    await tool.do("step", {"step": "room"})
    await feed.follow()
    await feed.still(3)
    assert "Take the room view" in tool.state()["hint"]
    await tool.do("take_room", {})
    assert session.room_path(0).is_file() and min(tool.state()["session"]["room"]["corners"]) > 60
    with pytest.raises(SetupRefused, match="no calibration to keep"):
        await tool.do("solve", {"kind": "room"})
    await tool.do("solve", {"kind": "full"})
    result = tool.state()["result"]
    assert result["good"] and not result["swapped"] and not result["installed"]
    assert set(result["rms_px"]) == {"cam0", "cam1", "stereo", "room"}
    assert max(result["rms_px"].values()) < 0.3

    solved = StereoRig.from_calibration(tool.outcome)
    difference = solve.compare(solved, sim.truth)
    assert difference["position_max_mm"] < 1.0 and difference["length_max_pct"] < 0.2

    await tool.do("install", {})
    assert service.installed == [tool.outcome] and tool.state()["result"]["installed"]

    # After a bump: one more view of the board on the mat, and the room alone is solved.
    await tool.do("new_session", {})
    await tool.do("step", {"step": "room"})
    await feed.still(3)
    await tool.do("take_room", {})
    await tool.do("solve", {"kind": "room"})
    bumped = tool.state()["result"]
    assert bumped["kind"] == "room" and bumped["good"]
    again = solve.compare(StereoRig.from_calibration(tool.outcome), sim.truth)
    assert again["position_max_mm"] < 1.0
    # The strips of the calibration in use are kept.
    assert [c.strip_offset_y for c in tool.outcome.cameras] == [
        c.strip_offset_y for c in service.installed[0].cameras
    ]


@scenario
async def test_cameras_listed_the_wrong_way_round_are_swapped_by_the_solve(sim, scene, tmp_path):
    service = FakeService()
    tool = tool_for(tmp_path, service)
    feed = Feed(tool, scene, swapped=True)  # the right-hand camera is plugged in first
    await tool.do("start", {})
    await take_views(tool, feed, 7)
    await tool.do("step", {"step": "room"})
    await feed.follow()
    await feed.still(3)
    await tool.do("take_room", {})
    await tool.do("solve", {"kind": "full"})

    result = tool.state()["result"]
    assert result["swapped"] and result["good"]
    left, right = sim.truth.cameras
    assert [c.serial for c in tool.outcome.cameras] == [left.serial, right.serial]
    session = Session.load(tool.state()["session"]["folder"])
    assert [c.serial for c in session.info.cameras] == [left.serial, right.serial]
    assert len(tool.views) == 7 and len(session.views()) == 7
    solved = StereoRig.from_calibration(tool.outcome)
    assert solve.compare(solved, sim.truth)["position_max_mm"] < 1.0
    # What was learnt holds for further views: they go in the right way round.
    await tool.do("step", {"step": "views"})
    await feed.follow()
    await feed.still(4)
    assert len(tool.views) == 8
    assert session.read(session.view_path(7, 0)).shape == (1080, 1440)


@scenario
async def test_the_ball_check_measures_balls_on_the_mat(sim, scene, tmp_path):
    service = FakeService(sim.truth)
    tool = tool_for(tmp_path, service)
    feed = Feed(tool, scene)
    await tool.do("start", {})
    await tool.do("step", {"step": "check"})
    assert service.sent[-1].expecting == "mat"
    await feed.follow()
    await feed.still(3)
    await tool.do("take_mat", {})
    assert service.sent[-1].expecting == "balls 1"

    await asyncio.to_thread(scene.expecting, "balls 2")
    await feed.still(1)
    assert tool.state()["still"]["count"] == 1  # the scene changed: the averaging starts again
    await feed.still(2)
    await tool.do("measure", {})
    check = tool.state()["check"]
    assert len(check["balls"]) == 2
    first, second = check["balls"]
    assert abs(first["x_mm"]) < 1.0 and abs(first["y_mm"]) < 1.0
    assert abs(first["height_error_mm"]) < 1.5 and abs(second["height_error_mm"]) < 1.5
    assert abs(second["x_mm"] - 120.0) < 1.0 and abs(second["y_mm"] - 35.0) < 1.0
    assert any("ball 1 to ball 2: 125" in line for line in check["lines"])
    marked = cv2.imdecode(np.frombuffer(tool.jpeg(0), np.uint8), cv2.IMREAD_COLOR)
    assert (marked[..., 1].astype(int) - marked[..., 2] > 60).sum() > 100  # green circles

    with pytest.raises(SetupRefused, match="exactly one ball"):
        await tool.do("set_origin", {})
    await asyncio.to_thread(scene.show, None, [(8.0, -5.0)])
    await feed.still(3)
    await tool.do("measure", {})
    await tool.do("set_origin", {})
    moved = tool.state()["result"]
    assert moved["kind"] == "origin"
    assert "mm downrange and" in moved["lines"][0] and "mm to the right." in moved["lines"][0]
    assert np.allclose(tool.check["positions"][0][:2], [8.0, -5.0], atol=0.6)
    await tool.do("install", {})
    # With the new origin the same ball is at the rest point.
    await feed.still(3)
    await tool.do("measure", {})
    (ball,) = tool.state()["check"]["balls"]
    assert abs(ball["x_mm"]) < 0.5 and abs(ball["y_mm"]) < 0.5


# ---------------------------------------------------------------------- focus, aim, ball spot


def design() -> StereoRig:
    return placement.design_rig(
        PlacementConfig(), LensConfig(), ("L", "R"), (1440, 1080), strip_height=480
    )


@scenario
async def test_sharpness_is_measured_at_the_ball_or_where_the_picture_was_clicked(
    sim, scene, tmp_path
):
    tool = tool_for(tmp_path, FakeService(sim.truth))
    feed = Feed(tool, scene)
    await tool.do("start", {})
    await asyncio.to_thread(scene.show)
    await feed.still(2)
    state = tool.state()
    for camera, cam in zip(state["cameras"], sim.truth.cameras, strict=True):
        x, y, w, h = camera["focus"]
        assert np.allclose([x + w / 2, y + h / 2], cam.project(np.zeros((1, 3)))[0], atol=1)
        assert "corners" not in camera and "aim" not in camera
    assert not state["design"] and not state["focus_picked"]
    empty = [c["sharpness"] for c in state["cameras"]]

    # Something put down elsewhere does not change it; at the ball's spot it does.
    await asyncio.to_thread(scene.show, None, [(300.0, 40.0)])
    await feed.still(2)
    assert [c["sharpness"] for c in tool.state()["cameras"]] == pytest.approx(empty, rel=0.1)
    u, v = sim.truth.cameras[1].project(np.array([[300.0, 40.0, BALL_RADIUS_MM]]))[0]
    await tool.do("focus", {"camera": 1, "x": float(u), "y": float(v)})
    await feed.still(2)
    clicked = tool.state()
    assert clicked["focus_picked"] and clicked["cameras"][1]["sharpness"] > 1.5 * empty[1]
    assert clicked["cameras"][0]["sharpness"] == pytest.approx(empty[0], rel=0.1)
    await tool.do("focus", {})
    await feed.still(2)
    assert tool.state()["cameras"][1]["focus"] == state["cameras"][1]["focus"]
    for bad in (
        {"camera": 2, "x": 1, "y": 1},
        {"camera": 0, "x": "1", "y": 1},
        {"camera": 0, "x": float("nan"), "y": 1},
        {"camera": 0},
    ):
        with pytest.raises(SetupRefused):
            await tool.do("focus", bad)


@scenario
@pytest.mark.parametrize("swapped", [False, True])
async def test_a_unit_with_no_calibration_is_aimed_by_the_board(sim, scene, tmp_path, swapped):
    tool = tool_for(tmp_path, FakeService())
    feed = Feed(tool, scene, swapped=swapped)
    await tool.do("start", {})
    await asyncio.to_thread(scene.show)
    await feed.still()
    state = tool.state()
    assert state["design"] and state["placement"] is None and state["left"] == 0
    assert "aim" not in state["cameras"][0]
    picture = cv2.imdecode(np.frombuffer(tool.jpeg(0), np.uint8), cv2.IMREAD_COLOR).astype(int)
    assert (picture[..., 2] - picture[..., 0] > 80).sum() > 300  # the orange guides

    # The board on the ball's spot: which camera is which, and how far off the aim is.
    await asyncio.to_thread(scene.show, scene.room_pose)
    await feed.still()
    state = tool.state()
    assert state["left"] == (1 if swapped else 0)
    truth = [sim.truth.cameras[i] for i in ((1, 0) if swapped else (0, 1))]
    by_side = design().cameras[::-1] if swapped else design().cameras
    for camera, cam, ideal in zip(state["cameras"], truth, by_side, strict=True):
        aim = camera["aim"]
        spot = np.array([[0.0, 0.0, scene.board_cfg.thickness_mm]])
        expected = placement.on_plane(ideal, cam.project(spot), scene.board_cfg.thickness_mm)[0]
        assert abs(aim["downrange_mm"] - expected[0]) < 4 and abs(aim["left_mm"] - expected[1]) < 4
        assert abs(aim["height_mm"] - cam.centre[2]) < 40 and aim["height_ok"]
        assert abs(aim["turn_deg"]) < 2


@scenario
async def test_the_plan_follows_the_calibration_and_the_units_ready_zone(sim, scene, tmp_path):
    cal = sim.truth.to_calibration(created="2026-12-26")
    far = with_origin_at(cal, np.array([200.0, 0.0]), "far", "2026-12-26")
    service = FakeService(StereoRig.from_calibration(far))
    tool = tool_for(tmp_path, service)
    feed = Feed(tool, scene)
    await tool.do("start", {})
    await asyncio.to_thread(scene.show)
    await feed.still()
    plan = tool.state()["placement"]
    assert plan["zone_mm"] == 60.0 and not plan["keep"]
    picture = cv2.imdecode(np.frombuffer(tool.jpeg(0), np.uint8), cv2.IMREAD_COLOR).astype(int)
    assert (picture[..., 1] - picture[..., 2] > 60).sum() > 200  # the zone and the ring

    service.pi_status.stats["placement_mm"] = 40.0
    await feed.still()
    assert tool.state()["placement"]["zone_mm"] == 40.0
    service.rig = sim.truth
    assert tool.state()["placement"] is None  # never one that belongs to another calibration
    await feed.still()
    assert tool.state()["placement"]["calibration_id"] == sim.truth.calibration_id

    # Aiming again: the design's guides although there is a calibration.
    await tool.do("guides", {"on": True})
    await feed.still()
    assert tool.state()["design"] and "corners" in tool.state()["cameras"][0]
    # A calibration for other cameras is not drawn on these.
    await tool.do("guides", {"on": False})
    service.rig = design()
    await feed.still()
    assert tool.state()["design"] and tool.state()["placement"] is None


# ---------------------------------------------------------------------- the web requests


async def request(
    port: int, method: str, path: str, body: dict | None = None, **headers
) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    data = b"" if body is None else json.dumps(body).encode()
    lines = [f"{method} {path} HTTP/1.1", f"Host: {headers.pop('host', '127.0.0.1')}:{port}"]
    lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items()]
    if method == "POST":
        lines.append(f"Content-Length: {len(data)}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + data)
    await writer.drain()
    answer = await reader.read()
    writer.close()
    head, _, payload = answer.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), payload


@scenario
async def test_the_page_is_served_and_changes_are_only_taken_from_the_page_itself(tmp_path):
    cfg = AnalysisConfig()
    cfg.setup.session_dir = str(tmp_path)
    viewer = Viewer(ViewerConfig(port=0, open_window=False))
    await viewer.start()
    service = AnalysisService(cfg, None, [], viewer=viewer)  # no calibration, no simulator
    port = viewer.port
    try:
        status, page = await request(port, "GET", "/setup")
        assert status == 200 and b"<title>kestrel setup</title>" in page
        status, body = await request(port, "GET", "/setup/state")
        state = json.loads(body)
        assert status == 200 and not state["active"] and not state["pi"]["connected"]
        assert state["calibration"]["id"] == "" and state["step"] == "live"
        assert json.loads((await request(port, "GET", "/setup/whoami"))[1]) == {"writable": True}
        assert (await request(port, "GET", "/setup/frame/0.jpg"))[0] == 404
        assert json.loads((await request(port, "GET", "/state"))[1])["setup"] is False

        ours = {"x_kestrel": "setup", "content_type": "application/json"}
        # A form on another web site cannot send the header, and its Origin gives it away.
        status, body = await request(port, "POST", "/setup/do/step", {"step": "room"})
        assert status == 403 and b"not sent by the Setup page" in body
        status, body = await request(
            port, "POST", "/setup/do/step", {"step": "room"}, origin="http://evil.example", **ours
        )
        assert status == 403 and b"another web site" in body
        # A hostile page that has pointed its own name at this PC is not this server's name.
        status, body = await request(
            port, "POST", "/setup/do/step", {"step": "room"}, host="evil.example", **ours
        )
        assert status == 403 and b"not known as" in body
        assert service.setup.step == "live"

        # The page itself.
        origin = f"http://127.0.0.1:{port}"
        status, body = await request(
            port, "POST", "/setup/do/step", {"step": "room"}, origin=origin, **ours
        )
        assert (status, json.loads(body)) == (200, {"ok": True}) and service.setup.step == "room"
        # What cannot be done is said, in words for the page to show.
        status, body = await request(port, "POST", "/setup/do/start", {}, **ours)
        assert status == 409 and json.loads(body) == {"error": "the capture unit is not connected"}
        assert json.loads((await request(port, "GET", "/setup/state"))[1])["error"]
        status, _ = await request(port, "POST", "/setup/do/explode", {}, **ours)
        assert status == 409
        assert (await request(port, "POST", "/setup/elsewhere", {}, **ours))[0] == 405
    finally:
        await viewer.stop()


def test_changes_from_other_devices_need_the_setting():
    cfg = AnalysisConfig()
    viewer = Viewer(ViewerConfig(port=0))
    AnalysisService(cfg, None, [], viewer=viewer)

    class Peer:
        def __init__(self, address):
            self.address = address

        def get_extra_info(self, name):
            return (self.address, 50000)

    headers = {"x-kestrel": "setup", "host": "192.168.1.20:5379"}
    assert "from the PC that runs kestrel only" in viewer._refusal(headers, Peer("192.168.1.31"))
    assert viewer._refusal(headers, Peer("127.0.0.1")) == ""
    cfg.setup.remote = True
    assert viewer._refusal(headers, Peer("192.168.1.31")) == ""
    assert viewer._refusal(headers | {"host": "[::1]:5379"}, Peer("::1")) == ""
    assert viewer._refusal(headers | {"host": "golfpc:5379"}, Peer("192.168.1.31")) != ""
    cfg.setup.hostnames = ("golfpc",)
    assert viewer._refusal(headers | {"host": "golfpc:5379"}, Peer("192.168.1.31")) == ""


# ---------------------------------------------------------------------- a whole first setup


class Unit:
    """The real daemon on the simulated rig and the real service, with a clock that
    keeps stepping while the triggers run."""

    def __init__(self, sim, tmp_path, *, calibrated: bool, pi_calibrated: bool = True) -> None:
        self.sim = sim
        self.hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
        self.world = self.hardware.world
        self.pi_file = tmp_path / "pi" / "calibration.json"
        self.pc_file = tmp_path / "pc" / "calibration.json"
        self.cfg = cfg = AnalysisConfig()
        cfg.unit.reconnect_s = 0.05
        cfg.service.shot_dir = str(tmp_path / "shots")
        cfg.setup.session_dir = str(tmp_path / "sessions")
        cfg.setup.rate_hz = 20.0
        cfg.update.pi_bundle = str(tmp_path / "no-bundles")  # not whatever is in dist/
        cfg.update.releases_url = ""
        self.viewer = Viewer(ViewerConfig(port=0, open_window=False))
        truth = sim.truth.to_calibration(created="2026-12-01") if calibrated else None
        self.service = AnalysisService(
            cfg,
            sim.truth if calibrated else None,
            [],
            viewer=self.viewer,
            calibration=truth,
            calibration_path=self.pc_file,
        )
        self.tool = self.service.setup
        self.capture = capture = CaptureConfig()
        capture.link.port = 0  # any free port: the service is told which
        capture.link.status_interval_s = 0.05
        capture.hardware.ring_seconds = 0.25
        capture.hardware.calibration_file = str(self.pi_file)
        self.daemon = CaptureDaemon(
            capture, self.hardware, truth if pi_calibrated else None, shot_prefix="unit"
        )

    async def __aenter__(self) -> "Unit":
        await self.viewer.start()
        self._daemon = asyncio.create_task(self.daemon.run())
        self._pump = asyncio.create_task(self._step_clock())
        await self.until(
            lambda: self.daemon.link is not None and self.daemon.link.listening.is_set()
        )
        self.cfg.unit.port = self.daemon.link.port
        await self.service.start()
        await self.until(lambda: self.service.pi_status is not None)
        return self

    async def __aexit__(self, *exc) -> None:
        self._pump.cancel()
        self.daemon.stop()
        await asyncio.gather(self._daemon, self._pump, return_exceptions=True)
        await self.service.stop()
        await self.viewer.stop()
        self.hardware.close()

    def _progress(self) -> int:
        return self.daemon.frames_processed + sum(self.daemon.stills.frames)

    async def _step_clock(self) -> None:
        while True:
            if self.world.run.running:
                await asyncio.to_thread(self.world.advance, 0.02, self._progress)
            await asyncio.sleep(0.001)

    async def until(self, condition, timeout: float = 60.0) -> None:
        async def poll() -> None:
            while not condition():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(poll(), timeout)

    async def pi_state(self, state: str) -> None:
        await self.until(lambda: self.service.pi_status.state == state)

    async def settled(self, changed, count: int = 3) -> None:
        """Wait for `changed()` in the simulated scene, then until the Setup tool has
        looked at a still taken after it and seen nothing move for `count` stills."""
        await self.until(changed)
        after = self.daemon.still_sequence + 2  # the next one may already have been taken

        def seen() -> bool:
            state = self.tool.state()
            return state["sequence"] >= after and state["still"]["count"] >= count

        await self.until(seen)

    async def post(self, action: str, **args) -> tuple[int, dict]:
        status, body = await request(
            self.viewer.port, "POST", f"/setup/do/{action}", args,
            x_kestrel="setup", content_type="application/json",
        )  # fmt: skip
        return status, json.loads(body)


@scenario
async def test_a_new_unit_is_calibrated_checked_and_then_measures_a_shot(sim, tmp_path):
    async with Unit(sim, tmp_path, calibrated=False) as unit:
        tool, service, daemon, world = unit.tool, unit.service, unit.daemon, unit.world
        await unit.pi_state("uncalibrated")
        state = tool.state()
        assert state["pi"]["connected"] and state["pi"]["supports_setup"]
        assert state["calibration"] == {"id": "", "unit_id": "", "matches_unit": None}
        assert len(state["pi"]["stats"]["cameras"]) == 2

        # Setup mode, from the page's own requests.
        assert await unit.post("start") == (200, {"ok": True})
        await unit.pi_state("setup")

        # The first stills can come without a camera that has not delivered a full-sensor
        # frame yet (the simulated rig is still working out its scene): wait for both.
        def both_cameras_in() -> bool:
            cameras = tool.state()["cameras"]
            return len(cameras) == 2 and all(camera["present"] for camera in cameras)

        await unit.until(both_cameras_in)
        status, picture = await request(unit.viewer.port, "GET", "/setup/frame/1.jpg?n=1")
        assert status == 200 and picture[:2] == b"\xff\xd8"

        # The simulated person holds the board up wherever the page asks next.
        assert await unit.post("step", step="views") == (200, {"ok": True})
        await unit.until(lambda: len(tool.views) >= 9, 200)
        await unit.post("step", step="room")
        await unit.settled(lambda: world.scene.board is world.scene.room_pose)
        assert "Take the room view" in tool.state()["hint"]
        assert (await unit.post("take_room"))[0] == 200
        assert (await unit.post("solve", kind="full"))[0] == 200
        result = tool.state()["result"]
        assert result["good"], result
        # The simulated cameras can only deliver their own strips, and said so.
        assert [c.strip_offset_y for c in tool.outcome.cameras] == [
            c.strip_offset_y for c in sim.truth.cameras
        ]

        status, answer = await unit.post("install")
        assert status == 200, answer
        new_id = tool.outcome.calibration_id
        assert "The capture unit has it too." in tool.state()["message"]
        assert service.rig.calibration_id == new_id
        assert calibfile.load(unit.pc_file).calibration_id == new_id
        assert calibfile.load(unit.pi_file).calibration_id == new_id
        assert tool.state()["calibration"]["matches_unit"] is True

        # The ball check with the new calibration, still in setup mode.
        await unit.post("step", step="check")
        await unit.settled(lambda: world.scene.board is None)
        assert (await unit.post("take_mat"))[0] == 200
        await unit.settled(lambda: len(world.scene.balls) == 1)
        status, answer = await unit.post("measure")
        assert status == 200, answer
        (ball,) = tool.state()["check"]["balls"]
        assert abs(ball["x_mm"]) < 1.5 and abs(ball["y_mm"]) < 1.5
        assert abs(ball["height_error_mm"]) < 1.5

        # Back to golf, and a shot is measured with the calibration just made.
        await unit.post("stop")
        await unit.pi_state("capture")
        assert service.viewer.state()["setup"] is False
        truth = BallLaunch.from_angles(
            speed_mps=62.0, vla_deg=13.0, hla_deg=1.5, total_spin_rpm=3000.0, spin_axis_deg=2.0
        )
        await unit.until(lambda: world.run.running and world.run.timing.period_us == 2050.0)
        now = world.time_s
        world.place_ball(at_s=now + 0.05)
        world.shoot(at_s=now + 0.55, launch=truth)
        await unit.until(lambda: len(service.results) == 1, 120)
        measured = service.results[0]
        # Taken and measured with the calibration just made, on both machines.
        assert measured.quality.ok and "calibration_mismatch" not in measured.quality.flags
        assert daemon.calibration_id == new_id
        assert abs(measured.ball.speed_mph - truth.speed_mph) < 0.5
        assert abs(measured.ball.vla_deg - truth.vla_deg) < 0.5
        assert abs(measured.ball.hla_deg - truth.hla_deg) < 0.5
        assert daemon.dropped_frames == 0


@scenario
async def test_setup_mode_is_left_when_the_service_stops_or_nobody_is_looking(sim, tmp_path):
    async with Unit(sim, tmp_path, calibrated=True) as unit:
        tool = unit.tool
        await unit.pi_state("capture")
        assert tool.state()["calibration"]["matches_unit"] is True
        await unit.post("start")
        await unit.pi_state("setup")
        assert unit.viewer.state()["setup"] is True

        # No Setup page is open (these requests were not a page listening): after the
        # idle time, shots are taken again.
        tool.setup.idle_timeout_s = 0.0
        await unit.pi_state("capture")
        assert not tool.active and "no Setup page was open" in tool.state()["message"]

        # A page that is listening keeps it on.
        reader, writer = await asyncio.open_connection("127.0.0.1", unit.viewer.port)
        writer.write(b"GET /setup/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        await unit.until(lambda: tool.pages == 1)
        await unit.post("start")
        await unit.pi_state("setup")
        await asyncio.sleep(2.5)
        assert tool.active
        writer.close()

        # The service going away takes the unit out of setup mode on its way.
        tool.setup.idle_timeout_s = 600.0
        await unit.service.stop()
        await unit.until(lambda: unit.daemon.state == "capture")


@scenario
async def test_this_pcs_calibration_can_be_sent_to_a_unit_that_has_another(sim, tmp_path):
    async with Unit(sim, tmp_path, calibrated=True, pi_calibrated=False) as unit:
        await unit.pi_state("uncalibrated")
        calibration = unit.tool.state()["calibration"]
        assert calibration["id"] == sim.truth.calibration_id and calibration["unit_id"] == ""
        assert calibration["matches_unit"] is False

        assert await unit.post("push") == (200, {"ok": True})
        assert "The capture unit has it too." in unit.tool.state()["message"]
        await unit.pi_state("capture")
        assert unit.tool.state()["calibration"]["matches_unit"] is True
        assert calibfile.load(unit.pi_file).calibration_id == sim.truth.calibration_id
        assert not unit.pc_file.exists()  # this PC's own file was not touched
