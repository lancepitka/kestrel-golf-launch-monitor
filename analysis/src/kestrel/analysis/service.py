"""The analysis service (project notes 10.9): the program that runs on the golf sim PC.

It connects to the capture daemon on the Pi (which listens, so this PC needs no
opening in its firewall) and proves that it holds the unit's pairing key. For each
shot bundle that arrives it saves the bundle, measures the shot and passes the result
to the golf simulator. The other way, it tells the simulator whether the launch
monitor is ready, and tells the Pi which club the player has selected.
"""

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import Executor, ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import msgspec

from kestrel.calibration.model import StereoRig
from kestrel.protocol import calibfile, framing, messages, pairing
from kestrel.protocol.bundle import BundleError, ShotBundle
from kestrel.protocol.result import MPS_PER_MPH, ShotResult
from kestrel.protocol.version import __version__
from kestrel.protocol.workers import quiet_worker

from .config import AnalysisConfig
from .pipeline import ShotRejected, analyse
from .setup import SetupRefused, SetupTool
from .sinks.base import ClubSelection, ShotSink, SinkError
from .sinks.gspro import GSProSink
from .sinks.opengolfsim import OpenGolfSimSink
from .update import AppUpdate, UnitUpdate
from .viewer import Viewer

log = logging.getLogger(__name__)

SOFTWARE_VERSION = __version__


def load_rig(path: str | Path) -> StereoRig:
    """The stereo rig from a calibration file, with a pointer to the fix if it is missing."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"no calibration file at {path}. Make one with the Setup page, or for a "
            f"simulated rig write one with `kestrel-sim calibration --out {path}`."
        )
    return StereoRig.from_calibration(calibfile.load(path))


def build_sinks(cfg: AnalysisConfig) -> list[ShotSink]:
    sinks: list[ShotSink] = []
    if cfg.sinks.opengolfsim.enabled:
        sinks.append(OpenGolfSimSink(cfg.sinks.opengolfsim))
    if cfg.sinks.gspro.enabled:
        sinks.append(GSProSink(cfg.sinks.gspro))
    return sinks


def _warm(_: int) -> int:
    from . import ball  # noqa: F401  (loads NumPy and OpenCV in the worker)

    return os.getpid()


def start_workers(count: int) -> ProcessPoolExecutor | None:
    """Worker processes for the ball fitting. `count` 0 = one per core up to 8; 1 = none."""
    if count == 0:
        count = min(8, os.cpu_count() or 1)
    if count <= 1:
        return None
    # Each worker does small sums; the maths library's own threads only get in the way.
    # Workers inherit this; libraries already loaded in this process are not affected.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    # A service stopped the hard way must not leave its workers behind, and a Ctrl+C
    # in its terminal is for the service to act on, not for each worker (workers.py).
    pool = ProcessPoolExecutor(max_workers=count, initializer=quiet_worker)
    started = time.perf_counter()
    pids = set(pool.map(_warm, range(count * 4)))
    log.info("%d analysis workers ready in %.1f s", len(pids), time.perf_counter() - started)
    return pool


def _safe_name(shot_id: str) -> str:
    """A file name from a shot id. The id comes off the network, so keep only plain characters."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", shot_id)[:80].lstrip(".") or "shot"


class AnalysisService:
    def __init__(
        self,
        cfg: AnalysisConfig,
        rig: StereoRig | None,
        sinks: list[ShotSink],
        *,
        executor: Executor | None = None,
        on_result: Callable[[ShotResult | None, ShotBundle], None] | None = None,
        viewer: Viewer | None = None,
        calibration: calibfile.Calibration | None = None,
        calibration_path: str | Path | None = None,
    ) -> None:
        self.cfg = cfg
        # The calibration in use. None: there is none yet, and shots cannot be measured
        # until the Setup page has made one. `install` replaces it while running.
        self.rig = rig
        self._calibration = calibration
        self.calibration_path = Path(calibration_path or cfg.service.calibration_file)
        self.sinks = sinks
        self.executor = executor
        self.on_result = on_result
        self.viewer = viewer  # the replay page, if there is one; started and stopped by the caller
        self.club: ClubSelection | None = None
        self.results: list[ShotResult] = []
        self._dialer: asyncio.Task | None = None
        # Why the capture unit is not connected, in words ("" while it is), for the
        # Setup page and the log.
        self.unit_problem = ""
        self._peers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()
        self._pi_ready = False
        self._measuring = 0  # shots received and not yet dealt with
        self._told_ready: bool | None = None
        # The capture daemon that connected last, for the Setup page.
        self.pi_hello: messages.Hello | None = None
        self.pi_status: messages.Status | None = None
        self._pi: asyncio.StreamWriter | None = None
        self._status_arrived = asyncio.Event()
        # Software updates, started from the Setup page: the unit's, and this app's own.
        self.unit_update = UnitUpdate(cfg.update, self)
        self.app_update = AppUpdate(cfg.update)
        self.setup: SetupTool | None = None
        if cfg.setup.enabled and viewer is not None:
            self.setup = SetupTool(cfg, self)
            viewer.attach_setup(self.setup)
            self.unit_update.on_change = self.app_update.on_change = self.setup.changed
        for sink in sinks:
            sink.on_club = self._on_club
            if viewer is not None and getattr(sink, "on_result", self) is None:
                sink.on_result = self._on_flight  # what the simulator made of a shot

    @property
    def unit_address(self) -> str:
        """Where the capture unit is looked for, as host:port."""
        return f"{self.cfg.unit.host}:{self.cfg.unit.port}"

    # ------------------------------------------------------------------ for the Setup page

    @property
    def calibration(self) -> calibfile.Calibration | None:
        """The calibration in use, as a file's contents."""
        if self._calibration is None and self.rig is not None:
            self._calibration = self.rig.to_calibration(created="")
        return self._calibration

    @property
    def calibration_id(self) -> str:
        return self.rig.calibration_id if self.rig is not None else ""

    def find_calibration(self) -> bool:
        """With no calibration in use, take the file if it is there now.

        A file put in place while the service runs (copied by hand, or written by
        `kestrel-sim calibration`) then needs no restart. It is looked for when a
        capture unit connects and when a shot arrives. One that is in use is never
        swapped this way: the Setup page installs a new one. Returns whether there is
        a calibration.
        """
        if self.rig is not None:
            return True
        try:
            calibration = calibfile.load(self.calibration_path)
            rig = StereoRig.from_calibration(calibration)
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as exc:
            log.error("the calibration at %s cannot be used: %s", self.calibration_path, exc)
            return False
        self.rig, self._calibration = rig, calibration
        log.warning(
            "calibration '%s' found at %s: in use from now on",
            calibration.calibration_id, self.calibration_path,
        )  # fmt: skip
        if self.setup is not None:
            self.setup.changed()
        return True

    @property
    def pi_connected(self) -> bool:
        return self._pi is not None and not self._pi.is_closing()

    @property
    def pi_supports_setup(self) -> bool:
        hello = self.pi_hello
        return hello is not None and tuple(hello.version) >= messages.SETUP_SINCE

    @property
    def pi_supports_update(self) -> bool:
        hello = self.pi_hello
        return hello is not None and tuple(hello.version) >= messages.UPDATE_SINCE

    @property
    def pi_stats(self) -> dict | None:
        return self.pi_status.stats if self.pi_status is not None else None

    def simulators(self) -> list[dict]:
        return [
            {"name": sink.name, "connected": bool(getattr(sink, "connected", False))}
            for sink in self.sinks
        ]

    def send_to_pi(self, message: messages.Message, payload: bytes = b"") -> bool:
        if not self.pi_connected:
            return False
        self._send(self._pi, message, payload)
        return True

    async def drain_pi(self) -> None:
        """Wait until what was sent to the Pi has left this program (for large payloads)."""
        writer = self._pi
        if writer is not None:
            with contextlib.suppress(ConnectionError, OSError):
                await writer.drain()

    async def install(self, calibration: calibfile.Calibration) -> str:
        """Use `calibration` from now on, here and on the Pi. Returns how the Pi's
        half went, in words; raises SetupRefused if this PC's half failed."""
        loop = asyncio.get_running_loop()
        try:
            rig = StereoRig.from_calibration(calibration)
            kept = await loop.run_in_executor(
                None, calibfile.install, calibration, self.calibration_path
            )
        except (OSError, ValueError) as exc:
            raise SetupRefused(f"could not store the calibration on this PC: {exc}") from exc
        self.rig, self._calibration = rig, calibration
        log.warning(
            "calibration '%s' installed in %s%s",
            calibration.calibration_id,
            self.calibration_path,
            f"; the one before it is kept as {kept}" if kept else "",
        )
        return await self.send_calibration(calibration)

    async def send_calibration(self, calibration: calibfile.Calibration) -> str:
        """Give the Pi a calibration and wait for it to say that it is using it."""
        if not self.pi_connected:
            return (
                "The capture unit is not connected: send it this calibration from the "
                "Setup page when it is."
            )
        if not self.pi_supports_setup:
            return (
                "The capture unit's software is too old to be sent a calibration: copy "
                "the file to it by hand."
            )
        wanted = calibration.calibration_id
        before = self.pi_status
        stale = before.error if before is not None else ""
        self.send_to_pi(
            messages.InstallCalibration(
                calibration_id=wanted, document=calibfile.dumps(calibration).decode()
            )
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cfg.setup.install_timeout_s
        while True:
            status = self.pi_status
            if status is not None and status is not before:
                if status.calibration_id == wanted:
                    return "The capture unit has it too."
                if status.error and status.error != stale:
                    raise SetupRefused(f"the capture unit did not take it: {status.error}")
            remaining = deadline - loop.time()
            if remaining <= 0 or not self.pi_connected:
                said = f" It says: {status.error}" if status is not None and status.error else ""
                raise SetupRefused(f"the capture unit did not confirm the calibration.{said}")
            self._status_arrived.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._status_arrived.wait(), min(remaining, 1.0))

    # ------------------------------------------------------------------ lifetime

    async def start(self) -> None:
        for sink in self.sinks:
            await sink.start()
        if self.setup is not None:
            await self.setup.start()
        await self._update_ready()
        if self.cfg.service.host is not None or self.cfg.service.port is not None:
            log.warning(
                "[service] host and port are no longer used: this PC now connects to the "
                "capture unit, at [unit] host and port (%s)", self.unit_address,
            )  # fmt: skip
        self.unit_problem = "not connected yet"
        self._dialer = asyncio.create_task(self._dial(), name="unit-link")
        log.info(
            "connecting to the capture unit at %s, %s",
            self.unit_address,
            f"calibration '{self.calibration_id}'" if self.rig is not None else "NO CALIBRATION",
        )

    async def stop(self) -> None:
        await self.unit_update.stop()
        if self.setup is not None:
            await self.setup.stop()  # the Pi is told to leave setup mode
            with contextlib.suppress(ConnectionError, OSError):
                if self.pi_connected:
                    await self._pi.drain()
        if self._dialer is not None:
            self._dialer.cancel()
            await asyncio.gather(self._dialer, return_exceptions=True)
            self._dialer = None
        for task in list(self._tasks):
            task.cancel()
        self._pi_ready = False
        await self._update_ready()
        for sink in self.sinks:
            await sink.stop()

    # ------------------------------------------------------------------ shots

    async def handle_shot(self, bundle: ShotBundle) -> ShotResult | None:
        """Save, measure and pass on one shot. Returns None if it could not be measured."""
        received = time.perf_counter()
        shot_id = bundle.shot.shot_id
        loop = asyncio.get_running_loop()
        if self.cfg.service.save_shots:
            await loop.run_in_executor(None, self._save, bundle)

        result = None
        try:
            if not self.find_calibration():
                raise ShotRejected("there is no calibration yet: make one with the Setup page")
            # In a thread, so the connections stay served while the numbers are worked out.
            analysis = await loop.run_in_executor(
                None, analyse, bundle, self.rig, self.cfg, self.executor
            )
            result = analysis.result
        except ShotRejected as exc:
            log.warning("shot %s rejected: %s", shot_id, exc)
            if self.viewer is not None:
                self.viewer.shot_rejected(shot_id, str(exc))
        except Exception:
            log.exception("shot %s: the analysis failed", shot_id)
            if self.viewer is not None:
                self.viewer.shot_rejected(shot_id, "the analysis failed (see the service's log)")
        analysed = time.perf_counter()

        if result is not None:
            self.results.append(result)
            del self.results[:-50]
            ball = result.ball
            spin = "no spin"
            if ball.spin_rpm is not None:
                spin = f"spin {ball.total_spin_rpm:.0f} rpm, axis {ball.spin_axis_deg:+.1f} deg"
            if result.club is not None:
                club = result.club
                attack = "not measured"
                if club.attack_deg is not None:
                    attack = f"{club.attack_deg:+.1f} deg"
                spin += (
                    f"; club {club.speed_mps / MPS_PER_MPH:.1f} mph, path {club.path_deg:+.1f} deg,"
                    f" attack {attack}, face about {club.face_deg:+.1f} deg"
                )
            log.info(
                "shot %s: %.1f mph, launch %.1f deg, direction %+.1f deg, %s%s",
                shot_id, ball.speed_mph, ball.vla_deg, ball.hla_deg, spin,
                "" if result.quality.ok else f"  DOUBTFUL {result.quality.flags}",
            )  # fmt: skip
            if self.viewer is not None:
                self.viewer.shot_measured(result)
            if self.cfg.service.save_shots:
                await loop.run_in_executor(None, self._save_result, result)
            if result.quality.ok:
                for sink in self.sinks:
                    try:
                        await sink.send_shot(result)
                    except SinkError as exc:
                        log.error("shot %s not delivered to %s: %s", shot_id, sink.name, exc)
        log.info(
            "shot %s timing: analysis %.0f ms, total in service %.0f ms",
            shot_id,
            (analysed - received) * 1000,
            (time.perf_counter() - received) * 1000,
        )
        if self.on_result is not None:
            self.on_result(result, bundle)
        return result

    def _shot_path(self, shot_id: str, suffix: str) -> Path:
        directory = Path(self.cfg.service.shot_dir)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{_safe_name(shot_id)}{suffix}"

    def _save(self, bundle: ShotBundle) -> None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        bundle.shot.meta.setdefault("received_at", stamp)
        try:
            bundle.save(self._shot_path(bundle.shot.shot_id, ".kshot"))
        except OSError as exc:
            log.error("could not save shot %s: %s", bundle.shot.shot_id, exc)

    def _save_result(self, result: ShotResult) -> None:
        try:
            path = self._shot_path(result.shot_id, ".result.json")
            path.write_bytes(msgspec.json.format(msgspec.json.encode(result), indent=2))
        except OSError as exc:
            log.error("could not save the result of shot %s: %s", result.shot_id, exc)

    # ------------------------------------------------------------------ the Pi link

    def _on_club(self, club: ClubSelection) -> None:
        self.club = club
        log.info("club selected in the simulator: %s (%s)", club.name, club.id)
        if self.viewer is not None:
            self.viewer.set_club(club.name, club.id)
        for writer in list(self._peers):
            self._send(writer, self._set_mode())

    def _on_flight(self, data: dict) -> None:
        result = data.get("result")
        if self.viewer is not None and isinstance(result, dict):
            self.viewer.flight(result)

    def _set_mode(self) -> messages.SetMode:
        # The capture daemon picks the flash mode from the club (project notes 10.4).
        club = self.club
        return messages.SetMode(club=(club.id or club.name) if club else "", mode="")

    @staticmethod
    def _send(
        writer: asyncio.StreamWriter, message: messages.Message, payload: bytes = b""
    ) -> None:
        if not writer.is_closing():
            framing.write_frame(writer, message, payload)

    async def _update_ready(self) -> None:
        """Tell the simulator whether a shot can be taken: the Pi is ready and no shot
        is still being measured. Sent only when it changes."""
        ready = self._pi_ready and self._measuring == 0
        if self.viewer is not None:
            self.viewer.set_ready(ready, bool(self._peers))
        if ready == self._told_ready:
            return
        self._told_ready = ready
        for sink in self.sinks:
            try:
                await sink.set_ready(ready)
            except SinkError as exc:
                log.debug("%s: ready state not sent: %s", sink.name, exc)

    async def _measure(self, bundle: ShotBundle) -> None:
        try:
            await self.handle_shot(bundle)
        finally:
            self._measuring -= 1
            await self._update_ready()

    def _not_connected(self, why: str) -> None:
        if why != self.unit_problem:
            log.warning("capture unit at %s: %s", self.unit_address, why)
            self.unit_problem = why
            if self.setup is not None:
                self.setup.changed()

    async def _dial(self) -> None:
        """Connect to the capture unit, serve it, and connect again whenever it goes."""
        cfg = self.cfg.unit
        while True:
            try:
                async with asyncio.timeout(5.0):
                    reader, writer = await asyncio.open_connection(cfg.host, cfg.port)
            except TimeoutError:
                self._not_connected("no answer from it")
            except OSError as exc:
                self._not_connected(f"cannot reach it ({exc.strerror or exc})")
            else:
                await self._paired(reader, writer)
            await asyncio.sleep(cfg.reconnect_s)

    async def _paired(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Prove the pairing key, then serve the unit until the connection ends."""
        try:
            async with asyncio.timeout(5.0):
                await pairing.answer(reader, writer, self.cfg.unit.key)
        except pairing.PairingError as exc:
            self._not_connected(f"pairing refused: {exc}. Check [unit] key")
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            self._not_connected(
                "it did not complete pairing: the pairing key differs, or the unit's "
                "software is from before 2026-12-20"
            )
        else:
            self.unit_problem = ""
            await self._serve(reader, writer)  # closes the connection as it ends
            self._not_connected("the connection ended")
            return
        writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        log.info("capture daemon connected from %s", peer)
        self._peers.add(writer)
        try:
            hello, _ = await framing.read_frame(reader)
            if not isinstance(hello, messages.Hello):
                raise framing.FramingError(f"expected hello first, got {type(hello).__name__}")
            self.find_calibration()
            if hello.calibration_id != self.calibration_id:
                log.warning(
                    "the Pi reports calibration '%s' but '%s' is loaded here",
                    hello.calibration_id, self.calibration_id,
                )  # fmt: skip
            self._send(
                writer,
                messages.Hello(
                    software_version=SOFTWARE_VERSION,
                    camera_serials=[cam.serial for cam in self.rig.cameras] if self.rig else [],
                    calibration_id=self.calibration_id,
                ),
            )
            self._pi, self.pi_hello, self.pi_status = writer, hello, None
            if self.club is not None:
                self._send(writer, self._set_mode())
            if self.setup is not None:
                self.setup.pi_connected()
            await writer.drain()
            if self.viewer is not None:  # the page hears that the Pi is here
                self.viewer.set_ready(self._pi_ready and self._measuring == 0, True)

            while True:
                try:
                    async with asyncio.timeout(self.cfg.unit.silence_s):
                        message, payload = await framing.read_frame(reader)
                except TimeoutError:
                    log.warning(
                        "nothing from the capture daemon for %.0f s: taking it to be gone",
                        self.cfg.unit.silence_s,
                    )
                    break
                if isinstance(message, messages.Status):
                    self._pi_ready = message.ready
                    if writer is self._pi:
                        self.pi_status = message
                        self._status_arrived.set()
                        if self.setup is not None:
                            self.setup.pi_status(message)
                    await self._update_ready()
                elif isinstance(message, messages.Still):
                    if self.setup is not None and writer is self._pi:
                        self.setup.on_still(message, bytes(payload))
                elif isinstance(message, messages.Shot):
                    try:
                        bundle = ShotBundle.from_message(message, bytes(payload))
                    except BundleError as exc:
                        log.error("shot %s: bad bundle: %s", message.shot_id, exc)
                        continue
                    # Measured in the background, so the link stays served. Counted from
                    # this moment, so the simulator is not told "ready" while the shot it
                    # is about to receive is still being worked out.
                    self._measuring += 1
                    if self.viewer is not None:
                        self.viewer.shot_received(message.shot_id, message.mode)
                    await self._update_ready()
                    task = asyncio.create_task(self._measure(bundle))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                elif isinstance(message, messages.Replay):
                    if self.viewer is not None:
                        self.viewer.clip(message, bytes(payload))
                else:
                    log.debug("ignoring %s from the Pi", type(message).__name__)
        except (asyncio.IncompleteReadError, ConnectionError):
            log.info("capture daemon at %s disconnected", peer)
        except framing.FramingError as exc:
            log.error("closing the connection from %s: %s", peer, exc)
        finally:
            self._peers.discard(writer)
            writer.close()
            if writer is self._pi:
                self._pi = self.pi_hello = self.pi_status = None
                self._status_arrived.set()
                if self.setup is not None:
                    self.setup.pi_gone()
            if not self._peers:
                self._pi_ready = False
                await self._update_ready()


async def run(
    cfg: AnalysisConfig,
    rig: StereoRig | None,
    *,
    calibration: calibfile.Calibration | None = None,
    calibration_path: str | Path | None = None,
    stop: asyncio.Event | None = None,
    on_started: Callable[[AnalysisService], None] | None = None,
) -> None:
    """Run the service until cancelled, or until `stop` is set.

    `on_started` is called with the service once it is listening (the app that hosts
    it wants its replay page and its updater).
    """
    pool = start_workers(cfg.service.workers)
    viewer = window = None  # window: the task that opens the replay window
    if cfg.viewer.enabled:
        viewer = Viewer(cfg.viewer)
        try:
            await viewer.start()
        except OSError as exc:
            log.error(
                "no replay page: cannot listen on %s:%d (%s)",
                cfg.viewer.host, cfg.viewer.port, exc,
            )  # fmt: skip
            viewer = None
    service = AnalysisService(
        cfg,
        rig,
        build_sinks(cfg),
        executor=pool,
        viewer=viewer,
        calibration=calibration,
        calibration_path=calibration_path,
    )
    await service.start()
    if service.setup is not None:
        log.info("setup page at %ssetup", viewer.url)
    if viewer is not None and cfg.viewer.open_window:
        window = asyncio.create_task(viewer.ensure_window(), name="replay-window")
    try:
        if on_started is not None:
            on_started(service)
        await (stop or asyncio.Event()).wait()
    finally:
        if window is not None:
            window.cancel()
        await service.stop()
        if viewer is not None:
            await viewer.stop()  # the replay window closes itself when told of this
        if pool is not None:
            pool.shutdown(cancel_futures=True)
