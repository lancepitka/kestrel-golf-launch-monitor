"""The replay page (project notes 10.11): what the launch monitor just saw, for the golfer.

A small web server inside the analysis service. It serves one page, which stays open
in a window of its own and changes when a shot arrives: the numbers, and a
slow-motion loop of the impact clip that the Pi sends after each shot.

    GET /            the page (web/index.html: one file, no build step)
    GET /events      Server-Sent Events: the whole state as JSON, sent again whenever
                     anything in it changes
    GET /state       the same state, once
    GET /clip/<id>   a clip's frames: n * width * height bytes of Mono8

The page learns everything from /events, so it never polls, and it finds the service
again by itself after a restart.

The window: the service opens the page in a bare Edge or Chrome window (`--app`). The
browser process that ends up owning that window is not the one that was started, so
the window is not managed from here by process. Instead the page looks after itself:
it is given its place in its address (?window=x,y,width,height) and moves there, and
it closes itself when the service says it is stopping. A window left over from a
service that died reconnects by itself, and is used again and not doubled.

It listens on 127.0.0.1 unless the config says otherwise. There is no login: whoever
can reach the port can watch, and nothing can be changed through it.
"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
from collections import OrderedDict
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from kestrel.protocol import messages
from kestrel.protocol.result import ShotResult

from .config import ViewerConfig

log = logging.getLogger(__name__)

_KEEP_ALIVE_S = 15.0
_REQUEST_TIMEOUT_S = 5.0
_REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed"}


def page_html() -> bytes:
    return resources.files("kestrel.analysis").joinpath("web/index.html").read_bytes()


class Viewer:
    def __init__(self, cfg: ViewerConfig) -> None:
        self.cfg = cfg
        self.ready = False
        self.pi_connected = False
        self.club: dict[str, str] | None = None
        self._shots: OrderedDict[str, dict[str, Any]] = OrderedDict()  # oldest first
        self._clips: dict[str, bytes] = {}
        self._watchers: set[asyncio.Event] = set()
        self._streams: set[asyncio.StreamWriter] = set()  # pages listening on /events
        self.window_pages = 0  # of those, pages in the window this service opens
        self._connections: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None

    # ------------------------------------------------------------------ what the service reports

    def set_ready(self, ready: bool, pi_connected: bool) -> None:
        if (ready, pi_connected) != (self.ready, self.pi_connected):
            self.ready, self.pi_connected = ready, pi_connected
            self._changed()

    def set_club(self, name: str, club_id: str) -> None:
        self.club = {"name": name, "id": club_id}
        self._changed()

    def shot_received(self, shot_id: str, mode: str) -> None:
        self._shot(shot_id).update(mode=mode)
        self._changed()

    def shot_measured(self, result: ShotResult) -> None:
        ball = result.ball
        shot = self._shot(result.shot_id)
        shot.update(
            status="measured" if result.quality.ok else "doubtful",
            mode=result.mode,
            flags=list(result.quality.flags),
            ball={
                "speed_mps": round(ball.speed_mps, 3),
                "vla_deg": round(ball.vla_deg, 2),
                "hla_deg": round(ball.hla_deg, 2),  # positive = left
                "spin_rpm": None if ball.spin_rpm is None else round(ball.total_spin_rpm),
                # positive = curves left
                "spin_axis_deg": None if ball.spin_rpm is None else round(ball.spin_axis_deg, 1),
            },
        )
        if result.club is not None:
            club = result.club

            def rounded(value: float | None, digits: int) -> float | None:
                return None if value is None else round(value, digits)

            shot["club_data"] = {
                "speed_mps": rounded(club.speed_mps, 3),
                "path_deg": rounded(club.path_deg, 2),  # positive = to the left
                "attack_deg": rounded(club.attack_deg, 1),  # positive = upward
                "face_deg": rounded(club.face_deg, 1),  # positive = pointing left
                "face_estimated": club.face_estimated,
                "smash": None if not club.speed_mps else round(ball.speed_mps / club.speed_mps, 2),
            }
        self._changed()

    def shot_rejected(self, shot_id: str, reason: str) -> None:
        self._shot(shot_id).update(status="rejected", reason=reason)
        self._changed()

    def flight(self, result: dict[str, Any]) -> None:
        """What the golf simulator made of the last shot it was sent (metres)."""
        for shot in reversed(self._shots.values()):
            if shot["status"] == "measured" and "flight" not in shot:
                shot["flight"] = {
                    key: round(float(result[name]), 1)
                    for key, name in (
                        ("carry_m", "carry"),
                        ("total_m", "total"),
                        ("apex_m", "apex"),
                        ("lateral_m", "lateral"),  # negative = left, as OpenGolfSim reports it
                    )
                    if isinstance(result.get(name), int | float)
                }
                self._changed()
                return

    def clip(self, message: messages.Replay, payload: bytes) -> None:
        size = message.n_frames * message.width * message.height
        if size <= 0 or len(payload) != size:
            log.warning(
                "replay clip of %s ignored: %d bytes for %d frames of %d x %d",
                message.shot_id, len(payload), message.n_frames, message.width, message.height,
            )  # fmt: skip
            return
        self._clips[message.shot_id] = bytes(payload)
        self._shot(message.shot_id)["clip"] = {
            "width": message.width,
            "height": message.height,
            "frames": message.n_frames,
            "fps": round(message.fps, 2),  # frames of the clip per second of what happened
            "impact": message.impact,
            "camera": message.camera,
        }
        self._changed()

    # ------------------------------------------------------------------ state

    def _shot(self, shot_id: str) -> dict[str, Any]:
        shot = self._shots.get(shot_id)
        if shot is None:
            shot = self._shots[shot_id] = {
                "id": shot_id,
                "at": datetime.now().strftime("%H:%M:%S"),
                "status": "measuring",
                "mode": "",
            }
            while len(self._shots) > max(1, self.cfg.keep_shots):
                old, _ = self._shots.popitem(last=False)
                self._clips.pop(old, None)
        return shot

    def state(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "pi_connected": self.pi_connected,
            "club": self.club,
            "units": self.cfg.units,
            "playback_fps": self.cfg.playback_fps,
            "shots": list(reversed(self._shots.values())),  # newest first
        }

    def _changed(self) -> None:
        for watcher in self._watchers:
            watcher.set()

    # ------------------------------------------------------------------ the web server

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("the viewer has not been started")
        return self._server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.cfg.host in ("0.0.0.0", "::", "") else self.cfg.host
        return f"http://{host}:{self.port}/"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, self.cfg.host, self.cfg.port)
        log.info("replay page at %s", self.url)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._streams):  # the service's own window closes itself on this
            with contextlib.suppress(ConnectionError, OSError):
                writer.write(b"event: closing\ndata: {}\n\n")
                await writer.drain()
        for writer in list(self._connections):
            writer.close()
        self._changed()  # wakes the event streams, which then find their connection closed
        await self._server.wait_closed()
        self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._connections.add(writer)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _REQUEST_TIMEOUT_S)
            words = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            if len(words) != 3:
                await self._respond(writer, 400, "text/plain", b"bad request\n")
            elif words[0] != "GET":
                await self._respond(writer, 405, "text/plain", b"GET only\n")
            else:
                target = urlsplit(words[1])
                await self._get(target.path, parse_qs(target.query), writer)
        except (
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            ConnectionError,
            OSError,
        ):
            pass  # the browser went away, or it was not a browser
        finally:
            self._connections.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    async def _get(self, path: str, query: dict, writer: asyncio.StreamWriter) -> None:
        if path == "/":
            await self._respond(writer, 200, "text/html; charset=utf-8", page_html())
        elif path == "/state":
            await self._respond(writer, 200, "application/json", self._json())
        elif path == "/events":
            await self._events(writer, own_window="window" in query)
        elif path.startswith("/clip/"):
            clip = self._clips.get(unquote(path[len("/clip/") :]))
            if clip is None:
                await self._respond(writer, 404, "text/plain", b"no such clip\n")
            else:
                await self._respond(writer, 200, "application/octet-stream", clip)
        else:
            await self._respond(writer, 404, "text/plain", b"not found\n")

    def _json(self) -> bytes:
        return json.dumps(self.state(), separators=(",", ":")).encode()

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes
    ) -> None:
        writer.write(
            (
                f"HTTP/1.1 {status} {_REASONS[status]}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Cache-Control: no-store\r\n"
                "X-Content-Type-Options: nosniff\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            + body
        )
        await writer.drain()

    async def _events(self, writer: asyncio.StreamWriter, own_window: bool = False) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Cache-Control: no-store\r\n"
            b"X-Content-Type-Options: nosniff\r\n"
            b"Connection: keep-alive\r\n\r\n"
        )
        changed = asyncio.Event()
        changed.set()  # the state as it is now, straight away
        self._watchers.add(changed)
        self._streams.add(writer)
        self.window_pages += int(own_window)
        try:
            while self._server is not None and not writer.is_closing():
                try:
                    await asyncio.wait_for(changed.wait(), _KEEP_ALIVE_S)
                except TimeoutError:
                    writer.write(b": still here\n\n")  # also how a closed browser is noticed
                else:
                    changed.clear()
                    writer.write(b"event: state\ndata: " + self._json() + b"\n\n")
                await writer.drain()
        finally:
            self._watchers.discard(changed)
            self._streams.discard(writer)
            self.window_pages -= int(own_window)

    async def ensure_window(self) -> bool:
        """Open the replay window, unless one from last time finds its way back first.

        A page whose service went away keeps trying to reconnect every few seconds, so
        a window that is still open shows up here within `reuse_wait_s`.
        """
        waited = 0.0
        while waited < self.cfg.reuse_wait_s:
            if self.window_pages > 0:
                log.info("the replay window from last time is still open; using it")
                return True
            await asyncio.sleep(0.1)
            waited += 0.1
        return open_window(self.cfg, self.url)


# ---------------------------------------------------------------------- the window


def find_browser(configured: str = "") -> str | None:
    """A Chromium browser that can show the page in a window of its own: Edge or Chrome."""
    if configured:
        return configured if Path(configured).is_file() else shutil.which(configured)
    for folder in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        for tail in (
            "Microsoft/Edge/Application/msedge.exe",
            "Google/Chrome/Application/chrome.exe",
        ):
            path = Path(os.environ.get(folder, "")) / tail
            if os.environ.get(folder) and path.is_file():
                return str(path)
    for name in ("msedge", "microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
        if found := shutil.which(name):
            return found
    return None


def _profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return (Path(base) if base else Path.home() / ".cache") / "kestrel" / "replay-window"


def window_command(cfg: ViewerConfig, url: str, browser: str) -> list[str]:
    """The command that opens the page in a bare window at the configured place.

    The browser gets a profile of its own, so that the golfer's own browser, with its
    tabs and logins, has nothing to do with this window. The place is given twice: to
    the browser, and in the page's address for the page to move itself there, because
    a browser that is already running with this profile ignores the first.
    """
    x, y, width, height = cfg.window
    return [
        browser,
        f"--app={url}?window={x},{y},{width},{height}",
        f"--user-data-dir={_profile_dir()}",
        f"--window-position={x},{y}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


def open_window(cfg: ViewerConfig, url: str) -> bool:
    """Open the replay page in its own window. False if no suitable browser was started."""
    browser = find_browser(cfg.browser)
    if browser is None:
        log.warning("no Edge or Chrome found for the replay window; open %s in a browser", url)
        return False
    try:
        subprocess.Popen(
            window_command(cfg, url, browser),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        log.warning("could not open the replay window (%s); open %s in a browser", exc, url)
        return False
    return True
