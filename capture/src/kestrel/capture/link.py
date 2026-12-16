"""The capture daemon's connection to the analysis service on the PC (project notes 10.8).

The Pi is the client. If the service is not there, or goes away, this keeps trying
in the background; capture carries on meanwhile.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

from kestrel.protocol import framing, messages

from .config import LinkConfig

log = logging.getLogger(__name__)


class PcLink:
    def __init__(
        self,
        cfg: LinkConfig,
        hello: Callable[[], messages.Hello],
        *,
        on_message: Callable[[messages.Message, memoryview], Awaitable[None]],
        on_connect: Callable[[messages.Hello], Awaitable[None]],
    ) -> None:
        self.cfg = cfg
        self._hello = hello
        self._on_message = on_message
        self._on_connect = on_connect
        self._writer: asyncio.StreamWriter | None = None
        self.peer: messages.Hello | None = None
        self.connections = 0

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def send(self, message: messages.Message, payload: bytes | memoryview = b"") -> bool:
        """Send one message. False if there is no connection to send it on."""
        writer = self._writer
        if writer is None:
            return False
        try:
            framing.write_frame(writer, message, payload)
            await writer.drain()
        except (ConnectionError, OSError) as exc:
            log.warning("lost the analysis service while sending: %s", exc)
            return False
        return True

    async def run(self) -> None:
        """Connect, serve, reconnect. Runs until cancelled."""
        told = False
        while True:
            try:
                reader, writer = await asyncio.open_connection(self.cfg.host, self.cfg.port)
            except OSError as exc:
                if not told:
                    log.warning(
                        "analysis service not reachable at %s:%d (%s); retrying every %.0f s",
                        self.cfg.host,
                        self.cfg.port,
                        exc,
                        self.cfg.reconnect_s,
                    )
                    told = True
                await asyncio.sleep(self.cfg.reconnect_s)
                continue
            told = False
            try:
                await self._session(reader, writer)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                log.warning("analysis service disconnected")
            except framing.FramingError as exc:
                log.error("analysis service sent something unreadable: %s", exc)
            finally:
                self._writer = None
                self.peer = None
                writer.close()
                with contextlib.suppress(ConnectionError, OSError):
                    await writer.wait_closed()
            await asyncio.sleep(self.cfg.reconnect_s)

    async def _session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        framing.write_frame(writer, self._hello())
        await writer.drain()
        # Not wait_for(): on Python 3.11 that can drop the cancel that stops this link.
        async with asyncio.timeout(5.0):
            peer, _ = await framing.read_frame(reader)
        if not isinstance(peer, messages.Hello):
            raise framing.FramingError(f"expected hello, got {type(peer).__name__}")
        self.peer = peer
        self._writer = writer
        self.connections += 1
        log.info(
            "connected to the analysis service %s (calibration '%s')",
            peer.software_version,
            peer.calibration_id,
        )
        await self._on_connect(peer)
        while True:
            message, payload = await framing.read_frame(reader)
            await self._on_message(message, payload)
