"""The Setup page's workings (project notes 10.11a): live view, guided calibration,
ball check and health, for the person setting the unit up.

The capture daemon on the Pi is put into setup mode, where it sends a still of the
full sensor from each camera a few times a second. Everything that looks at those
pictures happens here:

    live     the two pictures, with how sharp they are at the ball's spot, how bright and
             how evenly lit. With no calibration, guides for aiming the cameras.
    views    the calibration board held up: is it found, has it been seen there before,
             is it still. Each view taken goes into a session folder in the format
             `kestrel-calibrate` reads.
    room     the board flat on the mat, for the room frame
    check    the empty mat, then balls on it: where the calibration says they are, and
             the best spot on the mat for the ball (placement.py)

then the solve (kestrel.calibration), and installing the result on this PC and on
the Pi. A session folder is kept, so a calibration can always be solved again later
from the command line.

One `SetupTool` belongs to the analysis service. The web server (viewer.py) shows its
`state()` and calls its `do()`. Work on pictures runs in threads; everything else in
the service's event loop.
"""

import asyncio
import contextlib
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from kestrel.calibration import calibrate as calibrate_module
from kestrel.calibration import config as calibration_config
from kestrel.calibration.board import BoardFinder, BoardView
from kestrel.calibration.model import StereoRig
from kestrel.calibration.session import CameraInfo, Session, SessionInfo, write_image
from kestrel.calibration.solve import CalibrationFailed, nominal_matrix
from kestrel.protocol import calibfile, messages

from . import ballcheck, placement
from .config import AnalysisConfig, SetupConfig
from .update import UpdateRefused

log = logging.getLogger(__name__)

STEPS = ("live", "views", "room", "check")
ACTIONS = (
    "start", "stop", "step", "auto", "new_session", "take_view", "undo_view", "take_room",
    "solve", "install", "push", "take_mat", "measure", "set_origin",
    "focus", "guides", "swap_guides",
    "update_unit", "check_app", "update_app",
)  # fmt: skip

# Overlay colours, blue-green-red.
_GOOD = (120, 220, 70)
_WAIT = (60, 170, 240)
_BAD = (90, 100, 235)
_LINE = (200, 200, 60)
_DIM = (150, 140, 120)
_FOCUS = (230, 166, 90)
_AREA = (200, 120, 190)


class SetupRefused(Exception):
    """A request from the page that cannot be carried out. The text is shown on the page."""


@dataclass(eq=False)
class CameraLook:
    """One camera's picture from a still, and what was found in it."""

    serial: str
    image: np.ndarray | None  # the full sensor, Mono8
    stats: dict[str, Any] = field(default_factory=dict)
    thumb: np.ndarray | None = None  # much reduced, to notice that the scene has changed
    board: BoardView | None = None  # None: not looked for
    tilt_deg: float | None = None  # the board's tilt away from facing the camera
    # Which way it leans, in the picture: 0 right, 1 down, 2 left, 3 up.
    tilt_way: int | None = None
    focus: tuple[int, int, int, int] | None = None  # x, y, w, h: where sharpness is measured
    aim: placement.Aim | None = None  # the board on the ball's spot, against the design


@dataclass(eq=False)
class Look:
    sequence: int
    step: str
    cameras: list[CameraLook]
    rig: StereoRig | None = None  # what is drawn on the pictures: the calibration, or
    design: bool = False  # the unit as designed, for aiming
    left: int | None = None  # which camera the board shows to be left of the target line
    at: float = field(default_factory=time.monotonic)

    @property
    def serials(self) -> list[str]:
        return [camera.serial for camera in self.cameras]


@dataclass(eq=False)
class View:
    """One view of the board that went into the session. Lists are per session camera."""

    number: int
    corners: list[int]
    tilt_deg: list[float | None]
    tilt_way: list[int | None]
    pixels: list[tuple[np.ndarray, np.ndarray]]  # (corner ids, where they were)

    def swap(self) -> None:
        for values in (self.corners, self.tilt_deg, self.tilt_way, self.pixels):
            values.reverse()


THUMB_SCALE = 8


def thumbnail(image: np.ndarray) -> np.ndarray:
    height, width = image.shape
    size = (max(1, width // THUMB_SCALE), max(1, height // THUMB_SCALE))
    return cv2.resize(image, size, interpolation=cv2.INTER_AREA).astype(np.int16)


def focus_box(
    point: tuple[float, float], size: int, image_size: tuple[int, int]
) -> tuple[int, int, int, int]:
    """The square round a point where sharpness is measured: x, y, w, h, inside the picture."""
    w, h = min(size, image_size[0]), min(size, image_size[1])
    x = int(np.clip(round(point[0] - w / 2), 0, image_size[0] - w))
    y = int(np.clip(round(point[1] - h / 2), 0, image_size[1] - h))
    return x, y, w, h


def sharpness_of(patch: np.ndarray, before: np.ndarray) -> float:
    """Edge strength against brightness: goes up as the lens comes into focus, and hardly
    changes with the exposure. Only its changes mean anything. At the sensor's full size:
    the last of the focusing shows in the finest detail.

    BEFORE is the same part of the still before. The edges of the two are multiplied, so
    that only what is in both counts. In one picture alone the sensor's noise is edges
    too: on the first real pictures, far out of focus, it was over 80 % of the number.
    If the picture moves between the two
    the number drops, and comes back once it is still.
    """
    total = 0.0
    for dx, dy in ((1, 0), (0, 1)):
        now = cv2.Sobel(patch, cv2.CV_32F, dx, dy, ksize=3)
        then = cv2.Sobel(before, cv2.CV_32F, dx, dy, ksize=3)
        total += float(np.mean(now * then))
    level = (float(patch.mean()) + 4.0) * (float(before.mean()) + 4.0)
    return 1000.0 * max(total, 0.0) / level


def picture_stats(
    image: np.ndarray,
    cfg: SetupConfig,
    box: tuple[int, int, int, int],
    before: np.ndarray | None = None,
    *,
    strobe: bool = True,
) -> dict[str, Any]:
    """How bright and how even a picture is, and how sharp it is in BOX, for which the
    still BEFORE it is needed too (None: there is none yet, and so no sharpness)."""
    small = cv2.resize(image, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    mean = float(small.mean())
    x, y, w, h = box
    part = slice(y, y + h), slice(x, x + w)
    sharpness = None
    if before is not None and before.shape == image.shape:
        sharpness = round(sharpness_of(image[part], before[part]), 1)
    columns, rows = cfg.coverage_grid
    levels = cv2.resize(small, (columns, rows), interpolation=cv2.INTER_AREA)
    brightest = float(np.percentile(small, 99.9))
    clipped_pct = float(np.count_nonzero(image >= cfg.clipped_dn)) * 100.0 / image.size
    warnings = []
    if clipped_pct > cfg.clipped_warn_pct:
        warnings.append(f"{clipped_pct:.0f} % of the picture is clipped: too bright")
    if brightest < cfg.dim_dn:
        warnings.append(
            "the picture is dim: is the strobe on and aimed at the mat?"
            if strobe
            else "the picture is dim: more light is needed"
        )
    return {
        "mean": round(mean, 1),
        "brightest": round(brightest),
        "clipped_pct": round(clipped_pct, 2),
        "sharpness": sharpness,
        "levels": [[int(v) for v in row] for row in levels],
        "warnings": warnings,
    }


def _common_shift(a: BoardView, b: BoardView) -> np.ndarray | None:
    """How far each board corner seen in both views has moved, in pixels."""
    _, at_a, at_b = np.intersect1d(a.ids, b.ids, return_indices=True)
    if len(at_a) < 4:
        return None
    return np.linalg.norm(a.pixels[at_a] - b.pixels[at_b], axis=1)


class SetupTool:
    def __init__(self, cfg: AnalysisConfig, service: Any) -> None:
        self.cfg = cfg
        self.setup = cfg.setup
        self.service = service  # the AnalysisService: the Pi link and the calibration in use
        self.calibrate_cfg = calibration_config.load(cfg.setup.calibrate_config or None)
        self.finder = BoardFinder(self.calibrate_cfg.board)
        self.on_change = lambda: None  # set by the web server: something in state() changed
        self.pages = 0  # Setup pages listening now (kept by the web server)

        self.active = False  # setup mode wanted
        self.step = "live"
        self.auto = cfg.setup.auto_take
        self.look: Look | None = None
        self.message = ""
        self.error = ""
        self.session: Session | None = None
        self.views: list[View] = []
        self.room: dict[str, Any] | None = None
        self.job: dict[str, Any] | None = None  # a solve in progress, or the last one's lines
        self.outcome: calibfile.Calibration | None = None  # solved, waiting to be installed
        self.result: dict[str, Any] | None = None
        self.check: dict[str, Any] = {"mat": False, "balls": [], "lines": []}

        self._recent: deque[Look] = deque(maxlen=max(2, cfg.setup.average, cfg.setup.still_frames))
        self._still = 0  # stills in a row in which the board has not moved
        self._hint = ""
        self._mats: dict[str, np.ndarray] | None = None  # the empty mat, by camera serial
        # Where in each picture sharpness is measured; None: at the ball's spot.
        self._focus: list[tuple[float, float] | None] = [None, None]
        self.guides = False  # the design's guides wanted although there is a calibration
        self._left = 0  # which camera of the unit the guides take to be the left one
        self._plan: tuple[StereoRig, float, dict[str, Any]] | None = None
        self._ball_marks: list[list[tuple[float, float, float]]] = [[], []]  # u, v, radius
        self._pending: tuple[messages.Still, bytes] | None = None
        self._examining: asyncio.Task | None = None
        self._busy = asyncio.Lock()  # one request from the page at a time
        # Pictures already made for the page, by still and view. Filled from the web
        # server's threads.
        self._jpegs: dict[tuple, bytes] = {}
        self._jpeg_lock = threading.Lock()
        self._stills_seen = 0
        self._last_page = time.monotonic()
        self._watchdog: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifetime

    async def start(self) -> None:
        self._watchdog = asyncio.create_task(self._watch(), name="setup-idle")

    async def stop(self) -> None:
        for task in (self._watchdog, self._examining):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.active:
            self.active = False
            self._tell_pi()

    async def _watch(self) -> None:
        """Setup mode stops shots being taken: do not stay in it with nobody looking."""
        while True:
            await asyncio.sleep(2.0)
            if self.pages > 0 or not self.active:
                self._last_page = time.monotonic()
            elif time.monotonic() - self._last_page > self.setup.idle_timeout_s:
                log.warning("no Setup page open for a while: leaving setup mode")
                self._leave("Setup mode was left because no Setup page was open.")

    # ------------------------------------------------------------------ the Pi

    def _expecting(self) -> str:
        if self.step == "views":
            return f"views {len(self.views)}"
        if self.step == "check":
            return "balls 1" if self.check["mat"] else "mat"
        return self.step

    def _tell_pi(self) -> bool:
        return self.service.send_to_pi(
            messages.Setup(
                active=self.active, rate_hz=self.setup.rate_hz, expecting=self._expecting()
            )
        )

    def pi_connected(self) -> None:
        """Called by the service when the capture daemon has said hello."""
        if self.service.pi_supports_setup:
            self._tell_pi()  # a daemon left in setup mode by a service that went away leaves it
        self._changed()

    def pi_status(self, status: messages.Status) -> None:
        self._changed()

    def pi_gone(self) -> None:
        self.look = None
        self._recent.clear()
        self._still = 0
        self._changed()

    def _leave(self, message: str = "") -> None:
        self.active = False
        self.look = None
        self._recent.clear()
        self._still = 0
        self._forget_jpegs()
        self.message = message
        self._tell_pi()
        self._changed()

    # ------------------------------------------------------------------ stills

    def on_still(self, message: messages.Still, payload: bytes) -> None:
        if not self.active:
            return
        self._pending = (message, payload)  # only the newest is looked at
        if self._examining is None or self._examining.done():
            self._examining = asyncio.create_task(self._examine_all(), name="setup-stills")

    async def _examine_all(self) -> None:
        while self._pending is not None and self.active:
            message, payload = self._pending
            self._pending = None
            try:
                look = await asyncio.to_thread(self._examine, message, payload, self.step)
            except Exception:
                log.exception("could not examine still %d", message.sequence)
                continue
            if self.active:
                try:
                    await self._accept(look)
                except Exception:
                    log.exception("could not use still %d", message.sequence)

    def _examine(self, message: messages.Still, payload: bytes, step: str) -> Look:
        """In a thread: unpack a still and find what this step looks for."""
        cameras = []
        last = self.look
        before = {c.serial: c.image for c in last.cameras} if last is not None else {}
        sizes = [(cam.width, cam.height) for cam in message.cameras]
        rig, design = self._drawn_rig([cam.serial for cam in message.cameras], sizes)
        if rig is not None and not design:
            self._make_plan(rig)
        for index, cam in enumerate(message.cameras):
            if cam.length == 0 or cam.length != cam.width * cam.height:
                cameras.append(CameraLook(serial=cam.serial, image=None))
                continue
            image = np.frombuffer(payload, np.uint8, cam.length, cam.offset).reshape(
                cam.height, cam.width
            )
            look = CameraLook(serial=cam.serial, image=image, thumb=thumbnail(image))
            look.focus = self._focus_box(index, cam.serial, (cam.width, cam.height), rig)
            look.stats = picture_stats(
                image,
                self.setup,
                look.focus,
                before.get(cam.serial),
                strobe=not (self.service.pi_stats or {}).get("no_board"),
            )
            if step in ("views", "room") or (step == "live" and design):
                look.board = self.finder.find(image, origin=(0, cam.offset_y))
                look.tilt_deg, look.tilt_way = self._tilt(look.board, (cam.width, cam.height))
            cameras.append(look)
        out = Look(sequence=message.sequence, step=step, cameras=cameras, rig=rig, design=design)
        if step == "live" and design:
            self._read_aim(out, sizes)
        return out

    # ------------------------------------------------------------------ aiming and placing

    def _drawn_rig(
        self, serials: list[str], sizes: list[tuple[int, int]]
    ) -> tuple[StereoRig | None, bool]:
        """What to draw on the pictures: the calibration in use if it is for these cameras,
        otherwise (or when asked for) the unit as designed. True: it is the design."""
        rig = self.service.rig
        if (
            rig is not None
            and not self.guides
            and sorted(c.serial for c in rig.cameras) == sorted(serials)
        ):
            return rig, False
        return self._design(serials, sizes, self._left), True

    def _design(
        self, serials: list[str], sizes: list[tuple[int, int]], left: int
    ) -> StereoRig | None:
        if len(serials) != 2 or len(set(serials)) != 2 or min(min(size) for size in sizes) < 1:
            return None
        return placement.design_rig(
            self.cfg.placement,
            self.calibrate_cfg.lens,
            (serials[left], serials[1 - left]),
            sizes[left],
            self.cfg_strip_height(),
        )

    def _focus_box(
        self, index: int, serial: str, size: tuple[int, int], rig: StereoRig | None
    ) -> tuple[int, int, int, int]:
        point = self._focus[index] if index < len(self._focus) else None
        if point is None:
            point = (size[0] / 2, size[1] / 2)
            cam = None
            if rig is not None:
                cam = next((c for c in rig.cameras if c.serial == serial), None)
            if cam is not None:
                u, v = cam.project(np.zeros((1, 3)))[0]
                if 0 <= u < size[0] and 0 <= v < size[1]:
                    point = (float(u), float(v))
        return focus_box(point, self.setup.focus_box_px, size)

    def _read_aim(self, look: Look, sizes: list[tuple[int, int]]) -> None:
        """How far the board on the ball's spot appears from where the design has it. Seen
        by both cameras it also tells which is the left one: taken the wrong way round,
        it seems to lie far to one side in each picture."""
        if look.rig is None or not any(self._sees(look)):
            return
        both = all(self._sees(look))
        readings = {}
        for left in (0, 1) if both else (self._left,):
            rig = self._design(look.serials, sizes, left)
            by_serial = {c.serial: c for c in rig.cameras}
            readings[left] = (
                rig,
                [
                    placement.read_aim(
                        by_serial[c.serial],
                        c.board,
                        self.finder.object_points,
                        self.calibrate_cfg.board,
                    )
                    if c.board is not None and len(c.board) >= self._min_corners
                    else None
                    for c in look.cameras
                ],
            )
        left = self._left
        if both and all(None not in aims for _, aims in readings.values()):
            left = min(readings, key=lambda k: sum(abs(a.left_mm) for a in readings[k][1]))
            look.left = left
        look.rig, aims = readings[left]
        for camera, aim in zip(look.cameras, aims, strict=True):
            camera.aim = aim

    @property
    def zone_mm(self) -> float:
        """How far from the rest point the unit accepts a ball."""
        value = (self.service.pi_stats or {}).get("placement_mm")
        usable = isinstance(value, (int, float)) and math.isfinite(value) and value > 0
        return float(value) if usable else self.cfg.placement.zone_mm

    def _make_plan(self, rig: StereoRig) -> None:
        zone = self.zone_mm
        held = self._plan
        if held is None or held[0] is not rig or held[1] != zone:
            self._plan = rig, zone, placement.plan(rig, self.cfg.placement, zone)

    def _current_plan(self) -> dict[str, Any] | None:
        held = self._plan
        return held[2] if held is not None and held[0] is self.service.rig else None

    def _aim_state(self, aim: placement.Aim) -> dict[str, Any]:
        cfg = self.cfg.placement
        return {
            "downrange_mm": round(aim.downrange_mm),
            "left_mm": round(aim.left_mm),
            "turn_deg": round(aim.turn_deg, 1),
            "height_mm": round(aim.height_mm),
            "place_ok": math.hypot(aim.downrange_mm, aim.left_mm) <= cfg.aim_ok_mm,
            "turn_ok": abs(aim.turn_deg) <= cfg.aim_ok_deg,
            "height_ok": abs(aim.height_mm - cfg.height_mm) <= cfg.height_ok_mm,
        }

    def _tilt(self, board: BoardView, size: tuple[int, int]) -> tuple[float | None, int | None]:
        """How far the board leans away from facing the camera, and which way."""
        if len(board) < 6:
            return None, None
        K = nominal_matrix(self.calibrate_cfg.lens, size)
        points = self.finder.object_points[board.ids]
        ok, rvec, _ = cv2.solvePnP(points, board.pixels, K, None, flags=cv2.SOLVEPNP_IPPE)
        if not ok:
            return None, None
        normal = cv2.Rodrigues(rvec)[0][:, 2]
        if normal[2] > 0:
            normal = -normal  # the printed face looks back at the camera
        tilt = float(np.degrees(np.arccos(np.clip(-normal[2], -1.0, 1.0))))
        way = int(np.round(np.degrees(np.arctan2(normal[1], normal[0])) / 90.0)) % 4
        return round(tilt, 1), way

    @property
    def _min_corners(self) -> int:
        return self.calibrate_cfg.lens.min_corners

    def _sees(self, look: Look) -> list[bool]:
        return [c.board is not None and len(c.board) >= self._min_corners for c in look.cameras]

    async def _accept(self, look: Look) -> None:
        """In the event loop: a still has been examined."""
        previous = self.look
        self.look = look
        if look.left is not None:
            self._left = look.left
        self._stills_seen += 1
        self._forget_jpegs()
        if look.step != self.step or any(c.image is None for c in look.cameras):
            self._recent.clear()
            self._still = 0
        else:
            moved = self._moved(previous, look)
            if moved is None or moved > self.setup.still_px:
                self._recent.clear()
                self._still = 0
            self._recent.append(look)
            self._still += 1
        if self.step == "views" and look.step == "views":
            try:
                ready, self._hint = self._judge(look)
            except SetupRefused as exc:
                ready, self._hint = False, str(exc)
            if ready and self.auto and not self._busy.locked():
                async with self._busy:
                    with contextlib.suppress(SetupRefused):
                        await self._take_view(averaged=True)
        elif self.step == "room" and look.step == "room":
            seen = self._sees(look)
            if not any(seen):
                self._hint = "Lay the board flat on the mat where the cameras can see it."
            elif self._still < self.setup.still_frames:
                self._hint = "Leave the board where it is…"
            else:
                self._hint = "The board is in view and still. Take the room view."
        else:
            self._hint = ""
        self._changed()

    def _moved(self, before: Look | None, now: Look) -> float | None:
        """The most any board corner moved between two stills, in pixels. None if they
        cannot be compared, or if something else in the picture has changed."""
        if before is None or before.step != now.step or before.serials != now.serials:
            return None
        for a, b in zip(before.cameras, now.cameras, strict=True):
            if a.thumb is None or b.thumb is None or a.thumb.shape != b.thumb.shape:
                return None
            if int(np.abs(a.thumb - b.thumb).max()) > self.setup.change_dn:
                return None  # something was put down, taken away or moved
        if now.step not in ("views", "room"):
            return 0.0
        worst = None
        for a, b in zip(before.cameras, now.cameras, strict=True):
            if a.board is None or b.board is None:
                return None
            enough = len(a.board) >= self._min_corners, len(b.board) >= self._min_corners
            if enough[0] != enough[1]:
                return None  # it has come into, or gone out of, this camera's view
            if not enough[0]:
                continue
            shift = _common_shift(a.board, b.board)
            if shift is None:
                return None
            worst = max(worst or 0.0, float(shift.max()))
        return worst

    def _judge(self, look: Look) -> tuple[bool, str]:
        """Is this still a view worth taking, and what to tell the person holding the board."""
        seen = self._sees(look)
        if not any(seen):
            return False, "Hold the board up where both cameras can see it."
        if not all(seen):
            blind = seen.index(False)
            return False, (
                f"Camera {blind} does not see enough of the board. Move it toward the "
                "middle, or take the view anyway."
            )
        if self.views and not self._new_place(look):
            return False, "Taken. Now move the board somewhere else, or tilt it another way."
        if self._still < self.setup.still_frames:
            return False, "Hold it still…"
        tilts = [c.tilt_deg for c in look.cameras if c.tilt_deg is not None]
        if tilts and max(tilts) < 10.0 and len(self.views) >= 2:
            return True, "Taking it. Tilt the board more for the next ones: 20 to 40 degrees."
        return True, "Taking it."

    def _new_place(self, look: Look) -> bool:
        last = self.views[-1]
        order = self._order(look)
        for index, pi_index in enumerate(order):
            board = look.cameras[pi_index].board
            ids, pixels = last.pixels[index]
            shift = _common_shift(BoardView(ids=ids, pixels=pixels, markers=0), board)
            if shift is None or float(shift.mean()) > self.setup.new_view_px:
                return True
        return False

    # ------------------------------------------------------------------ the session

    def _strips(self, serials: list[str]) -> list[int | None]:
        """The capture strip each camera should keep, if that is settled."""
        fixed = (self.service.pi_stats or {}).get("fixed_strips")
        if isinstance(fixed, dict) and all(serial in fixed for serial in serials):
            return [int(fixed[serial]) for serial in serials]  # the cameras allow no other
        rig = self.service.rig
        if rig is not None and sorted(c.serial for c in rig.cameras) == sorted(serials):
            by_serial = {c.serial: c.strip_offset_y for c in rig.cameras}
            return [by_serial[serial] for serial in serials]
        return [None, None]

    def _begin_session(self, look: Look) -> Session:
        """A new folder for this calibration's pictures, for the cameras in `look`."""
        serials = look.serials
        if len(set(serials)) != 2:
            raise SetupRefused("the capture unit must have two different cameras")
        sizes = [c.image.shape[::-1] for c in look.cameras]
        rig = self.service.rig
        # Camera 0 is the one left of the target line. Keep the order of the calibration
        # in use if it is for these cameras; a first solve finds out and swaps them.
        if rig is not None and sorted(c.serial for c in rig.cameras) == sorted(serials):
            serials = [c.serial for c in rig.cameras]
        strips = self._strips(serials)
        folder = Path(self.setup.session_dir) / datetime.now().strftime("%Y%m%d-%H%M%S")
        info = SessionInfo(
            cameras=[
                CameraInfo(
                    serial=serial,
                    image_size=(int(sizes[0][0]), int(sizes[0][1])),
                    strip_height=self.cfg_strip_height(),
                    strip_offset_y=strip,
                )
                for serial, strip in zip(serials, strips, strict=True)
            ],
            notes="Captured with the Setup page.",
        )
        self.views = []
        self.room = None
        self.session = Session.create(folder, info)
        log.info("calibration session started in %s", folder)
        return self.session

    def cfg_strip_height(self) -> int:
        rig = self.service.rig
        return rig.cameras[0].strip_height if rig is not None else 480

    def _order(self, look: Look) -> list[int]:
        """For each camera of the session, which camera of the still it is."""
        if self.session is None:
            return [0, 1]
        try:
            return [look.serials.index(c.serial) for c in self.session.info.cameras]
        except ValueError:
            raise SetupRefused(
                "the cameras are not the ones this session was started with: start a new session"
            ) from None

    def _latest(self, step: str) -> Look:
        look = self.look
        if look is None or look.step != step or time.monotonic() - look.at > 3.0:
            raise SetupRefused("no picture has arrived from the capture unit for this step yet")
        if any(c.image is None for c in look.cameras):
            raise SetupRefused("a camera is not delivering pictures")
        return look

    def _pictures(self, look: Look, averaged: bool) -> list[np.ndarray]:
        """Each camera's picture: the mean of the last few stills if nothing moved."""
        streak = [r for r in self._recent if r.step == look.step and r.serials == look.serials]
        use = [look]
        if averaged and any(r is look for r in streak):
            use = streak[-self.setup.average :]
        out = []
        for index in range(len(look.cameras)):
            if len(use) == 1:
                out.append(look.cameras[index].image)
            else:
                stack = np.stack([r.cameras[index].image for r in use]).astype(np.float32)
                out.append(np.rint(stack.mean(axis=0)).astype(np.uint8))
        return out

    async def _take_view(self, averaged: bool) -> None:
        look = self._latest("views")
        seen = self._sees(look)
        if not any(seen):
            raise SetupRefused("the board is not in view of either camera")
        session = self.session or self._begin_session(look)
        order = self._order(look)
        number = max((view.number for view in self.views), default=-1) + 1
        images = self._pictures(look, averaged)

        def write() -> None:
            for index, pi_index in enumerate(order):
                write_image(session.view_path(number, index), images[pi_index])

        await asyncio.to_thread(write)
        self.views.append(
            View(
                number=number,
                corners=[len(look.cameras[i].board) for i in order],
                tilt_deg=[look.cameras[i].tilt_deg for i in order],
                tilt_way=[look.cameras[i].tilt_way for i in order],
                pixels=[
                    (look.cameras[i].board.ids.copy(), look.cameras[i].board.pixels.copy())
                    for i in order
                ],
            )
        )
        self._still = 0
        self._recent.clear()
        self._hint = "Taken. Now move the board somewhere else, or tilt it another way."
        self.message = f"View {len(self.views)} taken."
        self._drop_result()
        self._tell_pi()  # the simulated rig moves its board on
        self._changed()

    def _drop_result(self) -> None:
        """The session has changed: what was solved from it no longer stands."""
        if self.result is not None and not self.result.get("installed"):
            self.result = None
            self.outcome = None

    def _coverage(self) -> list[list[list[int]]]:
        """Per session camera: where on the sensor board corners have been seen."""
        columns, rows = self.setup.coverage_grid
        grids = [np.zeros((rows, columns), dtype=int) for _ in (0, 1)]
        if self.session is None:
            return [g.tolist() for g in grids]
        width, height = self.session.image_size
        for view in self.views:
            for index, (_, pixels) in enumerate(view.pixels):
                if len(pixels) < self._min_corners:
                    continue
                cx = np.clip((pixels[:, 0] * columns / width).astype(int), 0, columns - 1)
                cy = np.clip((pixels[:, 1] * rows / height).astype(int), 0, rows - 1)
                np.add.at(grids[index], (cy, cx), 1)
        return [g.tolist() for g in grids]

    # ------------------------------------------------------------------ requests from the page

    async def do(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """Carry out one request from the page. Raises SetupRefused with the reason."""
        if action not in ACTIONS:
            raise SetupRefused(f"unknown request '{action}'")
        handler = getattr(self, f"_do_{action}")
        async with self._busy:
            self.error = ""
            try:
                await handler(args)
            except SetupRefused as exc:
                self.error = str(exc)
                self._changed()
                raise
        self._changed()
        return {"ok": True}

    async def _do_start(self, args: dict) -> None:
        if not self.service.pi_connected:
            raise SetupRefused("the capture unit is not connected")
        if not self.service.pi_supports_setup:
            raise SetupRefused("the capture unit's software is too old for setup mode")
        self.active = True
        self.message = ""
        self._last_page = time.monotonic()
        if not self._tell_pi():
            self.active = False
            raise SetupRefused("the capture unit is not connected")

    async def _do_stop(self, args: dict) -> None:
        self._leave()

    async def _do_step(self, args: dict) -> None:
        step = args.get("step")
        if step not in STEPS:
            raise SetupRefused(f"unknown step '{step}'")
        if step == "check" and self.service.rig is None:
            raise SetupRefused("the ball check needs a calibration: make and install one first")
        self.step = step
        self._still = 0
        self._recent.clear()
        self._hint = ""
        self.message = ""
        if step == "check":
            self._reset_check()
        if self.active:
            self._tell_pi()

    async def _do_focus(self, args: dict) -> None:
        """Measure sharpness round a point of one camera's picture, or, with no point, at
        the ball's spot again in both."""
        if "camera" not in args:
            self._focus = [None, None]
            return
        camera, x, y = args.get("camera"), args.get("x"), args.get("y")
        numbers = all(type(v) in (int, float) and math.isfinite(v) for v in (x, y))
        if type(camera) is not int or camera not in (0, 1) or not numbers:
            raise SetupRefused("that is not a point in a picture")
        self._focus[camera] = (float(x), float(y))

    async def _do_guides(self, args: dict) -> None:
        self.guides = bool(args.get("on"))

    async def _do_swap_guides(self, args: dict) -> None:
        self._left = 1 - self._left

    async def _do_auto(self, args: dict) -> None:
        self.auto = bool(args.get("on"))

    async def _do_new_session(self, args: dict) -> None:
        self.session = None
        self.views = []
        self.room = None
        self.job = None
        self._drop_result()
        self.message = "New session: the next view starts it."
        if self.active:
            self._tell_pi()

    async def _do_take_view(self, args: dict) -> None:
        await self._take_view(averaged=self._still >= 2)

    async def _do_undo_view(self, args: dict) -> None:
        if not self.views or self.session is None:
            raise SetupRefused("there is no view to take back")
        view = self.views.pop()
        for index in (0, 1):
            with contextlib.suppress(OSError):
                self.session.view_path(view.number, index).unlink()
        self.message = f"View {len(self.views) + 1} taken back."
        self._drop_result()
        if self.active:
            self._tell_pi()

    async def _do_take_room(self, args: dict) -> None:
        look = self._latest("room")
        seen = self._sees(look)
        if not any(seen):
            raise SetupRefused("the board on the mat is not in view of either camera")
        session = self.session or self._begin_session(look)
        order = self._order(look)
        images = self._pictures(look, averaged=self._still >= 2)

        def write() -> None:
            for index, pi_index in enumerate(order):
                write_image(session.room_path(index), images[pi_index])

        await asyncio.to_thread(write)
        self.room = {
            "corners": [len(look.cameras[i].board) for i in order],
            "tilt_deg": [look.cameras[i].tilt_deg for i in order],
        }
        self.message = "Room view taken."
        self._drop_result()

    async def _do_solve(self, args: dict) -> None:
        kind = args.get("kind", "full")
        if kind not in ("full", "room"):
            raise SetupRefused(f"unknown solve '{kind}'")
        session = self.session
        if session is None or self.room is None:
            raise SetupRefused("take the view of the board flat on the mat first")
        existing = self.service.calibration
        if kind == "room" and existing is None:
            raise SetupRefused(
                "there is no calibration to keep the lenses from: take the tilted views "
                "and solve everything"
            )
        if kind == "full" and len(self.views) < self.calibrate_cfg.lens.min_views:
            raise SetupRefused(
                f"{len(self.views)} views taken; the solve needs at least "
                f"{self.calibrate_cfg.lens.min_views}"
            )
        job = self.job = {"kind": kind, "running": True, "lines": []}
        self.result = None
        self.outcome = None
        self._changed()
        loop = asyncio.get_running_loop()

        def progress(line: str) -> None:
            job["lines"].append(line)
            loop.call_soon_threadsafe(self._changed)

        try:
            outcome, swapped = await asyncio.to_thread(
                self._solve, kind, session, existing, progress
            )
        except CalibrationFailed as exc:
            job["running"] = False
            job["lines"].append(f"Not solved: {exc}")
            raise SetupRefused(f"the solve failed: {exc}") from exc
        finally:
            job["running"] = False
        if swapped:  # what is remembered of each view is per camera too
            for view in self.views:
                view.swap()
            if self.room is not None:
                for values in self.room.values():
                    values.reverse()
        self._adopt_outcome(outcome.calibration, kind, outcome.report, outcome.warnings, swapped)

    def _solve(self, kind: str, session: Session, existing, progress):
        notes = "Made with the Setup page."
        if kind == "room":
            return calibrate_module.recalibrate_room(session, self.calibrate_cfg, existing), False
        outcome = calibrate_module.calibrate(
            session, self.calibrate_cfg, notes=notes, progress=progress
        )
        left, right = outcome.rig.cameras[0].centre[1], outcome.rig.cameras[1].centre[1]
        if left >= right:
            return outcome, False
        # Camera 0 came out on the right of the target line: the cameras are plugged in
        # the other way round from how they were listed. List them the right way.
        progress("The cameras were listed the wrong way round. Swapping them and solving again.")
        self._swap_cameras(session)
        outcome = calibrate_module.calibrate(
            session, self.calibrate_cfg, notes=notes, progress=progress
        )
        return outcome, True

    @staticmethod
    def _swap_cameras(session: Session) -> None:
        """Camera 0's pictures become camera 1's and the other way round."""
        moves = []
        for path in session.folder.glob("*_cam[01].png"):
            other = "_cam1.png" if path.name.endswith("_cam0.png") else "_cam0.png"
            final = path.with_name(path.name[: -len(other)] + other)
            spare = final.with_name(final.name + ".swap")
            os.replace(path, spare)
            moves.append((spare, final))
        for spare, final in moves:
            os.replace(spare, final)
        info = session.info
        info.cameras = [info.cameras[1], info.cameras[0]]
        session.info = Session.create(session.folder, info).info

    def _adopt_outcome(
        self,
        calibration: calibfile.Calibration,
        kind: str,
        report: list[str],
        warnings: list[str],
        swapped: bool = False,
    ) -> None:
        target = self.calibrate_cfg.lens.target_rms_px
        errors = calibration.rms_px
        self.outcome = calibration
        self.result = {
            "kind": kind,
            "calibration_id": calibration.calibration_id,
            "lines": report,
            "warnings": warnings,
            "rms_px": errors,
            "target_px": target,
            "good": bool(errors) and all(value <= target for value in errors.values()),
            "swapped": swapped,
            "installed": False,
            "unit": "",
        }
        self.message = "Solved. Look at the result, then install it."

    async def _do_install(self, args: dict) -> None:
        if self.outcome is None:
            raise SetupRefused("there is nothing solved to install")
        unit = await self.service.install(self.outcome)
        self.result["installed"] = True
        self.result["unit"] = unit
        self.message = f"Calibration '{self.outcome.calibration_id}' installed. {unit}"
        self._reset_check(keep_mat=True)  # what was measured was with the old one

    async def _do_push(self, args: dict) -> None:
        """Send this PC's calibration to the capture unit, when theirs differ."""
        calibration = self.service.calibration
        if calibration is None:
            raise SetupRefused("this PC has no calibration to send")
        self.message = await self.service.send_calibration(calibration)

    async def _do_update_unit(self, args: dict) -> None:
        """Send the capture unit the release that came with this app. It carries on by
        itself: the page follows it in state()["software"]["unit"]."""
        try:
            self.service.unit_update.start()
        except UpdateRefused as exc:
            raise SetupRefused(str(exc)) from exc
        if self.active:
            self._leave()  # the unit is about to restart: it will not be in setup mode

    async def _do_check_app(self, args: dict) -> None:
        try:
            await self.service.app_update.check()
        except UpdateRefused as exc:
            raise SetupRefused(f"Could not look for a newer release: {exc}") from exc

    async def _do_update_app(self, args: dict) -> None:
        try:
            await self.service.app_update.install()
        except UpdateRefused as exc:
            raise SetupRefused(f"This app was not updated: {exc}") from exc

    def _reset_check(self, keep_mat: bool = False) -> None:
        if not keep_mat:
            self._mats = None
        self.check = {"mat": self._mats is not None, "balls": [], "lines": []}
        self._ball_marks = [[], []]
        self._forget_jpegs()

    def _in_rig_order(self, look: Look, images: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        rig = self.service.rig
        try:
            order = [look.serials.index(camera.serial) for camera in rig.cameras]
        except ValueError:
            raise SetupRefused(
                "the calibration on this PC is for other cameras than the ones connected"
            ) from None
        return images[order[0]], images[order[1]]

    async def _do_take_mat(self, args: dict) -> None:
        if self.service.rig is None:
            raise SetupRefused("the ball check needs a calibration")
        look = self._latest("check")
        self._in_rig_order(look, [None, None])  # refuses another unit's cameras
        images = self._pictures(look, averaged=True)
        self._mats = {c.serial: image for c, image in zip(look.cameras, images, strict=True)}
        self._reset_check(keep_mat=True)
        self.message = "Empty mat taken. Now put a ball on the mat."
        self._tell_pi()

    async def _do_measure(self, args: dict) -> None:
        rig = self.service.rig
        if rig is None:
            raise SetupRefused("the ball check needs a calibration")
        if self._mats is None:
            # Without it a ball is often missed: the mat is not evenly lit.
            raise SetupRefused("take a picture of the empty mat first, then put the ball down")
        look = self._latest("check")
        images = self._in_rig_order(look, self._pictures(look, averaged=True))
        try:
            mats = (self._mats[rig.cameras[0].serial], self._mats[rig.cameras[1].serial])
        except KeyError:
            raise SetupRefused("the cameras have changed: take the empty mat again") from None
        try:
            points, seen = await asyncio.to_thread(
                ballcheck.measure, rig, images[0], images[1], self.cfg, mats
            )
        except ballcheck.CheckFailed as exc:
            raise SetupRefused(str(exc)) from exc
        radius = ballcheck.BALL_RADIUS_MM
        balls = [
            {
                "x_mm": round(float(p.position_mm[0]), 1),
                "y_mm": round(float(p.position_mm[1]), 1),
                "z_mm": round(float(p.position_mm[2]), 1),
                "height_error_mm": round(float(p.position_mm[2]) - radius, 1),
                "gap_mm": round(float(p.gap_mm), 2),
            }
            for p in points
        ]
        order = [look.serials.index(camera.serial) for camera in rig.cameras]
        marks: list[list[tuple[float, float, float]]] = [[], []]
        for p in points:
            for index, pi_index in enumerate(order):
                ball = p.images[index]
                marks[pi_index].append((ball.u, ball.v, ball.radius_px))
        self._ball_marks = marks
        self._forget_jpegs()
        lines = [
            f"Camera 0 sees {seen[0]} ball{'' if seen[0] == 1 else 's'}, camera 1 sees {seen[1]}."
        ]
        if not points:
            lines.append(
                "No ball was found by both cameras. It must lie inside the grey boxes "
                "(the capture strips), and the mat must have been empty for its picture."
            )
        # The table on the page has each ball; these are the distances between them.
        lines += [line for line in ballcheck.report(points) if " to ball " in line]
        self.check.update(
            balls=balls,
            lines=lines,
            calibration_id=rig.calibration_id,
            positions=[p.position_mm.tolist() for p in points],
        )
        self.message = "Measured."

    async def _do_set_origin(self, args: dict) -> None:
        calibration = self.service.calibration
        positions = self.check.get("positions") or []
        if calibration is None or len(positions) != 1:
            raise SetupRefused("measure exactly one ball, placed on the laser cross, first")
        if self.check.get("calibration_id") != calibration.calibration_id:
            raise SetupRefused("the calibration has changed since the ball was measured")
        now = datetime.now()
        moved = ballcheck.with_origin_at(
            calibration,
            np.array(positions[0]),
            calibrate_module.new_id(now),
            now.date().isoformat(),
        )
        x, y = positions[0][0], positions[0][1]
        self._adopt_outcome(
            moved,
            "origin",
            [
                f"The ball's rest point moves {abs(x):.1f} mm "
                f"{'downrange' if x >= 0 else 'back'} and {abs(y):.1f} mm to the "
                f"{'left' if y >= 0 else 'right'}."
            ],
            [],
        )

    # ------------------------------------------------------------------ pictures for the page

    def jpeg(self, camera: int, zoom: tuple[float, float] | None = None) -> bytes | None:
        """The newest still of one camera as a JPEG, with what was found drawn on it.
        `zoom` is a point on the sensor to show at full size."""
        look = self.look
        if look is None or not 0 <= camera < len(look.cameras):
            return None
        shot = look.cameras[camera]
        if shot.image is None:
            return None
        key = (look.sequence, camera, zoom, len(self.views), self.room is not None)
        with self._jpeg_lock:
            held = self._jpegs.get(key)
        if held is not None:
            return held
        image = shot.image
        height, width = image.shape
        scale = max(1, self.setup.preview_scale)
        if zoom is None:
            origin = (0, 0)
            size = (width // scale, height // scale)
            small = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
            factor = 1.0 / scale
        else:
            w, h = width // scale, height // scale
            x0 = int(np.clip(zoom[0] - w / 2, 0, width - w))
            y0 = int(np.clip(zoom[1] - h / 2, 0, height - h))
            origin = (x0, y0)
            small = image[y0 : y0 + h, x0 : x0 + w]
            factor = 1.0
        canvas = cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)

        def place(points) -> np.ndarray:
            return ((np.asarray(points, dtype=float) - origin) * factor).round().astype(np.int32)

        self._draw(canvas, look, camera, place, factor)
        ok, data = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, self.setup.jpeg_quality])
        if not ok:
            return None
        made = data.tobytes()
        with self._jpeg_lock:
            if self.look is look and len(self._jpegs) < 16:
                self._jpegs[key] = made
        return made

    def _forget_jpegs(self) -> None:
        with self._jpeg_lock:
            self._jpegs.clear()

    def _draw(self, canvas: np.ndarray, look: Look, camera: int, place, factor: float) -> None:
        shot = look.cameras[camera]
        height, width = shot.image.shape
        rig = look.rig
        cam = None
        if rig is not None and (not look.design or look.step == "live"):
            cam = next((c for c in rig.cameras if c.serial == shot.serial), None)
        if cam is not None:
            line_colour = _WAIT if look.design else _LINE
            # The capture strip, the target line on the mat, and where the ball rests.
            x, y, w, h = cam.strip_rect
            corners = place([[x, y], [x + w - 1, y], [x + w - 1, y + h - 1], [x, y + h - 1]])
            cv2.polylines(canvas, [corners], True, _DIM, 1, cv2.LINE_AA)
            along = np.column_stack([np.linspace(-400, 900, 27), np.zeros(27), np.zeros(27)])
            cv2.polylines(canvas, [place(cam.project(along))], False, line_colour, 1, cv2.LINE_AA)
            rest = place(cam.project(np.array([[0.0, 0.0, 0.0]])))[0]
            cv2.drawMarker(
                canvas, tuple(int(v) for v in rest), line_colour, cv2.MARKER_CROSS, 22, 1
            )
            if look.step in ("live", "check"):
                self._draw_placement(canvas, cam, look.design, place, factor)
        if look.step == "live" and shot.focus is not None:
            x, y, w, h = shot.focus
            a, b = place([[x, y], [x + w - 1, y + h - 1]])
            cv2.rectangle(canvas, tuple(map(int, a)), tuple(map(int, b)), _FOCUS, 1)
        if look.step == "views" and self.session is not None:
            # Parts of the picture where the board has not been seen yet.
            try:
                index = [c.serial for c in self.session.info.cameras].index(shot.serial)
            except ValueError:
                index = None
            if index is not None:
                grid = np.array(self._coverage()[index])
                rows, columns = grid.shape
                for r, c in zip(*np.nonzero(grid == 0), strict=True):
                    cell = place(
                        [
                            [(c + 0.5) * width / columns, (r + 0.5) * height / rows],
                        ]
                    )[0]
                    cv2.drawMarker(
                        canvas, tuple(int(v) for v in cell), _WAIT, cv2.MARKER_TILTED_CROSS, 12, 1
                    )
        board = shot.board
        if board is not None and len(board):
            colour = _GOOD if len(board) >= self._min_corners else _BAD
            for point in place(board.pixels):
                cv2.circle(canvas, tuple(int(v) for v in point), 2, colour, -1, cv2.LINE_AA)
        if look.step == "check":
            for u, v, radius in self._ball_marks[camera] if camera < 2 else []:
                centre = place([[u, v]])[0]
                cv2.circle(
                    canvas,
                    (int(centre[0]), int(centre[1])),
                    max(3, round(radius * factor)),
                    _GOOD,
                    2,
                    cv2.LINE_AA,
                )

    def _draw_placement(self, canvas, cam, design: bool, place, factor: float) -> None:
        """The ready zone and, with a calibration, what both strips see and the best spot."""
        zone = placement.zone_rect(cam, self.zone_mm)
        if zone is not None:
            a, b = place([zone[:2], zone[2:]])
            colour = _WAIT if design else _GOOD
            cv2.rectangle(canvas, tuple(map(int, a)), tuple(map(int, b)), colour, 1)
        plan = None if design else self._current_plan()
        if plan is None:
            return
        area = np.array(plan["overlap"])
        if len(area):
            # Along each edge in steps: the lens bends straight lines a little.
            t = np.linspace(0, 1, 12, endpoint=False)[:, None]
            edges = np.vstack(
                [a + t * (b - a) for a, b in zip(area, np.roll(area, -1, 0), strict=True)]
            )
            outline = cam.project(np.column_stack([edges, np.zeros(len(edges))]))
            cv2.polylines(canvas, [place(outline)], True, _AREA, 1, cv2.LINE_AA)
        best = plan["best"]
        if best is not None and not plan["keep"]:
            ball = np.array([[best["x_mm"], best["y_mm"], ballcheck.BALL_RADIUS_MM]])
            u, v = place(cam.project(ball))[0]
            radius = cam.K[0, 0] * ballcheck.BALL_RADIUS_MM / cam.to_camera(ball)[0, 2]
            cv2.circle(canvas, (int(u), int(v)), round(radius * factor), _GOOD, 2, cv2.LINE_AA)

    # ------------------------------------------------------------------ what the page shows

    def _changed(self) -> None:
        self.on_change()

    def changed(self) -> None:
        """Something the page shows has changed elsewhere (an update's progress)."""
        self.on_change()

    def _calibration_state(self) -> dict[str, Any]:
        calibration = self.service.calibration
        status = self.service.pi_status
        unit_id = status.calibration_id if status is not None else None
        if calibration is None:
            return {"id": "", "unit_id": unit_id, "matches_unit": None}
        age = None
        with contextlib.suppress(ValueError):
            age = (date.today() - date.fromisoformat(calibration.created[:10])).days
        return {
            "id": calibration.calibration_id,
            "created": calibration.created,
            "age_days": age,
            "rms_px": calibration.rms_px,
            "notes": calibration.notes,
            "unit_id": unit_id,
            "matches_unit": None if unit_id is None else unit_id == calibration.calibration_id,
        }

    def _pi_state(self) -> dict[str, Any]:
        service = self.service
        status = service.pi_status
        hello = service.pi_hello
        out: dict[str, Any] = {
            "connected": service.pi_connected,
            "address": service.unit_address,  # where this PC looks for it
            "problem": service.unit_problem,  # why it is not connected, in words
            "version": hello.software_version if hello else "",
            "supports_setup": service.pi_supports_setup,
            "serials": list(hello.camera_serials) if hello else [],
        }
        if status is not None:
            out.update(
                state=status.state,
                ready=status.ready,
                ball_detected=status.ball_detected,
                mode=status.mode,
                fps=status.fps,
                lost_frames=status.dropped_frames,
                error=status.error,
                stats=status.stats,
            )
        return out

    def state(self) -> dict[str, Any]:
        look = self.look
        cameras = []
        if look is not None:
            for shot in look.cameras:
                entry: dict[str, Any] = {"serial": shot.serial, "present": shot.image is not None}
                if shot.image is not None:
                    entry["size"] = [shot.image.shape[1], shot.image.shape[0]]
                entry.update(shot.stats)
                if shot.focus is not None:
                    entry["focus"] = list(shot.focus)
                if shot.aim is not None:
                    entry["aim"] = self._aim_state(shot.aim)
                if shot.board is not None:
                    entry["corners"] = len(shot.board)
                    entry["markers"] = shot.board.markers
                    entry["tilt_deg"] = shot.tilt_deg
                cameras.append(entry)
        session = None
        if self.session is not None:
            # How the board was tilted in the views so far: leaning right, down, left
            # or up in camera 0's picture, or hardly at all.
            tilts = {"flat": 0, "ways": [0, 0, 0, 0]}
            for view in self.views:
                seen = [i for i in (0, 1) if view.tilt_deg[i] is not None]
                if not seen:
                    continue
                if view.tilt_deg[seen[0]] < 10.0:
                    tilts["flat"] += 1
                else:
                    tilts["ways"][view.tilt_way[seen[0]]] += 1
            session = {
                "name": self.session.folder.name,
                "folder": str(self.session.folder),
                "cameras": [c.serial for c in self.session.info.cameras],
                "views": [
                    {"number": v.number, "corners": v.corners, "tilt_deg": v.tilt_deg}
                    for v in self.views
                ],
                "coverage": self._coverage(),
                "tilts": tilts,
                "room": self.room,
            }
        lens = self.calibrate_cfg.lens
        return {
            "remote": self.setup.remote,
            "pi": self._pi_state(),
            "calibration": self._calibration_state(),
            "software": {
                "unit": self.service.unit_update.state(),
                "app": self.service.app_update.state(),
            },
            "simulators": self.service.simulators(),
            "active": self.active,
            "step": self.step,
            "auto": self.auto,
            "sequence": look.sequence if look is not None else 0,
            "stills": self._stills_seen,
            "cameras": cameras,
            "hint": self._hint,
            "still": {"count": self._still, "needed": self.setup.still_frames},
            "session": session,
            "views_wanted": self.setup.views_wanted,
            "views_min": lens.min_views,
            "min_corners": lens.min_corners,
            "target_px": lens.target_rms_px,
            "preview_scale": self.setup.preview_scale,
            "job": self.job,
            "result": self.result,
            "check": {k: v for k, v in self.check.items() if k != "positions"},
            "design": look is not None and look.design,
            "design_height_mm": self.cfg.placement.height_mm,
            "guides": self.guides,
            "left": self._left,
            "focus_picked": any(point is not None for point in self._focus),
            "placement": self._current_plan(),
            "message": self.message,
            "error": self.error,
        }
