"""A stand-in for OpenGolfSim's Developer API, for tests and for trying things out
when the real app is not running.

It listens like the app does (TCP, one JSON object per line), records what it
receives, sends `player` events, and answers each shot with a `result`. The carry
in that result is a drag-free estimate, not a ball-flight model.
"""

import asyncio
import contextlib
import json
import logging
import math
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

_G = 9.81


class FakeOpenGolfSim:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        club: tuple[str, str] | None = ("Driver", "DR"),
        on_message: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.host = host
        self._requested_port = port
        self.club = club  # sent as a player event when a client connects
        self.on_message = on_message
        self.received: list[dict[str, Any]] = []
        self.shots: list[dict[str, Any]] = []
        self.device_status: str | None = None
        self.bad_lines = 0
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
        self._requested_port = self.port  # keep the same port across a restart

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()
        self._server = None

    async def wait_for(self, predicate: Callable[[], bool], timeout: float = 5.0) -> None:
        """Wait until `predicate()` is true. Raises TimeoutError if it never is."""
        async with self._changed:
            await asyncio.wait_for(self._changed.wait_for(predicate), timeout)

    async def send_player(self, name: str, club_id: str, distance_m: float = 0.0) -> None:
        self.club = (name, club_id)
        await self._broadcast(self._player_message(name, club_id, distance_m))

    @staticmethod
    def _player_message(name: str, club_id: str, distance_m: float = 0.0) -> dict[str, Any]:
        return {
            "type": "player",
            "data": {
                "playerId": 1,
                "currentPosition": {"x": 0.0, "y": 0.0, "z": 0.0},
                "club": {"name": name, "id": club_id, "distance": distance_m},
            },
        }

    async def _broadcast(self, message: dict[str, Any]) -> None:
        line = json.dumps(message).encode() + b"\n"
        for writer in list(self._writers):
            with contextlib.suppress(OSError):
                writer.write(line)
                await writer.drain()

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        await self._notify()
        try:
            if self.club is not None:
                writer.write(json.dumps(self._player_message(*self.club)).encode() + b"\n")
                await writer.drain()
            while line := await reader.readline():
                await self._handle(line, writer)
        except OSError:
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
            await self._notify()

    async def _handle(self, line: bytes, writer: asyncio.StreamWriter) -> None:
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("not an object")
        except ValueError:
            self.bad_lines += 1
            await self._notify()
            return
        self.received.append(message)
        if self.on_message is not None:
            self.on_message(message)
        if message.get("type") == "device":
            self.device_status = message.get("status")
        elif message.get("type") == "shot":
            self.shots.append(message)
            writer.write(json.dumps(self._result_message(message)).encode() + b"\n")
            await writer.drain()
        await self._notify()

    def _result_message(self, message: dict[str, Any]) -> dict[str, Any]:
        shot = message.get("shot", {})
        speed = float(shot.get("ballSpeed", 0.0))
        if message.get("unit", "imperial") != "metric":
            speed *= 0.44704
        vla = math.radians(float(shot.get("verticalLaunchAngle", 0.0)))
        hla = math.radians(float(shot.get("horizontalLaunchAngle", 0.0)))
        carry = speed**2 * math.sin(2 * vla) / _G
        name, club_id = self.club or ("", "")
        return {
            "type": "result",
            "data": {
                "result": {
                    "carry": round(carry, 2),
                    "height": round((speed * math.sin(vla)) ** 2 / (2 * _G), 2),
                    "roll": 0.0,
                    "total": round(carry, 2),
                    "lateral": round(carry * math.sin(hla), 2),
                },
                "club": {"name": name, "id": club_id, "distance": 0.0},
                "shot": shot,
                "sessionId": "fake",
            },
        }


async def serve_forever(host: str, port: int) -> None:
    """Run the fake server in the foreground, printing every message it receives."""
    server = FakeOpenGolfSim(
        host, port, on_message=lambda m: print("<-", json.dumps(m), flush=True)
    )
    await server.start()
    print(f"fake OpenGolfSim listening on {host}:{server.port} (Ctrl+C to stop)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await server.stop()
