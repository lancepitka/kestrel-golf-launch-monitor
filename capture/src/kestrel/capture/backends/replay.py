"""A recording played back as the hardware: two cameras and a control board.

The recorded strips are delivered at the recorded frame rate with their own frame
numbering, so a frame that was lost when the shot was captured is lost again. Before
them the first frame is repeated for `replay.lead_s`, which is the ball lying still
long enough for the daemon to call it ready; after them the last frame is repeated
for `replay.tail_s`. The stand-in board accepts every command and reports the
recorded exposure telemetry. Starting the triggers starts the recording from the top.

With `replay.loop` the whole of it (the ball lying still, the shot, the empty view) is
played again and again, with frame numbers and times that carry on: a unit with no
cameras that takes a shot every few seconds, for trying the Pi's software on a Pi.
"""

import threading
import time
from dataclasses import dataclass, replace

from kestrel.protocol import calibfile
from kestrel.protocol import controller as wire
from kestrel.protocol.messages import MODE_PUTT

from ..config import CaptureConfig
from ..interfaces import CameraFrame, Hardware
from ..record import Recording, RecordingInfo


class Player:
    """The replay's trigger clock, shared by the cameras and the board."""

    def __init__(
        self,
        info: RecordingInfo,
        *,
        lead_frames: int,
        tail_frames: int,
        speed: float,
        loop: bool = False,
    ):
        if speed <= 0:
            raise ValueError("replay speed must be above zero")
        self.info = info
        self.camera_period_ns = round(info.timing.period_us * 1000)
        self.period_ns = round(self.camera_period_ns / speed)  # by the wall clock
        self.lead = lead_frames
        self.window = info.last_index - info.first_index + 1
        self.total = lead_frames + self.window + tail_frames  # triggers in one playing
        self.loop = loop
        self._lock = threading.Lock()
        self._t0: int | None = None
        self._run = 0

    def start(self) -> None:
        with self._lock:
            self._t0 = time.monotonic_ns()
            self._run += 1

    def stop(self) -> None:
        with self._lock:
            self._t0 = None

    def state(self) -> tuple[int, int]:
        """(which run this is, how many triggers have fired in it)."""
        with self._lock:
            if self._t0 is None:
                return self._run, 0
            fired = int((time.monotonic_ns() - self._t0) // self.period_ns)
            return self._run, fired if self.loop else min(self.total, fired)

    def wait_s(self, trigger: int) -> float:
        """Seconds until `trigger` fires. A short nap if the triggers are stopped."""
        with self._lock:
            if self._t0 is None:
                return 0.01
            due = self._t0 + (trigger + 1) * self.period_ns
            return (due - time.monotonic_ns()) / 1e9

    @property
    def finished(self) -> bool:
        if self.loop:
            return False
        run, fired = self.state()
        return run > 0 and fired >= self.total

    def place(self, trigger: int) -> tuple[int, int]:
        """(which playing of the recording `trigger` is in, its trigger in that playing)."""
        return divmod(trigger, self.total) if self.loop else (0, trigger)

    def impact_trigger(self) -> int:
        """The trigger number the recorded impact frame has in the replay."""
        return self.lead + self.info.impact_index - self.info.first_index


class ReplayCamera:
    def __init__(self, player: Player, recording: Recording, cam: int) -> None:
        self._player = player
        self._record = recording.info.cameras[cam]
        self._frames = recording.frames[cam]
        self.serial = self._record.serial
        self.width = self._record.width
        self.height = self._record.height
        self.offset_y = self._record.offset_y
        self._where = {index: pos for pos, index in enumerate(self._record.indices)}
        self._clock_ns = 1_000_000_000 * (cam + 1)  # the cameras' clocks are unrelated
        self._run = 0
        self._next = 0
        self.delivered = 0

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...

    def _frame(self, trigger: int) -> CameraFrame | None:
        playing, trigger = self._player.place(trigger)
        frame = self._played(trigger)
        if frame is None or not playing:
            return frame
        shift = playing * self._player.total  # each playing carries on from the one before
        return replace(
            frame,
            frame_id=frame.frame_id + shift,
            timestamp_ns=frame.timestamp_ns + shift * self._player.camera_period_ns,
        )

    def _played(self, trigger: int) -> CameraFrame | None:
        record, player = self._record, self._player
        if not record.indices:
            return None  # this camera delivered nothing when the recording was made
        first = player.info.first_index
        own_first = record.indices[0] - first  # normally 0
        own_last = record.indices[-1] - first
        k = trigger - player.lead  # place in the recorded window
        if k < own_first:
            pos, steps = 0, k - own_first  # the first frame, repeated
        elif k > own_last:
            pos, steps = len(record.indices) - 1, k - own_last  # the last frame, repeated
        else:
            pos, steps = self._where.get(first + k), 0
            if pos is None:
                return None  # lost when the shot was captured
        base = player.lead + own_first
        return CameraFrame(
            frame_id=base + record.frame_ids[pos] - record.frame_ids[0] + steps,
            timestamp_ns=self._clock_ns
            + (base + steps) * player.camera_period_ns
            + record.timestamps_ns[pos]
            - record.timestamps_ns[0],
            host_ns=time.monotonic_ns(),
            image=self._frames[pos],
        )

    def read(self, timeout_s: float) -> CameraFrame | None:
        deadline = time.monotonic() + timeout_s
        while True:
            run, fired = self._player.state()
            if run != self._run:
                self._run, self._next = run, 0
            while self._next < fired:
                frame = self._frame(self._next)
                self._next += 1
                if frame is not None:
                    self.delivered += 1
                    return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(max(0.0002, min(remaining, self._player.wait_s(self._next), 0.01)))


class ReplayBoard:
    """Answers the control board's serial protocol for a replay."""

    def __init__(self, player: Player, wait_s: float = 0.005) -> None:
        self._player = player
        self._wait_s = wait_s
        self._decoder = wire.PacketDecoder()
        self._pending = bytearray()
        self._arrived = threading.Condition()
        self._closed = False
        self._state = wire.State.IDLE
        self._run = 0
        self._reported = 0
        self._rows = {row.index: row for row in player.info.telemetry}
        self._have = [set(camera.indices) for camera in player.info.cameras]
        strobes = sorted(row.strobe for row in player.info.telemetry)
        self._strobe = strobes[len(strobes) // 2] if strobes else 0

    def write(self, data: bytes) -> int:
        replies = b"".join(wire.encode(self._command(m)) for m in self._decoder.feed(bytes(data)))
        with self._arrived:
            self._pending += replies
            self._arrived.notify_all()
        return len(data)

    def read(self, size: int) -> bytes:
        with self._arrived:
            if not self._pending and not self._closed:
                self._arrived.wait(self._wait_s)
            self._pending += self._telemetry()
            data = bytes(self._pending[:size])
            del self._pending[:size]
            return data

    def close(self) -> None:
        with self._arrived:
            self._closed = True
            self._arrived.notify_all()

    def _command(self, msg):
        if isinstance(msg, wire.Ping):
            return wire.Pong(wire.PROTOCOL_VERSION, 0, 0, 0)
        if isinstance(msg, wire.GetStatus):
            return wire.Status(
                state=self._state,
                vin_mv=24000,
                v5_mv=5000,
                power_good=1,
                fault_flags=wire.Fault.NONE,
                temperature_dc=250,
                frame_counter=self._player.state()[1],
            )
        if isinstance(msg, wire.Start):
            self._player.start()
            self._state = wire.State.RUNNING
        elif isinstance(msg, wire.Arm):
            self._state = wire.State.ARMED
        elif isinstance(msg, wire.Stop | wire.ClearFault):
            self._player.stop()
            self._state = wire.State.IDLE
        return wire.Ack(cmd=msg.TYPE, result=wire.Result.OK)

    def _delays(self, trigger: int) -> tuple[tuple[float | None, float | None], int]:
        player = self._player
        k = player.place(trigger)[1] - player.lead
        if not 0 <= k < player.window:
            return (0.0, 0.0), self._strobe  # a repeated frame
        index = player.info.first_index + k
        row = self._rows.get(index)
        if row is not None:
            return row.delays_us, row.strobe
        # No record was kept: say a camera exposed if its frame is in the recording.
        return tuple(0.0 if index in have else None for have in self._have), self._strobe

    def _telemetry(self) -> bytes:
        run, fired = self._player.state()
        if run != self._run:
            self._run, self._reported = run, 0
        out = bytearray()
        while self._reported < fired:
            count = min(wire.MAX_TELEMETRY_RECORDS, fired - self._reported)
            records = []
            for trigger in range(self._reported, self._reported + count):
                delays, strobe = self._delays(trigger)
                records.append(
                    wire.TelemetryRecord(
                        frame_counter=trigger,
                        cam1_delay_ticks=wire.us_to_ticks(delays[0]),
                        cam2_delay_ticks=wire.us_to_ticks(delays[1]),
                        flash1_adc=strobe,  # a recording keeps one reading a frame
                        flash2_adc=wire.ADC_NONE,
                    )
                )
            out += wire.encode(wire.Telemetry(tuple(records)))
            self._reported += count
        return bytes(out)


@dataclass
class ReplayHardware(Hardware):
    player: Player | None = None


def prepare(cfg: CaptureConfig, recording: Recording) -> calibfile.Calibration:
    """Set the daemon up as it was when the recording was made. Returns its calibration."""
    cfg.timing = recording.info.timing_config
    cfg.modes.default = recording.info.mode
    cfg.record.enabled = False  # a replay is not recorded again
    return recording.info.calibration


def open_hardware(cfg: CaptureConfig, recording: Recording) -> ReplayHardware:
    period_s = recording.info.timing.period_us / 1e6
    tail_s = cfg.replay.tail_s
    if recording.info.mode == MODE_PUTT:
        # The daemon follows a putt for a long time: keep frames coming until it lets go.
        tail_s = max(tail_s, cfg.putt.post_impact_ms / 1000 + 0.1)
    player = Player(
        recording.info,
        lead_frames=round(cfg.replay.lead_s / period_s),
        tail_frames=round(tail_s / period_s),
        speed=cfg.replay.speed,
        loop=cfg.replay.loop,
    )
    return ReplayHardware(
        cameras=(ReplayCamera(player, recording, 0), ReplayCamera(player, recording, 1)),
        controller=ReplayBoard(player),
        description=f"recording '{recording.info.name}' ({recording.info.kind}, "
        f"{player.window} frames, {recording.megabytes():.0f} MB)",
        player=player,
    )
