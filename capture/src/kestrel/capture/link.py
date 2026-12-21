"""The capture daemon's connection to the analysis service on the PC (project notes 10.8).

The unit listens and the PC connects, so the PC needs no opening in its firewall. Before
anything else each side proves that it holds the unit's pairing key
(kestrel.protocol.pairing): a unit that takes updates must not take them from anyone on
the network. One PC at a time: a PC that connects and proves itself replaces the one
before (which may be the same PC, restarted, its old connection not yet seen to be
dead). Capture carries on whether or not a PC is connected.
"""

import asyncio
import contextlib
import ipaddress
import logging
import time
from collections.abc import Awaitable, Callable

from kestrel.protocol import framing, messages, pairing
from kestrel.protocol.servers import close_server

from .config import LinkConfig

log = logging.getLogger(__name__)

PAIRING_TIMEOUT_S = 5.0
# A PC with the wrong key tries again every few seconds: its refusals are logged as
# warnings this often at most, and otherwise at debug level.
REFUSAL_LOG_S = 60.0


def _local_only(address: str) -> bool:
    if address == "localhost":
        return True
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def check_link(cfg: LinkConfig) -> None:
    """Raise ValueError for settings that would let anyone on the network in."""
    if not pairing.normalise(cfg.key) and not _local_only(cfg.listen):
        raise ValueError(
            f"[link] listen = {cfg.listen!r} with no pairing key: anyone on the network "
            "could connect and send this unit software. Set [link] key (provision.sh "
            "makes one), or listen on 127.0.0.1."
        )


class PcLink:
    def __init__(
        self,
        cfg: LinkConfig,
        hello: Callable[[], messages.Hello],
        *,
        on_message: Callable[[messages.Message, memoryview], Awaitable[None]],
        on_connect: Callable[[messages.Hello], Awaitable[None]],
    ) -> None:
        check_link(cfg)
        self.cfg = cfg
        self._hello = hello
        self._on_message = on_message
        self._on_connect = on_connect
        self._writer: asyncio.StreamWriter | None = None
        self._session_task: asyncio.Task | None = None
        self._open: set[asyncio.StreamWriter] = set()
        self.peer: messages.Hello | None = None
        self.connections = 0
        self.refused = 0  # connections that did not prove the pairing key
        self._refusals_told: dict[str, float] = {}  # address -> when last logged
        self.port: int | None = None  # the port listened on, once listening
        self.listening = asyncio.Event()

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
        """Listen for the PC and serve it. Runs until cancelled."""
        server = await asyncio.start_server(self._accept, self.cfg.listen, self.cfg.port)
        self.port = server.sockets[0].getsockname()[1]
        log.info(
            "waiting for the PC on %s:%d%s",
            self.cfg.listen,
            self.port,
            "" if pairing.normalise(self.cfg.key) else " (no pairing key: this computer only)",
        )
        self.listening.set()
        try:
            await asyncio.Future()  # until cancelled
        finally:
            self.listening.clear()
            await close_server(server, self._open)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        where = f"{peer[0]}:{peer[1]}" if isinstance(peer, tuple) else str(peer)
        self._open.add(writer)
        try:
            try:
                async with asyncio.timeout(PAIRING_TIMEOUT_S):
                    await pairing.challenge(reader, writer, self.cfg.key)
            except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
                self.refused += 1
                why = str(exc) if isinstance(exc, pairing.PairingError) else "no pairing"
                self._log_refusal(peer[0] if isinstance(peer, tuple) else where, where, why)
                return
            await self._replace_session()
            self._session_task = asyncio.current_task()
            try:
                await self._session(reader, writer)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                log.warning("analysis service disconnected")
            except framing.FramingError as exc:
                log.error("analysis service sent something unreadable: %s", exc)
            finally:
                if self._writer is writer:
                    self._writer = None
                    self.peer = None
                if self._session_task is asyncio.current_task():
                    self._session_task = None
        finally:
            self._open.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    def _log_refusal(self, address: str, where: str, why: str) -> None:
        now = time.monotonic()
        last = self._refusals_told.get(address)
        if last is not None and now - last < REFUSAL_LOG_S:
            log.debug("refused a connection from %s: %s", where, why)
            return
        if len(self._refusals_told) > 256:  # a scan of many addresses: start again
            self._refusals_told.clear()
        self._refusals_told[address] = now
        log.warning("refused a connection from %s: %s (said once a minute at most)", where, why)

    async def _replace_session(self) -> None:
        """End the session with the PC before, if there is one: the newcomer has proved
        itself, and is most likely that PC come back."""
        old = self._session_task
        if old is None or old.done():
            return
        log.info("a PC connected while another was: the newer one takes over")
        old.cancel()
        await asyncio.wait([old])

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
