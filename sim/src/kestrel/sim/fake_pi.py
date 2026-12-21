"""A stand-in for the capture daemon: sends ready-made shot bundles to the analysis service.

It speaks the real Pi <-> PC protocol (pairing, hello, status, shot), so the service
cannot tell it from the Pi. Like the Pi, it listens and the service connects to it.
Until the capture daemon exists, and afterwards for testing the service on its own,
this is how shots get in.
"""

import asyncio
import contextlib
import logging
from collections.abc import Iterable

from kestrel.protocol import framing, messages, pairing
from kestrel.protocol.bundle import ShotBundle

log = logging.getLogger(__name__)

SOFTWARE_VERSION = "sim-0.1.0"


class FakePi:
    def __init__(
        self,
        *,
        serials: Iterable[str],
        calibration_id: str = "",
        listen: str = "127.0.0.1",
        port: int = 0,
        key: str = "",
    ):
        self.listen = listen
        self.port = port  # the port listened on, once started (0: any free one)
        self.key = key
        self.serials = list(serials)
        self.calibration_id = calibration_id
        self.received: list[messages.Message] = []
        self.refused = 0  # connections that did not prove the pairing key
        self._server: asyncio.Server | None = None
        self._arrived: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            asyncio.Queue()
        )
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._open: set[asyncio.StreamWriter] = set()
        self._task: asyncio.Task | None = None

    async def start(self) -> int:
        """Listen for the service. Returns the port."""
        self._server = await asyncio.start_server(self._accept, self.listen, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._open.add(writer)
        try:
            async with asyncio.timeout(5.0):
                await pairing.challenge(reader, writer, self.key)
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self.refused += 1
            log.info("refused a connection: %s", exc)
            self._open.discard(writer)
            writer.close()
            return
        await self._arrived.put((reader, writer))

    async def connect(self, timeout: float = 10.0) -> messages.Hello:
        """Wait for the service to connect, and exchange hellos. Returns its hello."""
        if self._server is None:
            await self.start()
        async with asyncio.timeout(timeout):
            self._reader, self._writer = await self._arrived.get()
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
        """Hang up and stop listening."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await self._writer.wait_closed()
        if self._server is not None:
            for writer in self._open:
                writer.close()
            self._server.close()
            self._server = None
