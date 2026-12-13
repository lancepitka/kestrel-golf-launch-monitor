"""A stand-in for the capture daemon: sends ready-made shot bundles to the analysis service.

It speaks the real Pi <-> PC protocol (hello, status, shot), so the service cannot
tell it from the Pi. Until the capture daemon exists, and afterwards for testing the
service on its own, this is how shots get in.
"""

import asyncio
import logging
from collections.abc import Iterable

from kestrel.protocol import framing, messages
from kestrel.protocol.bundle import ShotBundle

log = logging.getLogger(__name__)

SOFTWARE_VERSION = "sim-0.1.0"


class FakePi:
    def __init__(self, host: str, port: int, *, serials: Iterable[str], calibration_id: str = ""):
        self.host = host
        self.port = port
        self.serials = list(serials)
        self.calibration_id = calibration_id
        self.received: list[messages.Message] = []
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None

    async def connect(self) -> messages.Hello:
        """Connect and exchange hellos. Returns the service's hello."""
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        framing.write_frame(
            self._writer,
            messages.Hello(
                software_version=SOFTWARE_VERSION,
                camera_serials=self.serials,
                calibration_id=self.calibration_id,
            ),
        )
        await self._writer.drain()
        hello, _ = await framing.read_frame(self._reader)
        if not isinstance(hello, messages.Hello):
            raise framing.FramingError(f"expected hello, got {type(hello).__name__}")
        self._task = asyncio.create_task(self._listen(), name="fake-pi-listen")
        return hello

    async def _listen(self) -> None:
        try:
            while True:
                message, _ = await framing.read_frame(self._reader)
                self.received.append(message)
                log.info("from the service: %s", message)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    async def send_status(self, *, ready: bool, ball_detected: bool = True, mode: str = "") -> None:
        framing.write_frame(
            self._writer,
            messages.Status(
                ready=ready,
                ball_detected=ball_detected,
                fps=488.0,
                mode=mode or messages.MODE_DOUBLE,
            ),
        )
        await self._writer.drain()

    async def send_shot(self, bundle: ShotBundle) -> None:
        """Send one shot the way the daemon will: busy, the bundle, then ready again."""
        await self.send_status(ready=False, mode=bundle.shot.mode)
        framing.write_frame(self._writer, bundle.shot, bundle.payload)
        await self._writer.drain()
        await self.send_status(ready=True, mode=bundle.shot.mode)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except ConnectionError:
                pass
