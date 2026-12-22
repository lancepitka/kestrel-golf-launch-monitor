"""Client for the control board (project notes 10.5), over any serial-like byte link.

Commands are sent one at a time and each waits for its reply. Telemetry, strobe
summaries and fault events arrive on their own and are handed to callbacks from the
reader thread.
"""

import logging
import queue
import threading

from kestrel.protocol import controller as wire
from kestrel.protocol.messages import MODE_DOUBLE, MODE_PUTT, MODE_SINGLE, Timing

from .interfaces import ByteLink

log = logging.getLogger(__name__)


class ControllerError(RuntimeError):
    pass


class ControllerTimeout(ControllerError):
    pass


class CommandRejected(ControllerError):
    def __init__(self, command: str, result: wire.Result) -> None:
        super().__init__(f"the control board refused {command}: {result.name}")
        self.result = result


def wire_mode(mode: str) -> wire.Mode:
    if mode == MODE_DOUBLE:
        return wire.Mode.DOUBLE
    if mode in (MODE_SINGLE, MODE_PUTT):
        return wire.Mode.SINGLE
    raise ValueError(f"unknown shot mode {mode!r}")


class ControllerClient:
    def __init__(
        self, link: ByteLink, *, timeout_s: float = 0.5, on_telemetry=None, on_event=None
    ) -> None:
        self._link = link
        self._timeout_s = timeout_s
        self._on_telemetry = on_telemetry  # called with a tuple of TelemetryRecord
        self._on_event = on_event  # called with a StrobeSummary or FaultEvent
        self._decoder = wire.PacketDecoder()
        self._replies: queue.Queue = queue.Queue()
        self._command_lock = threading.Lock()
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._read_loop, name="controller-rx", daemon=True)
        self._thread.start()

    @property
    def packet_errors(self) -> int:
        """Packets from the board that failed their CRC or framing."""
        return self._decoder.errors

    def close(self) -> None:
        self._closing.set()
        self._thread.join(timeout=2.0)

    def _read_loop(self) -> None:
        while not self._closing.is_set():
            try:
                data = self._link.read(4096)
            except Exception as exc:  # a port that has gone away surfaces here
                if not self._closing.is_set():
                    log.error("control board link failed: %s", exc)
                    self._replies.put(exc)
                return
            if not data:
                continue
            for message in self._decoder.feed(data):
                if isinstance(message, wire.Telemetry):
                    if self._on_telemetry is not None:
                        self._on_telemetry(message.records)
                elif isinstance(message, wire.UNSOLICITED):
                    if isinstance(message, wire.FaultEvent):
                        log.warning(
                            "control board fault at frame %d: %s",
                            message.frame_counter,
                            message.fault_flags,
                        )
                    if self._on_event is not None:
                        self._on_event(message)
                else:
                    self._replies.put(message)

    def _request(self, command, reply_type):
        name = type(command).__name__
        with self._command_lock:
            while True:  # anything left over is a reply nobody waited for
                try:
                    self._replies.get_nowait()
                except queue.Empty:
                    break
            self._link.write(wire.encode(command))
            try:
                reply = self._replies.get(timeout=self._timeout_s)
            except queue.Empty:
                raise ControllerTimeout(f"no reply to {name} within {self._timeout_s} s") from None
        if isinstance(reply, Exception):
            raise ControllerError(f"control board link failed: {reply}") from reply
        if isinstance(reply, wire.Ack) and reply_type is wire.Ack:
            if reply.cmd != command.TYPE:
                raise ControllerError(f"reply to {name} acknowledges command 0x{reply.cmd:02X}")
            if reply.result is not wire.Result.OK:
                raise CommandRejected(name, reply.result)
            return reply
        if isinstance(reply, wire.Ack) and reply.cmd == command.TYPE:
            raise CommandRejected(name, reply.result)
        if not isinstance(reply, reply_type):
            raise ControllerError(f"reply to {name} was {type(reply).__name__}")
        return reply

    def ping(self) -> wire.Pong:
        pong = self._request(wire.Ping(), wire.Pong)
        if pong.protocol_version != wire.PROTOCOL_VERSION:
            raise ControllerError(
                f"the control board speaks protocol {pong.protocol_version}, "
                f"this build speaks {wire.PROTOCOL_VERSION}"
            )
        return pong

    def status(self) -> wire.Status:
        return self._request(wire.GetStatus(), wire.Status)

    def set_timing(self, timing: Timing, mode: str) -> None:
        offsets = timing.flash_offsets_us
        self._request(
            wire.SetTiming(
                period_us=round(timing.period_us),
                flash1_us=round(offsets[0]),
                flash2_us=round(offsets[1]) if len(offsets) > 1 else 0,
                width_us=round(timing.flash_width_us),
                mode=wire_mode(mode),
            ),
            wire.Ack,
        )

    def arm(self) -> None:
        self._request(wire.Arm(), wire.Ack)

    def start_triggers(self) -> None:
        self._request(wire.Start(), wire.Ack)

    def stop_triggers(self) -> None:
        self._request(wire.Stop(), wire.Ack)

    def clear_fault(self) -> None:
        self._request(wire.ClearFault(), wire.Ack)

    def get_config(self, key: wire.ConfigKey) -> int:
        reply = self._request(wire.GetConfig(key=key), wire.Config)
        if reply.key != key:
            raise ControllerError(f"asked for config {key!r}, got key {reply.key}")
        return reply.value

    def set_config(self, key: wire.ConfigKey, value: int) -> None:
        self._request(wire.SetConfig(key=key, value=value), wire.Ack)


class SerialLink:
    """A pyserial port as a ByteLink. Opens any pyserial URL (/dev/ttyAMA0, COM5, socket://...).

    Written from pyserial's documentation and tested over socket://; not yet run
    against the board's UART.
    """

    def __init__(self, port: str, *, baudrate: int = 921600, wait_s: float = 0.02) -> None:
        import serial  # pyserial

        self._port = serial.serial_for_url(port, baudrate=baudrate, timeout=wait_s)

    def write(self, data: bytes) -> object:
        return self._port.write(data)

    def read(self, size: int) -> bytes:
        data = self._port.read(1)  # waits up to the port's timeout for the first byte
        if data and size > 1:
            waiting = self._port.in_waiting
            if waiting:
                data += self._port.read(min(size - 1, waiting))
        return data

    def close(self) -> None:
        self._port.close()
