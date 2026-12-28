"""A control board that is not there: it answers the serial protocol and says all is well.

Used by the replay backend, and by the real cameras on a unit with no board yet.
"""

import threading
from typing import Protocol

from kestrel.protocol import controller as wire


class Train(Protocol):
    """The trigger train the stand-in starts and stops."""

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def state(self) -> tuple[int, int]:
        """(which run this is, how many triggers have fired in it)."""


class StandInBoard:
    """Accepts every command. A ByteLink, as the serial port is."""

    def __init__(self, train: Train, wait_s: float = 0.005) -> None:
        self._train = train
        self._wait_s = wait_s
        self._decoder = wire.PacketDecoder()
        self._pending = bytearray()
        self._arrived = threading.Condition()
        self._closed = False
        self._state = wire.State.IDLE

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
                frame_counter=self._train.state()[1],
            )
        if isinstance(msg, wire.Start):
            self._train.start()
            self._state = wire.State.RUNNING
        elif isinstance(msg, wire.Arm):
            self._state = wire.State.ARMED
        elif isinstance(msg, wire.Stop | wire.ClearFault):
            self._train.stop()
            self._state = wire.State.IDLE
        return wire.Ack(cmd=msg.TYPE, result=wire.Result.OK)

    def _telemetry(self) -> bytes:
        """Exposure reports not sent yet. None, unless there is something to report."""
        return b""
