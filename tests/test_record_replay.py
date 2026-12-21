"""Raw recording and replay.

A shot is captured on the simulated rig with raw recording on. The recording is then
played back, in real time, through a second capture daemon that has no simulator
behind it, and must give the same shot.
"""

import asyncio
import functools
import shutil

import numpy as np
import pytest

from kestrel.analysis.config import AnalysisConfig
from kestrel.analysis.pipeline import analyse
from kestrel.capture import cli, record
from kestrel.capture.backends import replay
from kestrel.capture.config import CaptureConfig
from kestrel.capture.daemon import CaptureDaemon
from kestrel.capture.monitor import Disturbed, ShotCaptured
from kestrel.protocol.result import BallLaunch
from kestrel.sim.backend import open_hardware
from kestrel.sim.world import ManualClock

SETTLE_S = 0.35


def scenario(test):
    """Run an async test to completion, with a time limit so a hang fails instead."""

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 120))

    return wrapper


class Running:
    """A capture daemon running until the block ends. Nothing listens for its shots."""

    def __init__(self, cfg, hardware, calibration) -> None:
        cfg.link.port = 1
        cfg.link.reconnect_s = 0.05
        cfg.link.status_interval_s = 0.05
        self.hardware = hardware
        self.daemon = CaptureDaemon(cfg, hardware, calibration, shot_prefix="rec")
        self.events: list = []
        self.daemon.on_event = self.events.append

    async def __aenter__(self) -> "Running":
        self._task = asyncio.create_task(self.daemon.run())
        return self

    async def __aexit__(self, *exc) -> None:
        self.daemon.stop()
        await self._task
        self.hardware.close()

    async def until(self, condition, timeout: float = 20.0) -> None:
        async def poll() -> None:
            while not condition():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(poll(), timeout)

    def shots(self) -> list[ShotCaptured]:
        return [e for e in self.events if isinstance(e, ShotCaptured)]


async def capture(sim, folder, truth: BallLaunch | None, **settings) -> ShotCaptured | None:
    """Put a ball down on the simulated rig and strike it, with raw recording on."""
    hardware = open_hardware(sim.cfg, clock=ManualClock(), sim=sim)
    world = hardware.world
    cfg = CaptureConfig()
    cfg.hardware.ring_seconds = 0.5
    cfg.record.enabled = True
    cfg.record.folder = str(folder)
    for name, value in settings.items():
        setattr(cfg.record, name, value)
    calibration = sim.truth.to_calibration(created="2026-01-01")
    async with Running(cfg, hardware, calibration) as rig:
        await rig.until(lambda: world.run.running)
        world.place_ball(at_s=world.time_s + 0.02, offset_mm=(6.0, -9.0))
        if truth is not None:
            world.shoot(at_s=world.time_s + 0.02 + SETTLE_S + 0.05, launch=truth)
        else:
            world.cover(at_s=world.time_s + 0.02 + SETTLE_S + 0.05, duration_s=0.02)
        await asyncio.to_thread(
            world.advance, 0.02 + SETTLE_S + 0.05 + 0.1, lambda: rig.daemon.frames_processed
        )
        await asyncio.sleep(0.05)
        shots = rig.shots()
    return shots[0] if shots else None


async def play(recording: record.Recording, **settings):
    """Play a recording through a fresh daemon.

    Returns (its events, its counters, the player). The counters also hold "board": the
    daemon's log of what the replayed board reported, once it covers every recorded frame.
    """
    cfg = CaptureConfig()
    for name, value in settings.items():
        setattr(cfg.replay, name, value)
    calibration = replay.prepare(cfg, recording)
    hardware = replay.open_hardware(cfg, recording)
    player = hardware.player
    async with Running(cfg, hardware, calibration) as rig:
        await rig.until(lambda: player.finished)
        # The board's reports trail the frames: wait for the last recorded frame's.
        board = rig.daemon.telemetry
        await rig.until(lambda: board.latest >= player.lead + player.window - 1)
        await asyncio.sleep(0.3)
        stats = rig.daemon.stats()
        stats["board"] = board
    return rig.events, stats, player


def board_figures_played_back(board, recording: record.Recording, player) -> None:
    """Check what the replayed board reported for each recorded frame against the recording.

    A frame has the exposure delays the board reported when it was recorded. A frame the
    recording holds no report for is played back as 0.
    """
    info = recording.info
    rows = {row.index: row.delays_us for row in info.telemetry}
    for k in range(player.window):
        row = rows.get(info.first_index + k)
        for cam in (0, 1):
            played = board.exposure_delay_us(player.lead + k, cam)
            if row is None:
                assert played == 0.0, k
            else:
                assert played == pytest.approx(row[cam], abs=0.01), k


@pytest.fixture(scope="module")
def recorded(sim, tmp_path_factory):
    """One driver shot, captured once: (the shot as captured, its recording's folder, the truth)."""
    folder = tmp_path_factory.mktemp("raw")
    truth = BallLaunch.from_angles(
        speed_mps=62.0, vla_deg=13.0, hla_deg=-2.5, total_spin_rpm=3200.0, spin_axis_deg=6.0
    )
    shot = asyncio.run(asyncio.wait_for(capture(sim, folder, truth), 120))
    assert shot is not None
    return shot, folder / "rec-0001", truth


def test_a_shot_is_recorded_with_everything_needed_to_play_it(sim, recorded):
    shot, folder, _ = recorded
    assert sorted(p.name for p in folder.iterdir()) == ["cam0.raw", "cam1.raw", "recording.json"]
    recording = record.load(folder)
    info = recording.info
    assert (info.name, info.kind, info.mode) == ("rec-0001", "shot", "double")
    assert info.impact_index == shot.impact_index and info.closed_index == shot.closed_index
    # 40 ms before impact (20 frames at 2.05 ms) to a few frames after the shot was closed.
    assert info.first_index == shot.impact_index - 20
    assert shot.closed_index <= info.last_index <= shot.closed_index + 5
    assert info.timing.period_us == 2050.0 and info.timing_config == CaptureConfig().timing
    assert info.calibration.calibration_id == sim.truth.calibration_id
    count = info.last_index - info.first_index + 1
    for cam, camera in enumerate(info.cameras):
        assert camera.serial == sim.truth.cameras[cam].serial
        assert (camera.width, camera.height) == (1440, 480)
        assert camera.indices == list(range(info.first_index, info.last_index + 1))
        assert np.all(np.abs(np.diff(camera.timestamps_ns) - 2_050_000) < 10_000)  # its clock
        assert recording.frames[cam].shape == (count, 480, 1440)
    assert recording.megabytes() == pytest.approx(2 * count * 0.6912)
    # The board's telemetry for the frames it had reported by then. How many that is depends
    # on how far behind its reports were, so only what is there is checked.
    reported = [row.index for row in info.telemetry]
    assert reported == sorted(set(reported))
    assert all(info.first_index <= index <= info.last_index for index in reported)
    assert all(12.8 < row.delays_us[0] < 16.8 and row.strobe > 0 for row in info.telemetry)
    # The ball lies still in the first frame and has gone from the last.
    assert recording.frames[0][0].max() > 200
    assert recording.frames[0][-1].max() < recording.frames[0][0].max()


@scenario
async def test_a_recording_played_back_gives_the_same_shot(sim, recorded):
    shot, folder, truth = recorded
    recording = record.load(folder)
    # How many of the board's figures had arrived when the recording was written depends on
    # the machine. Give the frames that have none known figures, so every frame has some.
    info = recording.info
    have = {row.index for row in info.telemetry}
    info.telemetry += [
        record.TelemetryRow(index=index, delays_us=(14.0, 15.0), strobe=1000)
        for index in range(info.first_index, info.last_index + 1)
        if index not in have
    ]
    events, stats, player = await play(recording)

    replayed = [e for e in events if isinstance(e, ShotCaptured)]
    assert len(replayed) == 1, events
    again = replayed[0]
    # The impact is noticed in the same recorded frame, and the shot closed at the same one.
    assert again.impact_index == player.impact_trigger()
    assert again.closed_index - again.impact_index == shot.closed_index - shot.impact_index
    assert stats["dropped"] == [0, 0] and stats["missed_triggers"] == [0, 0]
    assert stats["frames"] == [player.total, player.total] and stats["resyncs"] == 1

    cfg = AnalysisConfig()
    first = analyse(shot.bundle, sim.truth, cfg).result
    second = analyse(again.bundle, sim.truth, cfg).result
    assert first.quality.ok and second.quality.ok
    assert second.ball.speed_mph == pytest.approx(first.ball.speed_mph, abs=0.05)
    assert second.ball.vla_deg == pytest.approx(first.ball.vla_deg, abs=0.05)
    assert second.ball.hla_deg == pytest.approx(first.ball.hla_deg, abs=0.05)
    assert second.ball.total_spin_rpm == pytest.approx(first.ball.total_spin_rpm, rel=0.02)
    assert abs(second.ball.speed_mph - truth.speed_mph) < 0.5
    # The crops of the flight are the recorded pixels.
    for mine, theirs in zip(again.bundle.shot.cameras, shot.bundle.shot.cameras, strict=True):
        assert len(mine.frames) == len(theirs.frames)
    # The board's figures come back from the recording, and the shot carries those that had
    # arrived when it was sent.
    board = stats["board"]
    board_figures_played_back(board, recording, player)
    for cam, camera in enumerate(again.bundle.shot.cameras):
        for frame in camera.frames:
            if frame.exposure_delay_us is not None:
                assert frame.exposure_delay_us == board.exposure_delay_us(frame.frame_index, cam)


@scenario
async def test_a_recording_written_before_the_boards_figures_arrived_still_plays(recorded):
    shot, folder, _ = recorded
    recording = record.load(folder)
    # The board reports in batches, so a recording can be written before the figures for its
    # last frames arrive. Take them away from every frame after impact.
    info = recording.info
    info.telemetry = [row for row in info.telemetry if row.index <= info.impact_index]
    events, stats, player = await play(recording)

    (again,) = [e for e in events if isinstance(e, ShotCaptured)]
    assert again.impact_index == player.impact_trigger()
    assert again.closed_index - again.impact_index == shot.closed_index - shot.impact_index
    assert stats["dropped"] == [0, 0] and stats["missed_triggers"] == [0, 0]
    board_figures_played_back(stats["board"], recording, player)
    after = [
        frame.exposure_delay_us
        for camera in again.bundle.shot.cameras
        for frame in camera.frames
        if frame.frame_index > again.impact_index
    ]
    assert after and all(delay in (0.0, None) for delay in after)


@scenario
async def test_a_frame_lost_in_the_recording_is_lost_again(recorded, tmp_path):
    shot, folder, _ = recorded
    source = record.load(folder)
    # Take one frame of the ball at rest away from camera 1, as if USB had dropped it.
    info = source.info
    lost = 5
    camera = info.cameras[1]
    for values in (camera.indices, camera.frame_ids, camera.timestamps_ns, camera.host_ns):
        del values[lost]
    info.telemetry = [row for row in info.telemetry if row.index != info.first_index + lost]
    damaged = record.Recording(
        info=info, frames=(source.frames[0], np.delete(np.asarray(source.frames[1]), lost, axis=0))
    )
    damaged.save(tmp_path / "damaged")

    events, stats, player = await play(record.load(tmp_path / "damaged"))
    assert stats["dropped"] == [0, 1]  # the FrameID skipped: a frame lost on its way
    assert stats["frames"] == [player.total, player.total - 1]
    assert stats["resyncs"] == 1  # the numbering held: the triggers were not restarted
    assert len([e for e in events if isinstance(e, ShotCaptured)]) == 1


def test_the_command_line_plays_a_recording(recorded, capsys, monkeypatch, tmp_path):
    _, folder, _ = recorded
    monkeypatch.chdir(tmp_path)  # no config folder here: built-in settings
    cli.main(["--recording", str(folder), "--port", "1"])
    out = capsys.readouterr().out
    assert "lost 0" in out and "shots 1 (0 sent)" in out and "trigger restarts 1" in out

    with pytest.raises(SystemExit, match="is not a recording"):
        cli.main(["--recording", str(tmp_path)])
    with pytest.raises(SystemExit, match="needs --recording"):
        cli.main(["--backend", "replay"])


@scenario
async def test_disturbances_are_recorded_only_when_asked(sim, tmp_path):
    assert await capture(sim, tmp_path / "off", None) is None
    assert not (tmp_path / "off").exists()

    assert await capture(sim, tmp_path / "on", None, disturbances=True) is None
    (folder,) = (tmp_path / "on").iterdir()
    recording = record.load(folder)
    assert recording.info.kind == "disturbed" and "has not moved" in recording.info.reason
    assert folder.name == "rec-disturbed-0001"

    # Played back, it is a disturbance again and not a shot.
    events, _, _ = await play(recording)
    assert [type(e) for e in events if isinstance(e, ShotCaptured | Disturbed)] == [Disturbed]


def test_recordings_are_never_overwritten_and_the_folder_has_a_limit(recorded, tmp_path, caplog):
    _, folder, _ = recorded
    recording = record.load(folder)
    with pytest.raises(record.RecordingError, match="already exists"):
        recording.save(folder)

    cfg = CaptureConfig().record
    cfg.enabled = True
    cfg.folder = str(tmp_path / "raw")
    cfg.max_total_mb = 1.5 * recording.megabytes()
    recorder = record.Recorder(cfg)
    assert recorder.wants("shot") and not recorder.wants("disturbed")
    assert recorder.save(recording) == tmp_path / "raw" / "rec-0001"
    assert recorder.save(recording) is None  # a second would go over the limit
    assert "raw recording is off" in caplog.text and not recorder.wants("shot")
    assert recorder.saved == 1

    # A recording that was cut short, or damaged, is refused with the reason.
    broken = tmp_path / "broken"
    shutil.copytree(tmp_path / "raw" / "rec-0001", broken)
    with open(broken / "cam1.raw", "r+b") as raw:
        raw.truncate(1000)
    with pytest.raises(record.RecordingError, match="1000 bytes, expected"):
        record.load(broken)
    (broken / "recording.json").unlink()
    with pytest.raises(record.RecordingError, match="not a recording"):
        record.load(broken)


@scenario
async def test_a_recording_played_in_a_loop_gives_a_shot_each_time(recorded):
    """A Pi with no cameras runs its service on a recording played again and again."""
    shot, folder, _ = recorded
    recording = record.load(folder)
    cfg = CaptureConfig()
    cfg.replay.loop, cfg.replay.lead_s = True, 0.6
    calibration = replay.prepare(cfg, recording)
    hardware = replay.open_hardware(cfg, recording)
    player = hardware.player
    async with Running(cfg, hardware, calibration) as rig:
        await rig.until(lambda: rig.daemon.stats()["shots"] >= 3, timeout=30)
        assert not player.finished
        stats = rig.daemon.stats()
    shots = [e for e in rig.events if isinstance(e, ShotCaptured)]
    assert len(shots) >= 3
    # Each playing is a new shot further on: the frame numbers carry on and are not lost.
    impacts = [s.impact_index for s in shots[:3]]
    assert impacts == [player.impact_trigger() + n * player.total for n in range(3)]
    for again in shots[:3]:
        assert again.closed_index - again.impact_index == shot.closed_index - shot.impact_index
    assert stats["dropped"] == [0, 0] and stats["missed_triggers"] == [0, 0]
    assert stats["resyncs"] == 1 and stats["false_alarms"] == 0


def test_the_service_plays_the_recording_its_settings_name(recorded, capsys, monkeypatch, tmp_path):
    _, folder, _ = recorded
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unit.toml").write_text(
        f'[hardware]\nbackend = "replay"\n\n[replay]\nrecording = "{folder.as_posix()}"\n',
        encoding="utf-8",
    )
    cli.main(["--config", "unit.toml", "--port", "1"])
    assert "shots 1 (0 sent)" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="or replay.recording in the settings"):
        cli.main(["--backend", "replay"])
