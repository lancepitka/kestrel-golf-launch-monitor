"""A simulated control board: answers the Pi <-> STM32 protocol byte for byte (project notes 10.5).

`SimController` is the firmware's behaviour as the capture daemon should be able to
rely on it: the command state machine, the safety limits that hold whatever the host
asks, per-frame telemetry, and faults. It drives the simulated world's trigger train.
Where the notes leave firmware behaviour open, the choice made here is marked
"assumed" and should be carried into the firmware or changed in both places.

`SimSerial` connects it to the daemon inside one process. `serve_tcp` puts it on a
TCP port instead, which pyserial opens as socket://host:port, so the daemon's real
serial code path can be exercised.
"""

import contextlib
import socket
import struct
import threading

import numpy as np

from kestrel.protocol import controller as wire
from kestrel.protocol.messages import Timing

from .world import SimWorld

FW_VERSION = (0, 1, 0)

# Safety limits (project notes 10.4). The firmware enforces these whatever the host sends.
MAX_FLASH_WIDTH_US = 50
MIN_PERIOD_US = 2000
MAX_PERIOD_US = 1_000_000

_STROBE_PEAK_ADC = 310  # about 5 A through 0.05 ohm on a 12-bit, 3.3 V converter. Illustrative.


class SimController:
    def __init__(self, world: SimWorld, *, telemetry_batch: int = 8, seed: int = 0) -> None:
        self.world = world
        self.telemetry_batch = min(telemetry_batch, wire.MAX_TELEMETRY_RECORDS)
        self.state = wire.State.IDLE
        self.faults = wire.Fault.NONE
        self.laser = False
        self.commands = 0
        self.bad_packets = 0
        self._timing = wire.SetTiming(
            period_us=round(world.sim.cfg.timing.period_us),
            flash1_us=0,
            flash2_us=0,
            width_us=0,
            mode=wire.Mode.OFF,
        )
        self._triggering = False
        self._reported = 0  # frames of the current run already sent as telemetry
        self._flush = False  # send what is left of a stopped run's telemetry
        self._buffer = bytearray()
        self._rng = np.random.default_rng(seed)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ bytes in, bytes out

    def feed(self, data: bytes) -> bytes:
        """Take bytes from the host and return the replies."""
        out = bytearray()
        with self._lock:
            self._buffer += data
            while True:
                end = self._buffer.find(0)
                if end < 0:
                    break
                block = bytes(self._buffer[:end])
                del self._buffer[: end + 1]
                if block:
                    reply = self._packet(block)
                    if reply is not None:
                        out += wire.encode(reply)
            if len(self._buffer) > 2 * wire.MAX_PACKET:
                self._buffer.clear()
                self.bad_packets += 1
        return bytes(out)

    def poll(self) -> bytes:
        """Telemetry that has become due. Call often."""
        with self._lock:
            self._check_strobe()
            flush, self._flush = self._flush, False
            return self._telemetry(flush=flush)

    def _packet(self, block: bytes):
        try:
            raw = wire.cobs_decode(block)
            if len(raw) < 3 or len(raw) > wire.MAX_PACKET:
                raise wire.PacketError("bad length")
            body, (crc,) = raw[:-2], struct.unpack("<H", raw[-2:])
            if wire.crc16(body) != crc:
                raise wire.PacketError("CRC mismatch")
        except wire.PacketError:
            self.bad_packets += 1  # a damaged packet gets no reply; the host times out
            return None
        kind = body[0]
        cls = wire.MESSAGE_TYPES.get(kind)
        if cls is None or kind >= 0x80:
            return wire.Ack(cmd=kind, result=wire.Result.UNKNOWN)
        try:
            message = cls.from_payload(body[1:])
        except wire.PacketError:
            return wire.Ack(cmd=kind, result=wire.Result.INVALID)
        self.commands += 1
        self._check_strobe()
        return self._command(message)

    # ------------------------------------------------------------------ commands

    def _command(self, msg):
        ok = wire.Ack(cmd=msg.TYPE, result=wire.Result.OK)
        if isinstance(msg, wire.Ping):
            return wire.Pong(wire.PROTOCOL_VERSION, *FW_VERSION)
        if isinstance(msg, wire.GetStatus):
            return self._status()
        if isinstance(msg, wire.Laser):
            self.laser = bool(msg.on)
            return ok
        if isinstance(msg, wire.Stop):
            self._stop()
            if self.state is not wire.State.FAULT:
                self.state = wire.State.IDLE
            return ok
        if isinstance(msg, wire.ClearFault):
            # Assumed: clearing a fault always ends in IDLE with the triggers stopped,
            # so the host has to arm and start again on purpose.
            self._stop()
            self.faults = wire.Fault.NONE
            self.world.clear_trip()
            self.state = wire.State.IDLE
            return ok
        if self.state is wire.State.FAULT:
            return wire.Ack(cmd=msg.TYPE, result=wire.Result.FAULT)
        if isinstance(msg, wire.SetTiming):
            if self.state is not wire.State.IDLE:
                return wire.Ack(cmd=msg.TYPE, result=wire.Result.BAD_STATE)
            if not timing_allowed(msg):
                self.faults |= wire.Fault.TIMING_REJECTED  # assumed: a flag, not a latched fault
                return wire.Ack(cmd=msg.TYPE, result=wire.Result.INVALID)
            self._timing = msg
            return ok
        if isinstance(msg, wire.Arm):
            if self.state is not wire.State.IDLE:
                return wire.Ack(cmd=msg.TYPE, result=wire.Result.BAD_STATE)
            self.state = wire.State.ARMED
            return ok
        if isinstance(msg, wire.Start):
            if self.state is not wire.State.ARMED:
                return wire.Ack(cmd=msg.TYPE, result=wire.Result.BAD_STATE)
            self.world.start_triggers(self._world_timing())
            self._triggering = True
            self._reported = 0
            self.state = wire.State.RUNNING
            return ok
        return wire.Ack(cmd=msg.TYPE, result=wire.Result.UNKNOWN)

    def _world_timing(self) -> Timing:
        t = self._timing
        offsets = {
            wire.Mode.OFF: (),
            wire.Mode.SINGLE: (float(t.flash1_us),),
            wire.Mode.DOUBLE: (float(t.flash1_us), float(t.flash2_us)),
        }[t.mode]
        return Timing(
            period_us=float(t.period_us),
            exposure_us=self.world.sim.cfg.timing.exposure_us,  # the camera's, not the board's
            flash_offsets_us=offsets,
            flash_width_us=float(t.width_us),
        )

    def _stop(self) -> None:
        if self._triggering:
            self.world.stop_triggers()
            self._triggering = False
            self._flush = True

    def _check_strobe(self) -> None:
        """An overcurrent trip latches: the strobe stays dark, the triggers carry on (assumed)."""
        if self.world.tripped() and not self.faults & wire.Fault.COMP_TRIP:
            self.faults |= wire.Fault.COMP_TRIP
            self.state = wire.State.FAULT

    def _status(self) -> wire.Status:
        return wire.Status(
            state=self.state,
            vin_mv=24000 + int(self._rng.integers(-40, 41)),
            v5_mv=5000 + int(self._rng.integers(-15, 16)),
            power_good=1,
            fault_flags=self.faults,
            temperature_dc=352,
            frame_counter=self.world.frames_issued() & 0xFFFFFFFF,
            laser=int(self.laser),
        )

    # ------------------------------------------------------------------ telemetry

    def _telemetry(self, *, flush: bool) -> bytes:
        run = self.world.run
        if run.timing is None:
            return b""
        issued = self.world.frames_issued(run)
        out = bytearray()
        lit = bool(run.timing.flash_offsets_us) and not self.faults & wire.Fault.COMP_TRIP
        while issued - self._reported >= (1 if flush else self.telemetry_batch):
            count = min(self.telemetry_batch, issued - self._reported)
            records = []
            for index in range(self._reported, self._reported + count):
                delays = [self.world.exposure_delay_us(cam, run, index) for cam in (0, 1)]
                if None in delays:
                    self.faults |= wire.Fault.EXPOSURE_MISSING
                peak = _STROBE_PEAK_ADC + int(self._rng.integers(-3, 4)) if lit else 0
                records.append(
                    wire.TelemetryRecord(
                        frame_counter=index,
                        cam1_delay_ticks=wire.us_to_ticks(delays[0]),
                        cam2_delay_ticks=wire.us_to_ticks(delays[1]),
                        strobe_peak_adc=peak,
                    )
                )
            out += wire.encode(wire.Telemetry(tuple(records)))
            self._reported += count
        return bytes(out)


def timing_allowed(t: wire.SetTiming) -> bool:
    """The firmware's safety limits on a timing request (project notes 10.4).

    The request carries no exposure time, so "flashes only inside the exposure
    window" cannot be checked here; see the open item in the project notes.
    """
    if not MIN_PERIOD_US <= t.period_us <= MAX_PERIOD_US:
        return False
    if t.mode is wire.Mode.OFF:
        return True
    if not 1 <= t.width_us <= MAX_FLASH_WIDTH_US:
        return False
    last = t.flash1_us
    if t.mode is wire.Mode.DOUBLE:
        if t.flash2_us < t.flash1_us + t.width_us:
            return False  # the second flash would start before the first has ended
        last = t.flash2_us
    return last + t.width_us <= t.period_us


class SimSerial:
    """The simulated board as a serial-like link, in the same process as the daemon."""

    def __init__(self, controller: SimController, *, wait_s: float = 0.005) -> None:
        self.controller = controller
        self._wait_s = wait_s
        self._pending = bytearray()
        self._arrived = threading.Condition()
        self._closed = False

    def write(self, data: bytes) -> int:
        reply = self.controller.feed(bytes(data))
        with self._arrived:
            self._pending += reply
            self._arrived.notify_all()
        return len(data)

    def read(self, size: int) -> bytes:
        with self._arrived:
            if not self._pending and not self._closed:
                self._arrived.wait(self._wait_s)
            self._pending += self.controller.poll()
            data = bytes(self._pending[:size])
            del self._pending[:size]
            return data

    def close(self) -> None:
        with self._arrived:
            self._closed = True
            self._arrived.notify_all()


def serve_tcp(controller: SimController, host: str = "127.0.0.1", port: int = 0):
    """Serve the simulated board on a TCP port, one client at a time.

    Returns (port, stop): the port listened on and a function that shuts it down.
    """
    server = socket.create_server((host, port))
    server.settimeout(0.05)
    stopping = threading.Event()

    def serve() -> None:
        while not stopping.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(0.005)
                while not stopping.is_set():
                    try:
                        data = conn.recv(4096)
                        if not data:
                            break
                        reply = controller.feed(data)
                    except TimeoutError:
                        reply = b""
                    except OSError:
                        break
                    reply += controller.poll()
                    if reply:
                        with contextlib.suppress(OSError):
                            conn.sendall(reply)

    thread = threading.Thread(target=serve, name="sim-controller-tcp", daemon=True)
    thread.start()

    def stop() -> None:
        stopping.set()
        server.close()
        thread.join(timeout=2.0)

    return server.getsockname()[1], stop
