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
can reach the port can watch, and nothing can be changed through the replay page.

The same server carries the Setup page (setup.py), if the service has one:

    GET  /setup               the page (web/setup.html)
    GET  /setup/events        its state, as above
    GET  /setup/state
    GET  /setup/frame/N.jpg   camera N's newest still, with what was found drawn on it;
                              ?zoom=x,y shows the sensor at full size around that point
    GET  /setup/whoami        may this browser change things?
    POST /setup/do/<request>  a JSON object of arguments; see SetupTool.do

The Setup page does change things: it stops shots being taken while it is used, and
it can replace the calibration. So a POST is only taken from this PC, unless
`setup.remote` is set, and only from the page itself: it must carry a header that a
form on some other web site cannot send, and name this server by an address or a host
name this PC knows as its own.
"""

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import shutil
import socket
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
from kestrel.protocol.servers import close_server

from .config import ViewerConfig

log = logging.getLogger(__name__)

_KEEP_ALIVE_S = 15.0
_CLOSED_GRACE_S = 2.0  # a page that is only being reloaded is back within this
_REQUEST_TIMEOUT_S = 5.0
_REASONS = {
    200: "OK",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
}
_MAX_BODY = 64 * 1024
SETUP_HEADER = "x-kestrel"  # a POST must carry this, with the value "setup"


def page_html(name: str = "index.html") -> bytes:
    return resources.files("kestrel.analysis").joinpath(f"web/{name}").read_bytes()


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
        self.replay_pages = 0  # replay pages listening: that window, and any other tab
        # Called when the last replay page has been closed and none has come back.
        self.on_replay_closed = None
        self._closed_timer: asyncio.TimerHandle | None = None
        self._stopping = False
        self._connections: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self.setup = None  # the service's SetupTool, if it has one
        self._setup_watchers: set[asyncio.Event] = set()
        self._setup_active = False

    def attach_setup(self, setup) -> None:
        self.setup = setup
        setup.on_change = self._setup_changed

    def _setup_changed(self) -> None:
        for watcher in self._setup_watchers:
            watcher.set()
        active = bool(self.setup.active)
        if active != self._setup_active:  # the replay page says when setup mode is on
            self._setup_active = active
            self._changed()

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
            # None: there is no Setup page. True: setup mode is on and no shots are taken.
            "setup": None if self.setup is None else bool(self.setup.active),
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
        self._stopping = False
        self._server = await asyncio.start_server(self._serve, self.cfg.host, self.cfg.port)
        log.info("replay page at %s", self.url)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._stopping = True  # pages that go now are not somebody closing the window
        self._replay_page_opened()
        self._server.close()
        for writer in list(self._streams):  # the service's own window closes itself on this
            with contextlib.suppress(ConnectionError, OSError):
                writer.write(b"event: closing\ndata: {}\n\n")
                await writer.drain()
        await close_server(self._server, self._connections)
        self._server = None
        self._changed()  # wakes the event streams, which then find their connection closed
        for watcher in self._setup_watchers:
            watcher.set()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._connections.add(writer)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _REQUEST_TIMEOUT_S)
            first, *lines = head.decode("latin-1").split("\r\n")
            words = first.split(" ")
            if len(words) != 3:
                await self._respond(writer, 400, "text/plain", b"bad request\n")
                return
            target = urlsplit(words[1])
            if words[0] == "GET":
                await self._get(target.path, parse_qs(target.query), writer, reader)
            elif words[0] == "POST" and target.path.startswith("/setup/do/"):
                headers = {}
                for line in lines:
                    name, colon, value = line.partition(":")
                    if colon:
                        headers[name.strip().lower()] = value.strip()
                await self._post(target.path[len("/setup/do/") :], headers, reader, writer)
            else:
                await self._respond(writer, 405, "text/plain", b"not allowed\n")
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

    async def _get(
        self,
        path: str,
        query: dict,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        if path == "/":
            await self._respond(writer, 200, "text/html; charset=utf-8", page_html())
        elif path == "/state":
            await self._respond(writer, 200, "application/json", self._json())
        elif path == "/events":
            self.replay_pages += 1
            self._replay_page_opened()
            try:
                await self._events(writer, own_window="window" in query, reader=reader)
            finally:
                self.replay_pages -= 1
                self._replay_page_closed()
        elif path.startswith("/clip/"):
            clip = self._clips.get(unquote(path[len("/clip/") :]))
            if clip is None:
                await self._respond(writer, 404, "text/plain", b"no such clip\n")
            else:
                await self._respond(writer, 200, "application/octet-stream", clip)
        elif path == "/setup" or path.startswith("/setup/"):
            await self._get_setup(path, query, writer)
        else:
            await self._respond(writer, 404, "text/plain", b"not found\n")

    def _json(self) -> bytes:
        return json.dumps(self.state(), separators=(",", ":")).encode()

    # ------------------------------------------------------------------ the Setup page

    def _setup_json(self) -> bytes:
        return json.dumps(self.setup.state(), separators=(",", ":")).encode()

    async def _get_setup(self, path: str, query: dict, writer: asyncio.StreamWriter) -> None:
        setup = self.setup
        if setup is None:
            await self._respond(writer, 404, "text/plain", b"the Setup page is turned off\n")
        elif path == "/setup":
            await self._respond(writer, 200, "text/html; charset=utf-8", page_html("setup.html"))
        elif path == "/setup/state":
            await self._respond(writer, 200, "application/json", self._setup_json())
        elif path == "/setup/whoami":
            allowed = self._is_local(writer) or setup.setup.remote
            body = json.dumps({"writable": allowed}).encode()
            await self._respond(writer, 200, "application/json", body)
        elif path == "/setup/events":
            setup.pages += 1
            try:
                await self._events(writer, watchers=self._setup_watchers, body=self._setup_json)
            finally:
                setup.pages -= 1
        elif path.startswith("/setup/frame/") and path.endswith(".jpg"):
            name = path[len("/setup/frame/") : -len(".jpg")]
            zoom = None
            with contextlib.suppress(ValueError, LookupError):
                x, y = query["zoom"][0].split(",")
                zoom = (float(x), float(y))
            data = None
            if name in ("0", "1"):
                data = await asyncio.to_thread(setup.jpeg, int(name), zoom)
            if data is None:
                await self._respond(writer, 404, "text/plain", b"no picture\n")
            else:
                await self._respond(writer, 200, "image/jpeg", data)
        else:
            await self._respond(writer, 404, "text/plain", b"not found\n")

    @staticmethod
    def _is_local(writer: asyncio.StreamWriter) -> bool:
        peer = writer.get_extra_info("peername")
        try:
            address = ipaddress.ip_address(peer[0])
        except (TypeError, ValueError, IndexError):
            return False
        mapped = getattr(address, "ipv4_mapped", None)
        return (mapped or address).is_loopback

    def _refusal(self, headers: dict[str, str], writer: asyncio.StreamWriter) -> str:
        """Why a POST is not taken; "" if it is."""
        setup = self.setup.setup
        if not self._is_local(writer) and not setup.remote:
            return "changes are taken from the PC that runs kestrel only (setup.remote is off)"
        if headers.get(SETUP_HEADER) != "setup":
            return "not sent by the Setup page"
        host = headers.get("host", "")
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 or host.startswith("[") else host
        name = name.strip("[]").lower()
        known = {"localhost", socket.gethostname().lower(), *(h.lower() for h in setup.hostnames)}
        if name not in known:
            try:
                ipaddress.ip_address(name)
            except ValueError:
                return f"this server is not known as '{name}' (see setup.hostnames)"
        origin = headers.get("origin")
        if origin and urlsplit(origin).netloc.lower() != host.lower():
            return "sent from another web site"
        return ""

    async def _post(
        self,
        action: str,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        from .setup import SetupRefused

        def answer(value: dict) -> bytes:
            return json.dumps(value).encode()

        if self.setup is None:
            await self._respond(writer, 404, "text/plain", b"the Setup page is turned off\n")
            return
        refusal = self._refusal(headers, writer)
        if refusal:
            log.warning("setup request '%s' refused: %s", action, refusal)
            await self._respond(writer, 403, "application/json", answer({"error": refusal}))
            return
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            length = -1
        if not 0 <= length <= _MAX_BODY:
            await self._respond(writer, 413, "application/json", answer({"error": "too long"}))
            return
        try:
            raw = await asyncio.wait_for(reader.readexactly(length), _REQUEST_TIMEOUT_S)
            args = json.loads(raw) if raw else {}
            if not isinstance(args, dict):
                raise ValueError("not an object")
        except ValueError:
            await self._respond(writer, 400, "application/json", answer({"error": "bad JSON"}))
            return
        try:
            result = await self.setup.do(unquote(action), args)
        except SetupRefused as exc:
            await self._respond(writer, 409, "application/json", answer({"error": str(exc)}))
            return
        await self._respond(writer, 200, "application/json", answer(result))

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

    def _replay_page_opened(self) -> None:
        if self._closed_timer is not None:
            self._closed_timer.cancel()
            self._closed_timer = None

    def _replay_page_closed(self) -> None:
        """A replay page's stream has ended. If it was the last one, and none is back
        shortly (a reloaded page is), the replay window has been closed: say so."""
        if self.replay_pages > 0 or self._stopping or self.on_replay_closed is None:
            return
        self._replay_page_opened()  # one timer at a time
        loop = asyncio.get_running_loop()
        self._closed_timer = loop.call_later(_CLOSED_GRACE_S, self._replay_still_closed)

    def _replay_still_closed(self) -> None:
        self._closed_timer = None
        if self.replay_pages == 0 and not self._stopping and self.on_replay_closed is not None:
            self.on_replay_closed()

    async def _events(
        self,
        writer: asyncio.StreamWriter,
        own_window: bool = False,
        *,
        watchers=None,
        body=None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """Send the state now and at every change, until the page goes.

        With `reader`, a page that is closed is noticed at once. A page sends nothing
        more on this connection, so the end of what it sends is the page going.
        Without it, that is noticed at the next keep-alive.
        """
        watchers = self._watchers if watchers is None else watchers
        body = body or self._json
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Cache-Control: no-store\r\n"
            b"X-Content-Type-Options: nosniff\r\n"
            b"Connection: keep-alive\r\n\r\n"
        )
        changed = asyncio.Event()
        changed.set()  # the state as it is now, straight away
        left = False

        async def watch() -> None:
            nonlocal left
            with contextlib.suppress(ConnectionError, OSError):
                while await reader.read(1024):
                    pass
            left = True
            changed.set()

        watching = asyncio.create_task(watch()) if reader is not None else None
        watchers.add(changed)
        self._streams.add(writer)
        self.window_pages += int(own_window)
        try:
            while self._server is not None and not writer.is_closing() and not left:
                try:
                    await asyncio.wait_for(changed.wait(), _KEEP_ALIVE_S)
                except TimeoutError:
                    writer.write(b": still here\n\n")  # also how a closed browser is noticed
                else:
                    changed.clear()
                    if left:
                        break
                    writer.write(b"event: state\ndata: " + body() + b"\n\n")
                await writer.drain()
        finally:
            if watching is not None:
                watching.cancel()
            watchers.discard(changed)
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
