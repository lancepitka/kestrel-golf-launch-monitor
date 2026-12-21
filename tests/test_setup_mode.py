"""Setup mode on the capture daemon: the full sensor as stills, and a calibration
installed from the PC. The simulated rig on a stepped clock, and a stand-in PC."""

import asyncio
import functools

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.pipeline import analyse
from kestrel.calibration.board import BoardFinder
from kestrel.calibration.config import BoardConfig
from kestrel.capture.config import CaptureConfig
from kestrel.capture.daemon import CaptureDaemon
from kestrel.capture.monitor import ShotCaptured
from kestrel.protocol import calibfile, framing, messages, pairing
from kestrel.protocol.result import BallLaunch
from kestrel.sim.backend import open_hardware
from kestrel.sim.world import ManualClock

SETTLE_S = 0.35


def scenario(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 180))

    return wrapper


class FakePc:
    """The analysis service's end of the link, as far as the daemon can tell."""

    def __init__(self, calibration_id: str = "") -> None:
        self.calibration_id = calibration_id
        self.statuses: list[messages.Status] = []
        self.stills: list[tuple[messages.Still, bytes]] = []
        self.shots: list[messages.Shot] = []
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None

    async def connect(self, port: int) -> None:
        """Connect to the daemon, as the service does, and serve it in the background."""
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await pairing.answer(reader, writer, "")
        self._task = asyncio.create_task(self._serve(reader, writer))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _serve(self, reader, writer) -> None:
        try:
            hello, _ = await framing.read_frame(reader)
            assert isinstance(hello, messages.Hello)
            self.hello = hello
            framing.write_frame(
                writer,
                messages.Hello(
                    software_version="fake-pc",
                    camera_serials=[],
                    calibration_id=self.calibration_id,
                ),
            )
            await writer.drain()
            self._writer = writer
            while True:
                message, payload = await framing.read_frame(reader)
                if isinstance(message, messages.Status):
                    self.statuses.append(message)
                elif isinstance(message, messages.Still):
                    self.stills.append((message, bytes(payload)))
                elif isinstance(message, messages.Shot):
                    self.shots.append(message)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    @property
    def status(self) -> messages.Status | None:
        return self.statuses[-1] if self.statuses else None

    async def send(self, message: messages.Message) -> None:
        framing.write_frame(self._writer, message)
        await self._writer.drain()


def pictures(still: tuple[messages.Still, bytes]) -> list[np.ndarray]:
    message, payload = still
    return [
        np.frombuffer(payload, np.uint8, cam.length, cam.offset).reshape(cam.height, cam.width)
        for cam in message.cameras
    ]


class Rig:
    """The daemon on the simulated rig with a stepped clock, linked to a FakePc."""

    def __init__(self, sim, tmp_path, *, calibrated: bool = True) -> None:
        self.sim = sim
        self.hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
        self.world = self.hardware.world
        self.pc = FakePc(sim.truth.calibration_id)
        self.cfg = cfg = CaptureConfig()
        cfg.link.status_interval_s = 0.05
        cfg.hardware.ring_seconds = 0.25
        cfg.hardware.calibration_file = str(tmp_path / "unit" / "calibration.json")
        self.calibration = sim.truth.to_calibration(created="2026-01-01")
        self.calibrated = calibrated
        self.events: list = []

    async def __aenter__(self) -> "Rig":
        self.cfg.link.port = 0
        self.daemon = CaptureDaemon(
            self.cfg,
            self.hardware,
            self.calibration if self.calibrated else None,
            shot_prefix="rig",
        )
        self.daemon.on_event = self.events.append
        self._task = asyncio.create_task(self.daemon.run())
        await self.until(
            lambda: self.daemon.link is not None and self.daemon.link.listening.is_set()
        )
        await self.pc.connect(self.daemon.link.port)
        await self.until(lambda: self.pc.status is not None)
        return self

    async def __aexit__(self, *exc) -> None:
        self.daemon.stop()
        await self._task
        await self.pc.stop()
        self.hardware.close()

    async def until(self, condition, timeout: float = 30.0) -> None:
        async def poll() -> None:
            while not condition():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(poll(), timeout)

    async def state(self, state: str, timeout: float = 30.0) -> messages.Status:
        await self.until(
            lambda: self.pc.status.state == state and not self.pc.status.error, timeout
        )
        return self.pc.status

    def _progress(self) -> int:
        return self.daemon.frames_processed + sum(self.daemon.stills.frames)

    async def advance(self, seconds: float) -> None:
        await asyncio.to_thread(self.world.advance, seconds, self._progress)
        await asyncio.sleep(0.02)

    async def stills(self, count: int = 1) -> list:
        """Step the clock until `count` more stills, with both cameras in, have reached the PC."""
        start = len(self.pc.stills)
        for _ in range(400):
            whole = [s for s in self.pc.stills[start:] if all(c.length for c in s[0].cameras)]
            if len(whole) >= count:
                return whole[-count:]
            await self.advance(0.04)
        raise AssertionError("no still arrived")

    async def shoot(self) -> ShotCaptured:
        truth = BallLaunch.from_angles(
            speed_mps=60.0, vla_deg=14.0, hla_deg=-2.0, total_spin_rpm=3000.0, spin_axis_deg=3.0
        )
        before = len([e for e in self.events if isinstance(e, ShotCaptured)])
        now = self.world.time_s
        self.world.place_ball(at_s=now + 0.02)
        self.world.shoot(at_s=now + 0.02 + SETTLE_S + 0.05, launch=truth)
        await self.advance(0.02 + SETTLE_S + 0.05 + 0.08)
        shots = [e for e in self.events if isinstance(e, ShotCaptured)]
        assert len(shots) == before + 1
        result = analyse(shots[-1].bundle, self.sim.truth, AnalysisConfig()).result
        assert result.quality.ok
        assert abs(result.ball.speed_mph - truth.speed_mph) < 0.5
        assert abs(result.ball.hla_deg - truth.hla_deg) < 0.5
        return shots[-1]


@scenario
async def test_setup_mode_sends_the_full_sensor_and_shots_resume_afterwards(sim, tmp_path):
    async with Rig(sim, tmp_path) as rig:
        daemon, world, pc = rig.daemon, rig.world, rig.pc
        status = await rig.state("capture")
        assert status.calibration_id == sim.truth.calibration_id
        assert [c["rows"] for c in status.stats["cameras"]] == [
            [cam.strip_offset_y, 480] for cam in sim.truth.cameras
        ]
        assert status.stats["firmware"] and status.stats["board"]["vin_v"] > 5
        first = await rig.shoot()
        assert first.bundle.shot.shot_id == "rig-0001"

        # Into setup mode, with the page waiting for the board held up.
        await pc.send(messages.Setup(active=True, rate_hz=20.0, expecting="views 0"))
        status = await rig.state("setup")
        assert not status.ready and not status.ball_detected
        assert world.run.running and world.run.timing.period_us == 20000.0
        assert world.run.timing.flash_offsets_us == (20.0,)  # one flash per frame
        assert [c.height for c in daemon.hardware.cameras] == [1080, 1080]

        await rig.until(lambda: world.scene.board is not None)  # the simulated person obliges
        still = (await rig.stills(2))[-1]
        message = still[0]
        assert [c.serial for c in message.cameras] == [c.serial for c in sim.truth.cameras]
        assert all((c.width, c.height, c.offset_y) == (1440, 1080, 0) for c in message.cameras)
        assert message.timing.period_us == 20000.0
        finder = BoardFinder(BoardConfig())
        for image in pictures(still):
            assert len(finder.find(image)) > 40  # the board is in view of both cameras

        # The page moves on: the next thing it waits for is in the next stills.
        await pc.send(messages.Setup(active=True, rate_hz=20.0, expecting="mat"))
        await rig.until(lambda: world.scene.board is None)
        still = (await rig.stills(3))[-1]
        assert all(len(finder.find(image)) == 0 for image in pictures(still))
        assert pc.stills[-1][0].sequence > pc.stills[0][0].sequence

        # Back to golf: the strips again, the usual frame rate, and shots are taken.
        sent = len(pc.stills)
        await pc.send(messages.Setup(active=False))
        status = await rig.state("capture")
        await rig.until(lambda: world.run.running and world.run.timing.period_us == 2050.0)
        assert [c.height for c in daemon.hardware.cameras] == [480, 480]
        second = await rig.shoot()
        assert second.bundle.shot.shot_id == "rig-0002"  # the same calibration: numbering goes on
        assert len(pc.stills) == sent
        assert daemon.dropped_frames == 0


@scenario
async def test_what_the_page_waits_for_reaches_the_rig_only_in_setup_mode(sim, tmp_path):
    """The PC names the page's step in every SETUP, also when it tells a daemon that has
    just connected that setup mode is off. The simulated rig must not be handed that: it
    would work out its setup scene beside the frames being rendered for the cameras."""
    async with Rig(sim, tmp_path) as rig:
        asked: list[str] = []
        rig.hardware.expecting = asked.append
        await rig.state("capture")
        await rig.pc.send(messages.Setup(active=False, rate_hz=4.0, expecting="live"))
        await rig.pc.send(messages.Setup(active=True, rate_hz=20.0, expecting="mat"))
        await rig.state("setup")
        await rig.until(lambda: asked != [])
        assert asked == ["mat"]  # messages are taken in order: "live" was not passed on

        await rig.pc.send(messages.Setup(active=False, expecting="live"))
        await rig.state("capture")
        assert asked == ["mat"]


@scenario
async def test_a_calibration_from_the_pc_is_stored_and_used(sim, tmp_path):
    async with Rig(sim, tmp_path) as rig:
        daemon, pc = rig.daemon, rig.pc
        await rig.state("capture")
        path = tmp_path / "unit" / "calibration.json"
        calibfile.save(rig.calibration, path)  # what the daemon was started with

        fresh = sim.truth.to_calibration(created="2026-12-14", notes="solved again")
        fresh.calibration_id = "cal-new"
        await pc.send(
            messages.InstallCalibration(
                calibration_id="cal-new", document=calibfile.dumps(fresh).decode()
            )
        )
        await rig.until(lambda: pc.status.calibration_id == "cal-new")
        assert pc.status.state == "capture" and not pc.status.error
        assert calibfile.load(path).calibration_id == "cal-new"
        kept = path.parent / "calibration-history" / f"{sim.truth.calibration_id}.json"
        assert calibfile.load(kept).calibration_id == sim.truth.calibration_id
        assert daemon.monitor.calibration_id == "cal-new"
        shot = await rig.shoot()
        assert shot.bundle.shot.calibration_id == "cal-new"
        assert shot.bundle.shot.shot_id == "rig-c2-0001"  # numbered apart from the earlier shots

        # One for a different pair of cameras is refused, and nothing changes.
        other = sim.truth.to_calibration(created="2026-12-14")
        other.calibration_id = "cal-other"
        other.cameras[0].serial = "SOMEONE-ELSES"
        await pc.send(
            messages.InstallCalibration(
                calibration_id="cal-other", document=calibfile.dumps(other).decode()
            )
        )
        await rig.until(lambda: pc.status.error != "")
        assert "SOMEONE-ELSES" in pc.status.error and pc.status.calibration_id == "cal-new"
        assert calibfile.load(path).calibration_id == "cal-new"
        await rig.shoot()


@scenario
async def test_a_unit_with_no_calibration_waits_for_the_setup_page(sim, tmp_path):
    async with Rig(sim, tmp_path, calibrated=False) as rig:
        daemon, world, pc = rig.daemon, rig.world, rig.pc
        status = await rig.state("uncalibrated")
        assert status.calibration_id == "" and not status.ready
        assert not world.run.running  # nothing to watch for

        await pc.send(messages.Setup(active=True, rate_hz=20.0, expecting="balls 1"))
        await rig.state("setup")
        await rig.until(lambda: len(world.scene.balls) == 1)
        image = pictures((await rig.stills(2))[-1])[0]
        assert image.shape == (1080, 1440) and image.max() > 200  # a ball on the mat

        # Leaving with nothing installed: still nothing to watch with.
        await pc.send(messages.Setup(active=False))
        await rig.state("uncalibrated")
        assert not world.run.running

        # A calibration arrives while in setup mode; it is used on leaving.
        await pc.send(messages.Setup(active=True, rate_hz=20.0))
        await rig.state("setup")
        await pc.send(
            messages.InstallCalibration(
                calibration_id=rig.calibration.calibration_id,
                document=calibfile.dumps(rig.calibration).decode(),
            )
        )
        await rig.until(lambda: pc.status.calibration_id == rig.calibration.calibration_id)
        assert pc.status.state == "setup"
        assert calibfile.load(rig.cfg.hardware.calibration_file).calibration_id
        await pc.send(messages.Setup(active=False))
        await rig.state("capture")
        assert daemon.monitor is not None
        shot = await rig.shoot()
        assert shot.bundle.shot.shot_id == "rig-0001"


def test_messages_for_setup_mode_survive_the_wire():
    still = messages.Still(
        sequence=3,
        cameras=[
            messages.CameraStill(
                camera=0, serial="A", width=4, height=2, offset_y=0, frame_id=9, offset=0, length=8
            ),
            messages.CameraStill(
                camera=1, serial="B", width=0, height=0, offset_y=0, frame_id=0, offset=8, length=0
            ),
        ],
        timing=messages.Timing(
            period_us=20000.0, exposure_us=1300.0, flash_offsets_us=(20.0,), flash_width_us=20.0
        ),
    )
    decoded, payload = framing.decode_frame(framing.encode_frame(still, bytes(range(8))))
    assert decoded == still and bytes(payload) == bytes(range(8))
    for message in (
        messages.Setup(active=True, rate_hz=5.0, expecting="room"),
        messages.InstallCalibration(calibration_id="cal-1", document="{}"),
        messages.Status(ready=False, ball_detected=False, state="setup", stats={"shots": 2}),
    ):
        assert framing.decode_frame(framing.encode_frame(message))[0] == message
    with pytest.raises(framing.FramingError):
        framing.decode_frame(framing.encode_frame(still)[:-1] + b"x" * 3)
