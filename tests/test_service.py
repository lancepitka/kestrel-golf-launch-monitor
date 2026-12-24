"""The whole PC side over real sockets: stand-in Pi -> analysis service -> stand-in OpenGolfSim."""

import asyncio
import functools
import json

import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.service import AnalysisService, _safe_name, build_sinks, load_rig
from kestrel.protocol import calibfile, messages, pairing
from kestrel.protocol.bundle import ShotBundle
from kestrel.protocol.result import MPS_PER_MPH
from kestrel.sim.fake_pi import FakePi
from kestrel.sim.ogs_server import FakeOpenGolfSim


def scenario(test):
    """Run an async test to completion, with a time limit so a hang fails instead."""

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 90))

    return wrapper


def config(tmp_path, ogs_port: int) -> AnalysisConfig:
    cfg = AnalysisConfig()
    cfg.unit.reconnect_s = 0.05
    cfg.service.shot_dir = str(tmp_path / "shots")
    cfg.sinks.opengolfsim.port = ogs_port
    cfg.sinks.opengolfsim.reconnect_s = 0.1
    return cfg


class Chain:
    """Stand-in OpenGolfSim, the real service, and a stand-in Pi, all on localhost."""

    def __init__(self, sim, tmp_path):
        self.sim = sim
        self.tmp_path = tmp_path
        self.done: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self):
        self.ogs = FakeOpenGolfSim(port=0)
        await self.ogs.start()
        self.cfg = config(self.tmp_path, self.ogs.port)
        self.pi = FakePi(
            serials=[cam.serial for cam in self.sim.truth.cameras],
            calibration_id=self.sim.truth.calibration_id,
        )
        self.cfg.unit.port = await self.pi.start()
        self.service = AnalysisService(
            self.cfg,
            self.sim.truth,
            build_sinks(self.cfg),
            on_result=lambda result, bundle: self.done.put_nowait(result),
        )
        await self.service.start()
        assert await self.service.sinks[0].wait_connected(5.0)
        self.hello = await self.pi.connect()
        return self

    async def __aexit__(self, *exc):
        await self.pi.close()
        await self.service.stop()
        await self.ogs.stop()


@scenario
async def test_shot_travels_from_the_pi_to_the_simulator(sim, driver, tmp_path):
    bundle, launch = driver
    async with Chain(sim, tmp_path) as chain:
        assert chain.hello.calibration_id == "sim-truth"
        assert chain.hello.camera_serials == [cam.serial for cam in sim.truth.cameras]
        # Before the Pi says so, the simulator is told the launch monitor is not ready.
        await chain.ogs.wait_for(lambda: chain.ogs.device_status == "busy")

        await chain.pi.send_status(ready=True)
        await chain.ogs.wait_for(lambda: chain.ogs.device_status == "ready")

        await chain.pi.send_shot(bundle)
        result = await asyncio.wait_for(chain.done.get(), 30.0)
        assert result is not None and result.quality.ok
        await chain.ogs.wait_for(lambda: len(chain.ogs.shots) == 1)

        sent = chain.ogs.shots[0]
        assert sent["unit"] == "metric"
        assert abs(sent["shot"]["ballSpeed"] - launch.speed_mps) < 0.5 * MPS_PER_MPH
        assert sent["shot"]["verticalLaunchAngle"] == pytest.approx(launch.vla_deg, abs=0.5)
        # kestrel: + = left. OpenGolfSim (as configured by default): + = right.
        assert sent["shot"]["horizontalLaunchAngle"] == pytest.approx(-launch.hla_deg, abs=0.5)
        # The Pi reports ready again straight after sending, but the simulator is held
        # at busy until it has the shot: busy, shot, ready, in that order.
        await chain.ogs.wait_for(lambda: chain.ogs.received[-1].get("status") == "ready")
        kinds = [(m["type"], m.get("status")) for m in chain.ogs.received]
        at = kinds.index(("shot", None))
        assert kinds[at - 1] == ("device", "busy") and kinds[at + 1 :] == [("device", "ready")]

        # The bundle is kept, byte for byte, with the result beside it.
        saved = ShotBundle.load(tmp_path / "shots" / "test-1.kshot")
        assert bytes(saved.payload) == bytes(bundle.payload)
        stored = json.loads((tmp_path / "shots" / "test-1.result.json").read_text())
        assert stored["shot_id"] == "test-1" and stored["quality"]["ok"] is True


@scenario
async def test_club_selected_in_the_simulator_reaches_the_pi(sim, tmp_path):
    async with Chain(sim, tmp_path) as chain:
        await chain.ogs.send_player("7 Iron", "7i", 150.0)

        def set_modes():
            return [m for m in chain.pi.received if isinstance(m, messages.SetMode)]

        async def told_about(club: str):
            while not any(m.club == club for m in set_modes()):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(told_about("7i"), 5.0)
        assert set_modes()[-1].club == "7i" and set_modes()[-1].mode == ""
        assert chain.service.club.name == "7 Iron"

        # A unit connected to later (another, or the same one restarted) is told the
        # club straight away.
        late = FakePi(serials=["A", "B"])
        chain.service.cfg.unit.port = await late.start()
        await chain.pi.close()
        await late.connect()
        try:
            for _ in range(200):
                if late.received:
                    break
                await asyncio.sleep(0.01)
            assert isinstance(late.received[0], messages.SetMode) and late.received[0].club == "7i"
        finally:
            await late.close()


@scenario
async def test_unmeasurable_shot_is_saved_but_not_sent(sim, driver, tmp_path):
    bundle, _ = driver
    async with Chain(sim, tmp_path) as chain:
        # Swap in the wrong geometry: the rays no longer meet and the shot is rejected.
        chain.service.rig = sim.nominal
        await chain.pi.send_shot(bundle)
        assert await asyncio.wait_for(chain.done.get(), 30.0) is None
        await asyncio.sleep(0.1)
        assert chain.ogs.shots == []
        assert (tmp_path / "shots" / "test-1.kshot").exists()
        assert not (tmp_path / "shots" / "test-1.result.json").exists()


@scenario
async def test_simulator_is_told_when_the_pi_goes_away(sim, tmp_path):
    async with Chain(sim, tmp_path) as chain:
        await chain.pi.send_status(ready=True)
        await chain.ogs.wait_for(lambda: chain.ogs.device_status == "ready")
        await chain.pi.close()
        await chain.ogs.wait_for(lambda: chain.ogs.device_status == "busy")


async def _until(condition, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@scenario
async def test_the_service_connects_only_to_a_unit_with_its_pairing_key(sim, tmp_path):
    key = pairing.new_key()
    pi = FakePi(serials=["A", "B"], key=key)
    cfg = config(tmp_path, 1)
    cfg.unit.port = await pi.start()
    cfg.unit.key = "not-" + key
    service = AnalysisService(cfg, sim.truth, [])
    await service.start()
    try:
        # Both ends refuse: the unit because the PC cannot prove the key, and the PC
        # says why on the Setup page. It keeps trying.
        await _until(lambda: pi.refused >= 2)
        assert not service.pi_connected
        assert "pairing" in service.unit_problem
        # Typed as shown on the unit, or not: case, spaces and dashes do not matter.
        cfg.unit.key = " " + key.lower().replace("-", " ") + " "
        hello = await pi.connect()
        assert hello.calibration_id == "sim-truth"
        await _until(lambda: service.pi_connected)
        assert service.unit_problem == ""
    finally:
        await pi.close()
        await service.stop()


@scenario
async def test_the_service_says_why_it_cannot_reach_the_unit(sim, tmp_path):
    async def not_kestrel(reader, writer):
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n" + b" " * 64)
        await writer.drain()
        writer.close()

    stranger = await asyncio.start_server(not_kestrel, "127.0.0.1", 0)
    cfg = config(tmp_path, 1)
    cfg.unit.port = stranger.sockets[0].getsockname()[1]
    service = AnalysisService(cfg, sim.truth, [])
    await service.start()
    try:
        await _until(lambda: "not a kestrel capture unit" in service.unit_problem)
        stranger.close()
        await stranger.wait_closed()
        await _until(lambda: "cannot reach it" in service.unit_problem)
        assert not service.pi_connected
    finally:
        await service.stop()


@scenario
async def test_a_unit_that_goes_silent_is_connected_to_again(sim, tmp_path):
    pi = FakePi(serials=["A", "B"])
    cfg = config(tmp_path, 1)
    cfg.unit.port = await pi.start()
    cfg.unit.silence_s = 0.3
    service = AnalysisService(cfg, sim.truth, [])
    await service.start()
    try:
        await pi.connect()
        await pi.send_status(ready=True)
        await _until(lambda: service.pi_connected)
        # It says nothing more, as a unit that lost its power would not, and its
        # connection never closes. The service gives up on it and connects again.
        await pi.connect()
        await _until(lambda: service.pi_connected)
    finally:
        await pi.close()
        await service.stop()


@scenario
async def test_a_calibration_put_in_place_while_running_needs_no_restart(sim, driver, tmp_path):
    bundle, _ = driver
    path = tmp_path / "config" / "calibration.json"
    ogs = FakeOpenGolfSim(port=0)
    await ogs.start()
    cfg = config(tmp_path, ogs.port)
    serials = [cam.serial for cam in sim.truth.cameras]
    pi = FakePi(serials=serials, calibration_id="sim-truth")
    cfg.unit.port = await pi.start()
    done: asyncio.Queue = asyncio.Queue()
    service = AnalysisService(
        cfg, None, build_sinks(cfg), calibration_path=path,
        on_result=lambda result, bundle: done.put_nowait(result),
    )  # fmt: skip
    await service.start()
    try:
        assert (await pi.connect()).calibration_id == ""  # the service started with none
        await pi.send_shot(bundle)
        assert await asyncio.wait_for(done.get(), 30.0) is None

        path.parent.mkdir()
        path.write_text("{ not a calibration", encoding="utf-8")  # half copied, say
        assert not service.find_calibration() and service.rig is None

        calibfile.save(sim.truth.to_calibration(created="2026-12-16"), path)
        await pi.send_shot(bundle)  # the same shot is now measured
        result = await asyncio.wait_for(done.get(), 30.0)
        assert result is not None and result.quality.ok
        assert service.calibration_id == "sim-truth"

        # One in use is not swapped by a change to the file: the Setup page does that.
        other = sim.nominal.to_calibration(created="2026-12-16")
        assert other.calibration_id != "sim-truth"
        calibfile.save(other, path)
        assert service.find_calibration() and service.calibration_id == "sim-truth"
    finally:
        await pi.close()
        await service.stop()
        await ogs.stop()
    # A unit connected to after the file is there is greeted with it.
    pi = FakePi(serials=serials, calibration_id="sim-truth")
    cfg.unit.port = await pi.start()
    again = AnalysisService(cfg, None, [], calibration_path=path)
    await again.start()
    try:
        assert (await pi.connect()).calibration_id == again.calibration_id != ""
    finally:
        await pi.close()
        await again.stop()


def test_shot_ids_from_the_network_cannot_leave_the_shot_folder():
    assert _safe_name("2026-12-12T10:15:00Z_0007") == "2026-12-12T10_15_00Z_0007"
    assert "/" not in _safe_name("../../etc/passwd") and "\\" not in _safe_name("..\\x")
    assert not _safe_name("../../x").startswith(".")
    assert _safe_name("") == "shot"


def test_load_rig_explains_a_missing_calibration(sim, tmp_path):
    with pytest.raises(FileNotFoundError, match="kestrel-sim calibration"):
        load_rig(tmp_path / "calibration.json")
    path = calibfile.save(sim.truth.to_calibration(created="2026-12-12"), tmp_path / "c.json")
    assert load_rig(path).calibration_id == "sim-truth"
