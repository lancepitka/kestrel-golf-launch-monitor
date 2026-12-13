"""The analysis service (project notes 10.9): the program that runs on the golf sim PC.

It listens for the capture daemon on the Pi, and for each shot bundle that arrives it
saves the bundle, measures the shot and passes the result to the golf simulator. The
other way, it tells the simulator whether the launch monitor is ready, and tells the
Pi which club the player has selected.
"""

import asyncio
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
from kestrel.protocol import calibfile, framing, messages
from kestrel.protocol.bundle import BundleError, ShotBundle
from kestrel.protocol.result import MPS_PER_MPH, ShotResult

from .config import AnalysisConfig
from .pipeline import ShotRejected, analyse
from .sinks.base import ClubSelection, ShotSink, SinkError
from .sinks.gspro import GSProSink
from .sinks.opengolfsim import OpenGolfSimSink
from .viewer import Viewer

log = logging.getLogger(__name__)

SOFTWARE_VERSION = "0.1.0"


def load_rig(path: str | Path) -> StereoRig:
    """The stereo rig from a calibration file, with a pointer to the fix if it is missing."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"no calibration file at {path}. For a simulated rig, write one with "
            f"`kestrel-sim calibration --out {path}`."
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
    pool = ProcessPoolExecutor(max_workers=count)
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
        rig: StereoRig,
        sinks: list[ShotSink],
        *,
        executor: Executor | None = None,
        on_result: Callable[[ShotResult | None, ShotBundle], None] | None = None,
        viewer: Viewer | None = None,
    ) -> None:
        self.cfg = cfg
        self.rig = rig
        self.sinks = sinks
        self.executor = executor
        self.on_result = on_result
        self.viewer = viewer  # the replay page, if there is one; started and stopped by the caller
        self.club: ClubSelection | None = None
        self.results: list[ShotResult] = []
        self._server: asyncio.Server | None = None
        self._peers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()
        self._pi_ready = False
        self._measuring = 0  # shots received and not yet dealt with
        self._told_ready: bool | None = None
        for sink in sinks:
            sink.on_club = self._on_club
            if viewer is not None and getattr(sink, "on_result", self) is None:
                sink.on_result = self._on_flight  # what the simulator made of a shot

    @property
    def port(self) -> int:
        """The port actually bound (useful when the config asks for port 0)."""
        if self._server is None:
            raise RuntimeError("the service has not been started")
        return self._server.sockets[0].getsockname()[1]

    async def start(self) -> None:
        for sink in self.sinks:
            await sink.start()
        await self._update_ready()
        self._server = await asyncio.start_server(
            self._serve, self.cfg.service.host, self.cfg.service.port
        )
        log.info(
            "listening for the capture daemon on %s:%d, calibration '%s'",
            self.cfg.service.host, self.port, self.rig.calibration_id,
        )  # fmt: skip

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for writer in list(self._peers):
                writer.close()
            await self._server.wait_closed()
            self._server = None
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
    def _send(writer: asyncio.StreamWriter, message: messages.Message) -> None:
        if not writer.is_closing():
            framing.write_frame(writer, message)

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

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        log.info("capture daemon connected from %s", peer)
        self._peers.add(writer)
        try:
            hello, _ = await framing.read_frame(reader)
            if not isinstance(hello, messages.Hello):
                raise framing.FramingError(f"expected hello first, got {type(hello).__name__}")
            if hello.calibration_id and hello.calibration_id != self.rig.calibration_id:
                log.warning(
                    "the Pi reports calibration '%s' but '%s' is loaded here",
                    hello.calibration_id, self.rig.calibration_id,
                )  # fmt: skip
            self._send(
                writer,
                messages.Hello(
                    software_version=SOFTWARE_VERSION,
                    camera_serials=[cam.serial for cam in self.rig.cameras],
                    calibration_id=self.rig.calibration_id,
                ),
            )
            if self.club is not None:
                self._send(writer, self._set_mode())
            await writer.drain()
            if self.viewer is not None:  # the page hears that the Pi is here
                self.viewer.set_ready(self._pi_ready and self._measuring == 0, True)

            while True:
                message, payload = await framing.read_frame(reader)
                if isinstance(message, messages.Status):
                    self._pi_ready = message.ready
                    await self._update_ready()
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
            if not self._peers:
                self._pi_ready = False
                await self._update_ready()


async def run(cfg: AnalysisConfig, rig: StereoRig) -> None:
    """Run the service until cancelled."""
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
    service = AnalysisService(cfg, rig, build_sinks(cfg), executor=pool, viewer=viewer)
    await service.start()
    if viewer is not None and cfg.viewer.open_window:
        window = asyncio.create_task(viewer.ensure_window(), name="replay-window")
    try:
        await asyncio.Event().wait()
    finally:
        if window is not None:
            window.cancel()
        await service.stop()
        if viewer is not None:
            await viewer.stop()  # the replay window closes itself when told of this
        if pool is not None:
            pool.shutdown(cancel_futures=True)
