"""GSPro output, using Open Connect v1 (project notes 10.10).

kestrel is the TCP client; GSPro Connect listens on port 921. Messages are JSON
objects written one after another, with nothing in between.

    we send     a shot:      DeviceID, Units, ShotNumber, APIversion, BallData,
                             ShotDataOptions {ContainsBallData: true, ...}
                a heartbeat: the same envelope with IsHeartBeat true and the ready flags
    we receive  {"Code": 200, "Message": ...}                        shot accepted
                {"Code": 201, "Message": ..., "Player": {"Handed", "Club"}}
                {"Code": 5xx, "Message": ...}                        an error

NOT VERIFIED against GSPro. Units and signs are not in GSPro's own description; the
defaults here follow the convention other launch monitor connectors use (mph, rpm,
degrees, HLA positive = right, SpinAxis positive = right). Check with
`kestrel-fake-shot --sink gspro` before trusting them. Club data goes in the same
message as the ball when the shot has it; path and face are taken to have the same
sign as the launch direction, which is as unconfirmed as the rest.
"""

import asyncio
import contextlib
import json
import logging
import math
from collections.abc import Callable
from typing import Any

from kestrel.protocol.messages import MODE_PUTT
from kestrel.protocol.result import MPS_PER_MPH, ClubDelivery, ShotResult

from ..config import GSProConfig
from .base import ClubSelection, ShotSink, SinkError

log = logging.getLogger(__name__)

_BUFFER_LIMIT = 1024 * 1024


def options(*, ball: bool, ready: bool, heartbeat: bool, club: bool = False) -> dict[str, bool]:
    return {
        "ContainsBallData": ball,
        "ContainsClubData": club,
        "LaunchMonitorIsReady": ready,
        "LaunchMonitorBallDetected": ready,
        "IsHeartBeat": heartbeat,
    }


def envelope(cfg: GSProConfig, shot_number: int) -> dict[str, Any]:
    return {
        "DeviceID": cfg.device_id,
        "Units": "Yards",
        "ShotNumber": shot_number,
        "APIversion": "1",
    }


def club_data(club: ClubDelivery, cfg: GSProConfig) -> dict[str, float]:
    """Open Connect club data (mph, degrees). What was not measured is sent as zero."""
    sign = 1.0 if cfg.hla_positive == "left" else -1.0
    speed = 0.0 if club.speed_mps is None else round(club.speed_mps / MPS_PER_MPH, 2)
    face = club.face_deg
    if club.face_estimated and not cfg.estimated_face:
        face = None
    return {
        "Speed": speed,
        "AngleOfAttack": 0.0 if club.attack_deg is None else round(club.attack_deg, 2),
        "FaceToTarget": 0.0 if face is None else round(sign * face, 2),
        "Lie": 0.0,
        "Loft": 0.0,
        "Path": 0.0 if club.path_deg is None else round(sign * club.path_deg, 2),
        "SpeedAtImpact": speed,
        "VerticalFaceImpact": 0.0,
        "HorizontalFaceImpact": 0.0,
        "ClosureRate": 0.0,
    }


def shot_message(result: ShotResult, cfg: GSProConfig, shot_number: int) -> dict[str, Any]:
    """Convert a result to an Open Connect shot (mph, degrees, rpm)."""
    ball = result.ball
    hla = ball.hla_deg if cfg.hla_positive == "left" else -ball.hla_deg
    if result.mode == MODE_PUTT:
        spin, axis = 0.0, 0.0  # a rolling ball: no fallback spin for a putt
    elif ball.spin_rpm is None:
        spin, axis = cfg.fallback_spin_rpm, 0.0
    else:
        spin = ball.total_spin_rpm
        axis = ball.spin_axis_deg if cfg.spin_axis_positive == "left" else -ball.spin_axis_deg
    club = result.club if cfg.club_data and result.mode != MODE_PUTT else None
    return {
        **envelope(cfg, shot_number),
        **({} if club is None else {"ClubData": club_data(club, cfg)}),
        "BallData": {
            "Speed": round(ball.speed_mps / MPS_PER_MPH, 2),
            "SpinAxis": round(axis, 2),
            "TotalSpin": round(spin, 1),
            "BackSpin": round(spin * math.cos(math.radians(axis)), 1),
            "SideSpin": round(spin * math.sin(math.radians(axis)), 1),
            "HLA": round(hla, 2),
            "VLA": round(ball.vla_deg, 2),
        },
        "ShotDataOptions": options(ball=True, ready=True, heartbeat=False, club=club is not None),
    }


def heartbeat_message(cfg: GSProConfig, shot_number: int, ready: bool) -> dict[str, Any]:
    return {
        **envelope(cfg, shot_number),
        "ShotDataOptions": options(ball=False, ready=ready, heartbeat=True),
    }


def split_objects(buffer: str) -> tuple[list[Any], str]:
    """The complete JSON values at the start of `buffer`, and what is left over."""
    decoder = json.JSONDecoder()
    found = []
    position = 0
    while True:
        while position < len(buffer) and buffer[position].isspace():
            position += 1
        if position >= len(buffer):
            return found, ""
        try:
            value, position = decoder.raw_decode(buffer, position)
        except ValueError:
            return found, buffer[position:]  # incomplete so far (or not JSON at all)
        found.append(value)


class GSProSink(ShotSink):
    name = "gspro"

    def __init__(
        self,
        cfg: GSProConfig,
        *,
        on_club: Callable[[ClubSelection], None] | None = None,
        on_response: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self.cfg = cfg
        self.on_club = on_club
        self.on_response = on_response
        self.club: ClubSelection | None = None
        self.handed: str = ""
        self.shot_number = 0
        self._ready = False
        self._writer: asyncio.StreamWriter | None = None
        self._connected = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="gspro-sink")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def wait_connected(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def set_ready(self, ready: bool) -> None:
        self._ready = ready
        if self.connected:
            await self._send(heartbeat_message(self.cfg, self.shot_number, ready))

    async def send_shot(self, result: ShotResult) -> None:
        if not self.connected:
            raise SinkError(
                f"GSPro is not connected at {self.cfg.host}:{self.cfg.port}; "
                "is GSPro Connect (Open API) running?"
            )
        self.shot_number += 1
        message = shot_message(result, self.cfg, self.shot_number)
        await self._send(message)
        log.info("shot %s sent to GSPro: %s", result.shot_id, message["BallData"])

    async def _send(self, message: dict[str, Any]) -> None:
        writer = self._writer
        if writer is None:
            raise SinkError("GSPro is not connected")
        try:
            writer.write(json.dumps(message, separators=(",", ":")).encode())
            await writer.drain()
        except OSError as exc:
            raise SinkError(f"lost the connection to GSPro: {exc}") from exc

    async def _heartbeats(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.heartbeat_s)
            await self._send(heartbeat_message(self.cfg, self.shot_number, self._ready))

    async def _run(self) -> None:
        cfg = self.cfg
        reported_down = False
        while True:
            try:
                # Not wait_for(): on Python 3.11 that drops a cancel which arrives just
                # as the attempt ends, and stop() would then wait for this loop for ever.
                async with asyncio.timeout(cfg.connect_timeout_s):
                    reader, writer = await asyncio.open_connection(cfg.host, cfg.port)
            except (TimeoutError, OSError) as exc:
                if not reported_down:
                    log.warning(
                        "cannot reach GSPro at %s:%d (%s); retrying every %.0f s",
                        cfg.host, cfg.port, exc, cfg.reconnect_s,
                    )  # fmt: skip
                    reported_down = True
                await asyncio.sleep(cfg.reconnect_s)
                continue

            reported_down = False
            self._writer = writer
            self._connected.set()
            log.info("connected to GSPro at %s:%d", cfg.host, cfg.port)
            beat = asyncio.create_task(self._heartbeats())
            try:
                await self._send(heartbeat_message(cfg, self.shot_number, self._ready))
                buffer = ""
                while data := await reader.read(65536):
                    buffer += data.decode("utf-8", errors="replace")
                    values, buffer = split_objects(buffer)
                    for value in values:
                        self._handle(value)
                    if len(buffer) > _BUFFER_LIMIT:
                        raise ValueError("GSPro sent something that is not JSON")
                log.warning("GSPro closed the connection")
            except (OSError, ValueError, SinkError) as exc:
                log.warning("GSPro connection lost: %s", exc)
            finally:
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
                self._connected.clear()
                self._writer = None
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
            await asyncio.sleep(cfg.reconnect_s)

    def _handle(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        code = message.get("Code")
        player = message.get("Player")
        if isinstance(player, dict):
            self.handed = str(player.get("Handed", "") or "")
            club = str(player.get("Club", "") or "")
            if club:
                selection = ClubSelection(name=club, id=club, raw=player)
                if selection != self.club:
                    log.info("GSPro club: %s, player %s", club, self.handed or "?")
                self.club = selection
                self._call(self.on_club, selection)
        elif isinstance(code, int) and code >= 500:
            log.error("GSPro reported error %s: %s", code, message.get("Message"))
        else:
            log.debug("GSPro: %s %s", code, message.get("Message"))
        self._call(self.on_response, message)

    @staticmethod
    def _call(callback: Callable | None, arg: Any) -> None:
        if callback is None:
            return
        try:
            callback(arg)
        except Exception:
            log.exception("error in a sink callback")
