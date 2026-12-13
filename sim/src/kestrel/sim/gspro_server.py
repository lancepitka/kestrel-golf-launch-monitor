"""A stand-in for GSPro's Open Connect v1 listener, for tests and for trying things
out without a GSPro licence.

It listens like GSPro Connect does (TCP port 921 by default, JSON objects written
back to back), records what it receives, answers each shot with code 200, and sends
code 201 player information when a client connects or the club changes. It does
not fly the ball. Written from the published description of the protocol, not from
GSPro's behaviour.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


class FakeGSPro:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        club: str | None = "DR",
        handed: str = "RH",
        on_message: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.host = host
        self._requested_port = port
        self.club = club
        self.handed = handed
        self.on_message = on_message
        self.received: list[dict[str, Any]] = []
        self.shots: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.ready: bool | None = None
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._changed = asyncio.Condition()

    @property
    def port(self) -> int:
        if self._server is None:
            return self._requested_port
        return self._server.sockets[0].getsockname()[1]

    @property
    def clients(self) -> int:
        return len(self._writers)

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, self.host, self._requested_port)
        self._requested_port = self.port

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()
        self._server = None

    async def wait_for(self, predicate: Callable[[], bool], timeout: float = 5.0) -> None:
        async with self._changed:
            await asyncio.wait_for(self._changed.wait_for(predicate), timeout)

    def _player_message(self) -> dict[str, Any]:
        return {
            "Code": 201,
            "Message": "GSPro Player Information",
            "Player": {"Handed": self.handed, "Club": self.club},
        }

    async def send_player(self, club: str, handed: str | None = None) -> None:
        self.club = club
        self.handed = handed or self.handed
        data = json.dumps(self._player_message()).encode()
        for writer in list(self._writers):
            with contextlib.suppress(OSError):
                writer.write(data)
                await writer.drain()

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        await self._notify()
        decoder = json.JSONDecoder()
        buffer = ""
        try:
            if self.club is not None:
                writer.write(json.dumps(self._player_message()).encode())
                await writer.drain()
            while data := await reader.read(65536):
                buffer += data.decode("utf-8", errors="replace")
                while buffer := buffer.lstrip():
                    try:
                        message, end = decoder.raw_decode(buffer)
                    except ValueError:
                        break  # the rest has not arrived yet
                    buffer = buffer[end:]
                    await self._handle(message, writer)
        except OSError:
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
            await self._notify()

    async def _handle(self, message: Any, writer: asyncio.StreamWriter) -> None:
        if not isinstance(message, dict):
            return
        self.received.append(message)
        if self.on_message is not None:
            self.on_message(message)
        opts = message.get("ShotDataOptions") or {}
        if "LaunchMonitorIsReady" in opts:
            self.ready = bool(opts["LaunchMonitorIsReady"])
        if opts.get("IsHeartBeat"):
            self.heartbeats.append(message)
        elif opts.get("ContainsBallData"):
            missing = [
                key
                for key in ("Speed", "SpinAxis", "TotalSpin", "HLA", "VLA")
                if key not in (message.get("BallData") or {})
            ]
            if missing:
                reply = {"Code": 501, "Message": f"Missing ball data: {', '.join(missing)}"}
            else:
                self.shots.append(message)
                reply = {"Code": 200, "Message": "Ball Data received"}
            writer.write(json.dumps(reply).encode())
            await writer.drain()
        await self._notify()


async def serve_forever(host: str, port: int) -> None:
    """Run the stand-in in the foreground, printing every message it receives."""
    server = FakeGSPro(host, port, on_message=lambda m: print("<-", json.dumps(m), flush=True))
    await server.start()
    print(f"stand-in GSPro listening on {host}:{server.port} (Ctrl+C to stop)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await server.stop()
