"""The OpenGolfSim output against the stand-in server, over a real TCP socket."""

import asyncio
import json
from pathlib import Path

import pytest

from kestrel.analysis.config import AnalysisConfig, OpenGolfSimConfig
from kestrel.analysis.config import load as load_analysis_config
from kestrel.analysis.sinks.base import SinkError
from kestrel.analysis.sinks.opengolfsim import OpenGolfSimSink, shot_message
from kestrel.calibration.config import CalibrateConfig
from kestrel.calibration.config import load as load_calibrate_config
from kestrel.capture.config import CaptureConfig
from kestrel.capture.config import load as load_capture_config
from kestrel.protocol.result import BallLaunch, ShotResult
from kestrel.sim.config import SimConfig
from kestrel.sim.config import load as load_sim_config
from kestrel.sim.ogs_server import FakeOpenGolfSim
from kestrel.tools import fake_shot


def result(**kwargs) -> ShotResult:
    defaults = dict(
        speed_mps=70.0, vla_deg=12.0, hla_deg=3.0, total_spin_rpm=2800.0, spin_axis_deg=8.0
    )
    return ShotResult(shot_id="t", ball=BallLaunch.from_angles(**(defaults | kwargs)))


def test_shot_message_units_and_default_signs():
    shot = shot_message(result(), OpenGolfSimConfig())
    assert shot["type"] == "shot" and shot["unit"] == "metric"
    assert set(shot["shot"]) == {
        "ballSpeed",
        "verticalLaunchAngle",
        "horizontalLaunchAngle",
        "spinSpeed",
        "spinAxis",
    }
    assert shot["shot"]["ballSpeed"] == pytest.approx(70.0)
    assert shot["shot"]["verticalLaunchAngle"] == pytest.approx(12.0)
    assert shot["shot"]["spinSpeed"] == pytest.approx(2800.0)
    # kestrel: +hla = left, +axis = curves left. Defaults: OpenGolfSim hla + = right, axis + = left.
    assert shot["shot"]["horizontalLaunchAngle"] == pytest.approx(-3.0)
    assert shot["shot"]["spinAxis"] == pytest.approx(8.0)


def test_shot_message_signs_follow_the_config():
    cfg = OpenGolfSimConfig(hla_positive="left", spin_axis_positive="right")
    shot = shot_message(result(), cfg)["shot"]
    assert shot["horizontalLaunchAngle"] == pytest.approx(3.0)
    assert shot["spinAxis"] == pytest.approx(-8.0)


def test_shot_message_clamps_to_the_documented_ranges():
    shot = shot_message(
        result(vla_deg=-4.0, hla_deg=60.0, spin_axis_deg=-70.0), OpenGolfSimConfig()
    )
    assert shot["shot"]["verticalLaunchAngle"] == 0.0
    assert shot["shot"]["horizontalLaunchAngle"] == -45.0
    assert shot["shot"]["spinAxis"] == -45.0


def test_unmeasured_spin_uses_the_fallback():
    cfg = OpenGolfSimConfig(fallback_spin_rpm=3100.0)
    shot = shot_message(result(total_spin_rpm=None), cfg)["shot"]
    assert shot["spinSpeed"] == 3100.0 and shot["spinAxis"] == 0.0


def test_repo_config_files_load_and_match_the_defaults():
    """config/*.toml document the defaults; they must not drift from the code."""
    config_dir = Path(__file__).resolve().parents[1] / "config"
    assert load_analysis_config(str(config_dir / "analysis.toml")) == AnalysisConfig()
    assert load_sim_config(str(config_dir / "sim.toml")) == SimConfig()
    assert load_capture_config(str(config_dir / "capture.toml")) == CaptureConfig()
    assert load_calibrate_config(str(config_dir / "calibrate.toml")) == CalibrateConfig()


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def test_ready_shot_club_and_result_over_tcp():
    async def scenario():
        server = FakeOpenGolfSim(club=("Driver", "DR"))
        await server.start()
        clubs, results = [], []
        sink = OpenGolfSimSink(
            OpenGolfSimConfig(port=server.port, reconnect_s=0.05),
            on_club=clubs.append,
            on_result=results.append,
        )
        await sink.set_ready(True)  # set before connecting; must be sent once connected
        await sink.start()
        assert await sink.wait_connected(5)
        await server.wait_for(lambda: server.device_status == "ready")

        await sink.send_shot(result())
        await server.wait_for(lambda: len(server.shots) == 1)
        await sink.set_ready(False)
        await server.wait_for(lambda: server.device_status == "busy")
        await server.send_player("Putter", "PT")
        for _ in range(200):
            if results and len(clubs) == 2:
                break
            await asyncio.sleep(0.01)

        await sink.stop()
        await server.stop()
        return server, clubs, results

    server, clubs, results = run(scenario())
    assert server.bad_lines == 0
    assert server.shots[0] == shot_message(result(), OpenGolfSimConfig())
    assert [(c.name, c.id) for c in clubs] == [("Driver", "DR"), ("Putter", "PT")]
    assert results[0]["result"]["carry"] > 0


def test_send_fails_cleanly_when_not_connected_then_reconnects():
    async def scenario():
        server = FakeOpenGolfSim(club=None)
        await server.start()
        sink = OpenGolfSimSink(
            OpenGolfSimConfig(port=server.port, reconnect_s=0.05, connect_timeout_s=0.5)
        )
        await sink.start()
        assert await sink.wait_connected(5)
        await sink.set_ready(True)

        await server.stop()
        for _ in range(300):
            if not sink.connected:
                break
            await asyncio.sleep(0.01)
        assert not sink.connected
        with pytest.raises(SinkError):
            await sink.send_shot(result())

        await server.start()  # same port
        assert await sink.wait_connected(5)
        # The ready state is sent again after a reconnect.
        await server.wait_for(
            lambda: server.received[-1:] == [{"type": "device", "status": "ready"}]
        )
        await sink.send_shot(result())
        await server.wait_for(lambda: len(server.shots) == 1)
        await sink.stop()
        await server.stop()

    run(scenario())


def test_sink_ignores_junk_from_the_simulator():
    async def scenario():
        clubs = []

        async def handle(reader, writer):
            for line in (
                b"not json\n",
                b"[1,2,3]\n",
                b'{"type":"mystery","data":5}\n',
                b'{"type":"player"}\n',
                b'{"type":"player","data":{"club":{"name":"7 Iron","id":"7I"}}}\n',
            ):
                writer.write(line)
            await writer.drain()
            await reader.read()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        sink = OpenGolfSimSink(OpenGolfSimConfig(port=port), on_club=clubs.append)
        await sink.start()
        for _ in range(300):
            if clubs:
                break
            await asyncio.sleep(0.01)
        connected = sink.connected
        await sink.stop()
        server.close()
        await server.wait_closed()
        return clubs, connected

    clubs, connected = run(scenario())
    assert connected
    assert [(c.name, c.id) for c in clubs] == [("7 Iron", "7I")]


def test_fake_shot_command(capsys):
    async def scenario():
        server = FakeOpenGolfSim()
        await server.start()
        args = fake_shot.build_parser().parse_args(
            ["--mph", "150", "--vla", "11", "--hla", "5", "--spin", "2600", "--axis", "10",
             "--port", str(server.port), "--wait", "5"]
        )  # fmt: skip
        code = await fake_shot.run(args)
        await server.stop()
        return code, server

    code, server = run(scenario())
    out = capsys.readouterr().out
    assert code == 0
    assert server.device_status == "ready"
    sent = server.shots[0]["shot"]
    assert sent["ballSpeed"] == pytest.approx(150 * 0.44704, abs=1e-3)
    assert sent["horizontalLaunchAngle"] == pytest.approx(-5.0)
    assert sent["spinAxis"] == pytest.approx(10.0)
    assert "= left" in out and "curves left" in out and "Simulator result" in out
    assert json.dumps(sent)  # plain JSON types only


def test_fake_shot_command_reports_no_simulator(capsys):
    async def scenario():
        # Grab a free port, then close it so nothing is listening there.
        probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        await probe.wait_closed()
        args = fake_shot.build_parser().parse_args(["--port", str(port)])
        return await fake_shot.run(args)

    assert run(scenario()) == 1
    assert "Could not connect" in capsys.readouterr().err
