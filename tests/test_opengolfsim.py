"""The OpenGolfSim output against the stand-in server, over a real TCP socket."""

import asyncio
import json
from pathlib import Path

import pytest

from kestrel.analysis.config import AnalysisConfig, GSProConfig, OpenGolfSimConfig
from kestrel.analysis.config import load as load_analysis_config
from kestrel.analysis.sinks.base import SinkError
from kestrel.analysis.sinks.gspro import GSProSink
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
    # kestrel: +hla = left, +axis = curves left. OpenGolfSim: both positive = right
    # (confirmed by watching fake shots in the app, 2026-12-13).
    assert shot["shot"]["horizontalLaunchAngle"] == pytest.approx(-3.0)
    assert shot["shot"]["spinAxis"] == pytest.approx(-8.0)


def test_shot_message_signs_follow_the_config():
    cfg = OpenGolfSimConfig(hla_positive="left", spin_axis_positive="left")
    shot = shot_message(result(), cfg)["shot"]
    assert shot["horizontalLaunchAngle"] == pytest.approx(3.0)
    assert shot["spinAxis"] == pytest.approx(8.0)


def test_shot_message_clamps_to_the_documented_ranges():
    shot = shot_message(
        result(vla_deg=-4.0, hla_deg=60.0, spin_axis_deg=-70.0), OpenGolfSimConfig()
    )
    assert shot["shot"]["verticalLaunchAngle"] == 0.0
    assert shot["shot"]["horizontalLaunchAngle"] == -45.0
    assert shot["shot"]["spinAxis"] == 45.0  # curving right, clamped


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
    assert results[0]["result"]["carry"] > 0 and results[0]["result"]["apex"] > 0
    assert clubs[0].raw == {
        "fullName": "Driver",
        "name": "DR",
        "id": "DR",
        "distance": 0.0,
        "angle": 0.0,
    }


def test_messages_are_sent_one_at_a_time_because_the_app_cannot_split_them():
    """Found with the real app: two messages in one packet are both thrown away."""

    async def scenario():
        server = FakeOpenGolfSim(club=None)
        await server.start()
        # What the app does with two messages that arrive together.
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b'{"type":"device","status":"ready"}\n{"type":"device","status":"busy"}\n')
        await writer.drain()
        refusal = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        assert refusal == {"status": 400, "error": "Unable to parse payload"}
        assert server.received == [] and server.bad_lines == 1

        # The client never gives it two together, however fast it is asked to send.
        sink = OpenGolfSimSink(OpenGolfSimConfig(port=server.port, reconnect_s=0.05))
        await sink.start()
        assert await sink.wait_connected(5)
        started = asyncio.get_running_loop().time()
        await asyncio.gather(sink.set_ready(True), sink.send_shot(result()), sink.set_ready(False))
        took = asyncio.get_running_loop().time() - started
        await server.wait_for(lambda: len(server.received) == 3)
        await sink.stop()
        await server.stop()
        return server, sink, took

    server, sink, took = run(scenario())
    assert server.bad_lines == 1 and sink.rejected == 0  # only the two sent together above
    assert [m["type"] for m in server.received] == ["device", "shot", "device"]
    # Two gaps of 0.1 s, each short by at most a tick of the clock (15.6 ms on Windows).
    assert took >= 0.165


def app_that_answers(*answers: bytes):
    """A server that answers each message it is sent with the next of `answers`."""
    received: list[dict] = []

    async def handle(reader, writer):
        replies = list(answers)
        while chunk := await reader.read(65536):
            received.append(json.loads(chunk))
            if replies and (reply := replies.pop(0)):
                writer.write(reply)
                await writer.drain()
        writer.close()

    return received, handle


REFUSAL = b'{"status":400,"error":"Unable to parse payload"}\n'
REPEATED = b'{"type":"shot","shot":{"ballSpeed":156.5858}}\n'


def send_one_shot(*answers: bytes, **settings):
    async def scenario():
        received, handle = app_that_answers(*answers)
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        sink = OpenGolfSimSink(OpenGolfSimConfig(port=port, send_gap_s=0.01, **settings))
        await sink.start()
        assert await sink.wait_connected(5)
        error = None
        try:
            await sink.send_shot(result())
        except SinkError as exc:
            error = exc
        await sink.stop()
        server.close()
        await server.wait_closed()
        return received, sink, error

    return run(scenario())


def test_a_shot_the_app_rejects_is_sent_again():
    received, sink, error = send_one_shot(REFUSAL, REPEATED)
    assert error is None and sink.rejected == 1
    assert [m["type"] for m in received] == ["shot", "shot"] and received[0] == received[1]


def test_a_shot_rejected_twice_is_reported():
    received, sink, error = send_one_shot(REFUSAL, REFUSAL)
    assert "rejected the shot twice" in str(error) and len(received) == 2


def test_a_shot_that_is_not_repeated_back_is_sent_once_and_warned_about(caplog):
    # An app that says nothing: the shot is not sent twice, and it is not an error.
    received, sink, error = send_one_shot(b"", ack_timeout_s=0.2)
    assert error is None and len(received) == 1
    assert "did not repeat it back" in caplog.text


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
    assert sent["spinAxis"] == pytest.approx(-10.0)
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


@pytest.mark.parametrize(
    "make",
    [
        lambda: OpenGolfSimSink(OpenGolfSimConfig(port=1, reconnect_s=0.2)),
        lambda: GSProSink(GSProConfig(port=1, reconnect_s=0.2)),
    ],
)
def test_a_sink_stops_even_as_a_connection_attempt_fails(monkeypatch, make):
    """Python 3.11's wait_for() drops a cancel that arrives just as what it waits for
    ends. The sink then kept retrying and the service never finished stopping."""

    async def scenario():
        attempt = asyncio.get_running_loop().create_future()

        async def refused(*args, **kwargs):
            await attempt
            raise ConnectionRefusedError("nobody is listening")

        monkeypatch.setattr(asyncio, "open_connection", refused)
        sink = make()
        await sink.start()
        await asyncio.sleep(0.05)
        task = sink._task
        attempt.set_result(None)
        await asyncio.sleep(0)  # the attempt fails in this turn, or the next
        stopping = asyncio.ensure_future(sink.stop())
        done, _ = await asyncio.wait([stopping], timeout=3)
        task.cancel()  # so that a failure here does not hang the test
        return bool(done)

    assert run(scenario())
