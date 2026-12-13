"""GSPro Open Connect output against the stand-in server.

Checks our side of the protocol as the project notes (10.10) describe it. It cannot
show that GSPro itself agrees: that needs GSPro, or OpenGolfSim's Open Connect plugin.
"""

import asyncio
import json

import pytest

from kestrel.analysis.config import AnalysisConfig, GSProConfig
from kestrel.analysis.service import build_sinks
from kestrel.analysis.sinks import gspro
from kestrel.analysis.sinks.base import SinkError
from kestrel.analysis.sinks.gspro import GSProSink
from kestrel.protocol.messages import MODE_PUTT
from kestrel.protocol.result import BallLaunch, ClubDelivery, ShotResult
from kestrel.sim.gspro_server import FakeGSPro
from kestrel.tools import fake_shot


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def a_shot(**changes) -> ShotResult:
    values = {
        "speed_mps": 67.056,  # 150 mph
        "vla_deg": 12.5,
        "hla_deg": 3.0,  # left
        "total_spin_rpm": 3000.0,
        "spin_axis_deg": 10.0,  # curving left
    }
    return ShotResult(shot_id="t1", ball=BallLaunch.from_angles(**{**values, **changes}))


def test_shot_message_units_and_signs():
    message = gspro.shot_message(a_shot(), GSProConfig(), 7)
    assert message["DeviceID"] == "kestrel" and message["APIversion"] == "1"
    assert message["Units"] == "Yards" and message["ShotNumber"] == 7
    ball = message["BallData"]
    assert ball["Speed"] == pytest.approx(150.0, abs=0.01)  # mph
    assert ball["VLA"] == pytest.approx(12.5, abs=0.01)
    # kestrel's positive is left; the convention assumed for GSPro is positive = right.
    assert ball["HLA"] == pytest.approx(-3.0, abs=0.01)
    assert ball["SpinAxis"] == pytest.approx(-10.0, abs=0.01)
    assert ball["TotalSpin"] == pytest.approx(3000.0, abs=0.1)
    assert ball["BackSpin"] == pytest.approx(2954.4, abs=0.1)
    assert ball["SideSpin"] == pytest.approx(-520.9, abs=0.1)
    assert message["ShotDataOptions"] == {
        "ContainsBallData": True,
        "ContainsClubData": False,
        "LaunchMonitorIsReady": True,
        "LaunchMonitorBallDetected": True,
        "IsHeartBeat": False,
    }
    assert "ClubData" not in message
    json.dumps(message)  # plain JSON types only

    flipped = GSProConfig(hla_positive="left", spin_axis_positive="left")
    ball = gspro.shot_message(a_shot(), flipped, 1)["BallData"]
    assert ball["HLA"] == pytest.approx(3.0, abs=0.01) and ball["SideSpin"] > 0


def test_club_data_goes_with_the_shot_when_it_was_measured():
    shot = a_shot()
    shot.club = ClubDelivery(
        speed_mps=44.704, path_deg=2.0, attack_deg=-3.5, face_deg=1.5, face_estimated=True
    )
    message = gspro.shot_message(shot, GSProConfig(), 3)
    assert message["ShotDataOptions"]["ContainsClubData"] is True
    club = message["ClubData"]
    assert club["Speed"] == pytest.approx(100.0, abs=0.01)  # mph
    assert club["SpeedAtImpact"] == club["Speed"]
    assert club["AngleOfAttack"] == pytest.approx(-3.5)
    # Left is positive in kestrel; the convention assumed for GSPro is positive = right.
    assert club["Path"] == pytest.approx(-2.0) and club["FaceToTarget"] == pytest.approx(-1.5)
    # What kestrel does not measure is sent as zero.
    assert club["Loft"] == club["Lie"] == club["ClosureRate"] == 0.0
    json.dumps(message)

    same_way = gspro.shot_message(shot, GSProConfig(hla_positive="left"), 3)["ClubData"]
    assert same_way["Path"] == pytest.approx(2.0) and same_way["FaceToTarget"] == pytest.approx(1.5)

    # The estimated face can be kept back, and so can all of it.
    no_guess = gspro.shot_message(shot, GSProConfig(estimated_face=False), 3)["ClubData"]
    assert no_guess["FaceToTarget"] == 0.0 and no_guess["Path"] == pytest.approx(-2.0)
    without = gspro.shot_message(shot, GSProConfig(club_data=False), 3)
    assert "ClubData" not in without and without["ShotDataOptions"]["ContainsClubData"] is False

    # An attack angle that was left out goes as zero; a putt carries no club data.
    shot.club = ClubDelivery(speed_mps=44.704, path_deg=2.0, face_deg=1.5, face_estimated=True)
    assert gspro.shot_message(shot, GSProConfig(), 3)["ClubData"]["AngleOfAttack"] == 0.0
    shot.mode = MODE_PUTT
    assert "ClubData" not in gspro.shot_message(shot, GSProConfig(), 3)


def test_a_shot_without_measured_spin_sends_the_fallback():
    result = ShotResult(shot_id="t2", ball=BallLaunch(velocity_mps=(60.0, 0.0, 12.0)))
    ball = gspro.shot_message(result, GSProConfig(fallback_spin_rpm=2600.0), 1)["BallData"]
    assert (ball["TotalSpin"], ball["SpinAxis"], ball["SideSpin"]) == (2600.0, 0.0, 0.0)


def test_heartbeat_message():
    beat = gspro.heartbeat_message(GSProConfig(), 4, ready=False)
    assert beat["ShotNumber"] == 4 and "BallData" not in beat
    assert beat["ShotDataOptions"]["IsHeartBeat"] is True
    assert beat["ShotDataOptions"]["ContainsBallData"] is False
    assert beat["ShotDataOptions"]["LaunchMonitorIsReady"] is False


def test_objects_written_back_to_back_are_split():
    values, rest = gspro.split_objects('{"Code":200}{"Code":201,"Player":{"Club":"DR"}}  {"Co')
    assert values == [{"Code": 200}, {"Code": 201, "Player": {"Club": "DR"}}]
    assert rest == '{"Co'
    values, rest = gspro.split_objects(rest + 'de": 501, "Message": "a } brace"}\n')
    assert values == [{"Code": 501, "Message": "a } brace"}] and rest == ""
    assert gspro.split_objects("") == ([], "")


def test_ready_shots_club_and_reconnect_over_tcp():
    async def scenario():
        server = FakeGSPro(club="DR", handed="LH")
        await server.start()
        clubs, replies = [], []
        cfg = GSProConfig(port=server.port, heartbeat_s=0.2, reconnect_s=0.1)
        sink = GSProSink(cfg, on_club=clubs.append, on_response=replies.append)
        await sink.start()
        try:
            assert await sink.wait_connected(5)
            # Player information arrives on connecting; a heartbeat says "not ready".
            await server.wait_for(lambda: len(server.heartbeats) >= 1)
            assert server.ready is False
            for _ in range(100):
                if clubs:
                    break
                await asyncio.sleep(0.01)
            assert clubs[0].id == "DR" and sink.handed == "LH"

            await sink.set_ready(True)
            await server.wait_for(lambda: server.ready is True)

            await sink.send_shot(a_shot())
            await sink.send_shot(a_shot(speed_mps=40.0))
            await server.wait_for(lambda: len(server.shots) == 2)
            assert [shot["ShotNumber"] for shot in server.shots] == [1, 2]
            assert server.shots[0]["BallData"]["Speed"] == pytest.approx(150.0, abs=0.01)
            for _ in range(100):
                if sum(reply.get("Code") == 200 for reply in replies) == 2:
                    break
                await asyncio.sleep(0.01)
            assert sum(reply.get("Code") == 200 for reply in replies) == 2

            # Heartbeats keep coming on their own, and carry the ready state.
            seen = len(server.heartbeats)
            await server.wait_for(lambda: len(server.heartbeats) >= seen + 2)
            assert server.heartbeats[-1]["ShotDataOptions"]["LaunchMonitorIsReady"] is True

            await server.send_player("PW")
            for _ in range(100):
                if clubs[-1].id == "PW":
                    break
                await asyncio.sleep(0.01)
            assert clubs[-1].id == "PW" and sink.club.name == "PW"

            # GSPro restarts: the sink reconnects and carries on numbering shots.
            await server.stop()
            for _ in range(200):
                if not sink.connected:
                    break
                await asyncio.sleep(0.01)
            with pytest.raises(SinkError, match="not connected"):
                await sink.send_shot(a_shot())
            await server.start()
            assert await sink.wait_connected(5)
            await sink.send_shot(a_shot())
            await server.wait_for(lambda: len(server.shots) == 3)
            assert server.shots[-1]["ShotNumber"] == 3
            assert server.heartbeats[-1]["ShotDataOptions"]["LaunchMonitorIsReady"] is True
        finally:
            await sink.stop()
            await server.stop()

    run(scenario())


def test_both_simulators_can_be_on_at_once():
    cfg = AnalysisConfig()
    assert [sink.name for sink in build_sinks(cfg)] == ["opengolfsim"]  # GSPro is off by default
    cfg.sinks.gspro.enabled = True
    assert [sink.name for sink in build_sinks(cfg)] == ["opengolfsim", "gspro"]


def test_fake_shot_to_gspro(capsys):
    async def scenario():
        server = FakeGSPro()
        await server.start()
        try:
            args = fake_shot.build_parser().parse_args(
                ["--sink", "gspro", "--port", str(server.port), "--mph", "120", "--hla", "5",
                 "--axis", "-8", "--wait", "2"]
            )  # fmt: skip
            assert await fake_shot.run(args) == 0
            assert server.shots[0]["BallData"]["Speed"] == pytest.approx(120.0, abs=0.01)
            assert server.shots[0]["BallData"]["HLA"] == pytest.approx(-5.0, abs=0.01)
        finally:
            await server.stop()

    run(scenario())
    printed = capsys.readouterr().out
    assert "Sent to GSPro" in printed and "(sent HLA -5.00)" in printed
    assert "(sent SpinAxis +8.00)" in printed and "GSPro answered: 200" in printed
    assert "Club selected in the simulator: DR" in printed
