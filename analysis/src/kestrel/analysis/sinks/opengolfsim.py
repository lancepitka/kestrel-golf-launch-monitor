"""OpenGolfSim output, using its Developer API.

kestrel is the TCP client; OpenGolfSim listens on port 3111. Each message is one
JSON object on one line.

    we send     {"type": "device", "status": "ready" | "busy"}
                {"type": "shot", "unit": "metric", "shot": {ballSpeed, verticalLaunchAngle,
                 horizontalLaunchAngle, spinSpeed, spinAxis}}
    we receive  {"type": "player", "data": {"club": {"name", "id", "distance"}, ...}}
                {"type": "result", "data": {"result": {carry, height, roll, total, lateral}, ...}}

Docs: https://help.opengolfsim.com/desktop/apis/ . The API takes ball data only, so
club data is not sent. The API is described as early-stage, so incoming messages are
read tolerantly: unknown types and missing fields are ignored.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

from kestrel.protocol.messages import MODE_PUTT
from kestrel.protocol.result import ShotResult

from ..config import OpenGolfSimConfig
from .base import ClubSelection, ShotSink, SinkError

log = logging.getLogger(__name__)

# Ranges OpenGolfSim documents for the shot fields, in degrees.
VLA_RANGE = (0.0, 45.0)
HLA_RANGE = (-45.0, 45.0)
SPIN_AXIS_RANGE = (-45.0, 45.0)

_LINE_LIMIT = 1024 * 1024


def _clamp(name: str, value: float, lo: float, hi: float) -> float:
    if lo <= value <= hi:
        return value
    clamped = min(hi, max(lo, value))
    log.warning(
        "%s %.2f is outside OpenGolfSim's range %s..%s; sending %s", name, value, lo, hi, clamped
    )
    return clamped


def shot_message(result: ShotResult, cfg: OpenGolfSimConfig) -> dict[str, Any]:
    """Convert a result to OpenGolfSim's shot message (metric: m/s, degrees, rpm)."""
    ball = result.ball
    hla = ball.hla_deg if cfg.hla_positive == "left" else -ball.hla_deg
    if result.mode == MODE_PUTT:
        spin, axis = 0.0, 0.0  # a rolling ball: no fallback spin for a putt
    elif ball.spin_rpm is None:
        spin, axis = cfg.fallback_spin_rpm, 0.0
    else:
        spin = ball.total_spin_rpm
        axis = ball.spin_axis_deg if cfg.spin_axis_positive == "left" else -ball.spin_axis_deg
    return {
        "type": "shot",
        "unit": "metric",
        "shot": {
            "ballSpeed": round(ball.speed_mps, 3),
            "verticalLaunchAngle": round(_clamp("launch angle", ball.vla_deg, *VLA_RANGE), 2),
            "horizontalLaunchAngle": round(_clamp("launch direction", hla, *HLA_RANGE), 2),
            "spinSpeed": round(spin, 1),
            "spinAxis": round(_clamp("spin axis", axis, *SPIN_AXIS_RANGE), 2),
        },
    }


def device_message(ready: bool) -> dict[str, Any]:
    return {"type": "device", "status": "ready" if ready else "busy"}


class OpenGolfSimSink(ShotSink):
    name = "opengolfsim"

    def __init__(
        self,
        cfg: OpenGolfSimConfig,
        *,
        on_club: Callable[[ClubSelection], None] | None = None,
        on_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self.cfg = cfg
        self.on_club = on_club
        self.on_result = on_result
        self.club: ClubSelection | None = None
        self._ready: bool | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connected = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="opengolfsim-sink")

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
            await self._send(device_message(ready))

    async def send_shot(self, result: ShotResult) -> None:
        if not self.connected:
            raise SinkError(
                f"OpenGolfSim is not connected at {self.cfg.host}:{self.cfg.port}; "
                "is the app running with the Developer API enabled?"
            )
        message = shot_message(result, self.cfg)
        await self._send(message)
        log.info("shot %s sent to OpenGolfSim: %s", result.shot_id, message["shot"])

    async def _send(self, message: dict[str, Any]) -> None:
        writer = self._writer
        if writer is None:
            raise SinkError("OpenGolfSim is not connected")
        try:
            writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
        except OSError as exc:
            raise SinkError(f"lost the connection to OpenGolfSim: {exc}") from exc

    async def _run(self) -> None:
        cfg = self.cfg
        reported_down = False
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(cfg.host, cfg.port, limit=_LINE_LIMIT),
                    cfg.connect_timeout_s,
                )
            except (TimeoutError, OSError) as exc:
                if not reported_down:
                    log.warning(
                        "cannot reach OpenGolfSim at %s:%d (%s); retrying every %.0f s",
                        cfg.host, cfg.port, exc, cfg.reconnect_s,
                    )  # fmt: skip
                    reported_down = True
                await asyncio.sleep(cfg.reconnect_s)
                continue

            reported_down = False
            self._writer = writer
            self._connected.set()
            log.info("connected to OpenGolfSim at %s:%d", cfg.host, cfg.port)
            try:
                if self._ready is not None:
                    await self._send(device_message(self._ready))
                while line := await reader.readline():
                    self._handle_line(line)
                log.warning("OpenGolfSim closed the connection")
            except (OSError, ValueError, SinkError) as exc:
                log.warning("OpenGolfSim connection lost: %s", exc)
            finally:
                self._connected.clear()
                self._writer = None
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
            await asyncio.sleep(cfg.reconnect_s)

    def _handle_line(self, line: bytes) -> None:
        line = line.strip()
        if not line:
            return
        try:
            message = json.loads(line)
        except ValueError:
            log.debug("ignoring a line from OpenGolfSim that is not JSON: %r", line[:200])
            return
        if not isinstance(message, dict):
            return
        data = message.get("data")
        data = data if isinstance(data, dict) else {}
        kind = message.get("type")
        if kind == "player":
            club = data.get("club")
            if isinstance(club, dict):
                selection = ClubSelection(
                    name=str(club.get("name", "")), id=str(club.get("id", "")), raw=data
                )
                if selection != self.club:
                    log.info("OpenGolfSim club: %s (%s)", selection.name, selection.id)
                self.club = selection
                self._call(self.on_club, selection)
        elif kind == "result":
            log.info("OpenGolfSim result: %s", data.get("result"))
            self._call(self.on_result, data)
        else:
            log.debug("ignoring OpenGolfSim message of type %r", kind)

    @staticmethod
    def _call(callback: Callable | None, arg: Any) -> None:
        if callback is None:
            return
        try:
            callback(arg)
        except Exception:
            log.exception("error in a sink callback")
