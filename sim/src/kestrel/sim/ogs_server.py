"""A stand-in for OpenGolfSim's Developer API, for tests and for trying things out
when the real app is not running.

It listens like the app does (TCP, one JSON object per line), records what it
receives, sends `player` events, and answers each shot with a `result`. The carry
in that result is a drag-free estimate, not a ball-flight model.

Two things are copied from the app itself (seen 2026-12-13), not from its
documentation: it reads whatever arrives together as one JSON document, and answers
{"status": 400, "error": "Unable to parse payload"} when that is two messages; and
it repeats a shot it has taken, with the ball speed in mph. The shapes of `player`
and `result` are the app's too. One difference is deliberate: this sends `player`
when a client connects and `result` at once, where the app sends both when the ball
has come to rest, so that tests do not have to wait for a ball to land.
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
                "player": {"name": "Player 1", "id": "fake-player", "clubs": []},
                "currentPosition": [0, 0, 0],
                "club": FakeOpenGolfSim._club(name, club_id, distance_m),
            },
        }

    @staticmethod
    def _club(name: str, club_id: str, distance_m: float = 0.0) -> dict[str, Any]:
        """A club as the app describes one: `name` is its short code."""
        return {
            "fullName": name,
            "name": club_id,
            "id": club_id,
            "distance": distance_m,
            "angle": 0.0,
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
            # Like the app: each read is taken as one message, not split into lines.
            while chunk := await reader.read(65536):
                await self._handle(chunk, writer)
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
            writer.write(b'{"status":400,"error":"Unable to parse payload"}\n')
            await writer.drain()
            await self._notify()
            return
        self.received.append(message)
        if self.on_message is not None:
            self.on_message(message)
        if message.get("type") == "device":
            self.device_status = message.get("status")
        elif message.get("type") == "shot":
            self.shots.append(message)
            for reply in (self._echo(message), self._result_message(message)):
                writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        await self._notify()

    @staticmethod
    def _echo(message: dict[str, Any]) -> dict[str, Any]:
        """The shot as the app repeats it: the same numbers, the ball speed in mph."""
        shot = dict(message.get("shot", {}))
        if message.get("unit", "imperial") == "metric" and "ballSpeed" in shot:
            shot["ballSpeed"] = round(float(shot["ballSpeed"]) / 0.44704, 4)
        return {"type": "shot", "shot": shot}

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
                    "apex": round((speed * math.sin(vla)) ** 2 / (2 * _G), 2),
                    "lateral": round(carry * math.sin(hla), 2),  # negative = left, as sent
                    "carry": round(carry, 2),
                    "total": round(carry, 2),
                    "roll": 0.0,
                },
                "club": self._club(name, club_id),
                "shot": self._echo(message)["shot"] | {"id": len(self.shots)},
                "sessionId": 1,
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
