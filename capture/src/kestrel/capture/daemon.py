"""The capture daemon (project notes 10.7).

Threads:
    one per camera   read frames, number them, copy them into that camera's ring
    one processing   runs the BallMonitor over each trigger index once both cameras
                     have it
    controller-rx    inside ControllerClient: replies and telemetry from the board
The asyncio loop in the main thread owns everything slow or occasional: the link to
the PC, status reports, mode changes and restarting the trigger train.

Frame numbering: the trigger train is always started from stopped, with the cameras
already waiting, so the first frame each camera delivers is trigger 0 (see
FrameIndexer). The board's telemetry says which triggers each camera really exposed;
a frame numbered as one the board says was never exposed means the numbering has
slipped, and the train is restarted.
"""

import asyncio
import contextlib
import logging
import threading
import time
from collections import deque
from datetime import UTC, datetime

from kestrel.protocol import calibfile, messages
from kestrel.protocol import controller as wire

from .clip import build_clip, clip_indices
from .config import CaptureConfig, ModeConfig
from .controller import ControllerClient, ControllerError
from .geometry import camera_views
from .interfaces import Hardware
from .link import PcLink
from .monitor import BallMonitor, Disturbed, Event, ShotCaptured, StatusChanged
from .record import Recorder, snapshot
from .ring import FrameIndexer, FrameRing, TelemetryLog

log = logging.getLogger(__name__)

SOFTWARE_VERSION = "kestrel-capture 0.1.0"


class HardwareMismatch(RuntimeError):
    """The cameras that were opened are not the ones the calibration file describes."""


def choose_mode(cfg: ModeConfig, club: str, mode: str, current: str) -> str:
    """The flash mode for what the PC asked: an explicit mode wins, then the club."""
    if mode in messages.MODES:
        return mode
    name = club.strip().upper()
    if name in {c.upper() for c in cfg.putt_clubs}:
        return messages.MODE_PUTT
    if name in {c.upper() for c in cfg.single_flash_clubs}:
        return messages.MODE_SINGLE
    return messages.MODE_DOUBLE if name else current


class CaptureDaemon:
    def __init__(
        self,
        cfg: CaptureConfig,
        hardware: Hardware,
        calibration: calibfile.Calibration,
        *,
        shot_prefix: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.hardware = hardware
        self.calibration = calibration
        self.calibration_id = calibration.calibration_id
        self.views = camera_views(calibration)
        for camera, view, cal in zip(
            hardware.cameras, self.views, calibration.cameras, strict=True
        ):
            if camera.serial != view.serial:
                raise HardwareMismatch(
                    f"camera {camera.serial} is connected where the calibration "
                    f"'{self.calibration_id}' expects {view.serial}"
                )
            if (camera.offset_y, camera.height) != (cal.strip_offset_y, cal.strip_height):
                raise HardwareMismatch(
                    f"camera {camera.serial} captures rows {camera.offset_y}+{camera.height}, "
                    f"the calibration says {cal.strip_offset_y}+{cal.strip_height}"
                )

        self.mode = cfg.modes.default
        period_ns = round(cfg.timing.period_us * 1000)
        capacity = max(64, round(cfg.hardware.ring_seconds * 1e9 / period_ns))
        self.rings = tuple(FrameRing(capacity, c.height, c.width) for c in hardware.cameras)
        self.indexers = (FrameIndexer(period_ns), FrameIndexer(period_ns))
        self.telemetry = TelemetryLog()
        prefix = shot_prefix or datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        self.monitor = BallMonitor(
            self.rings,
            self.views,
            cfg,
            self.telemetry,
            calibration_id=self.calibration_id,
            shot_prefix=prefix,
        )
        self.controller: ControllerClient | None = None
        self.link: PcLink | None = None
        self.last_shots: deque = deque(maxlen=max(1, cfg.shot.keep_last))
        self.recorder = Recorder(cfg.record)
        self._recording: asyncio.Task | None = None
        self._clip: asyncio.Task | None = None
        self.clips_sent = 0
        self._disturbances = 0
        # Called in the asyncio loop with every monitor event, before it is acted on.
        self.on_event = None

        # Counters, for status reports, logs and tests.
        self.frames_processed = 0
        self.frames_received = [0, 0]
        self.max_lag = 0  # most frames the processing has been behind the cameras
        self.shots_captured = 0
        self.shots_sent = 0
        self.resyncs = 0
        self.fault_flags = 0
        self.fault_latched = False
        self.fps = 0.0

        self._next = 0
        self._draining = True
        self._index_conflict = False
        self._last_frame_ns = [0, 0]
        self._stopping = threading.Event()
        self._frame_arrived = threading.Condition()
        self._process_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._events: asyncio.Queue | None = None
        self._stop_requested: asyncio.Event | None = None
        self._resync_lock: asyncio.Lock | None = None

    # ------------------------------------------------------------------ counters

    @property
    def dropped_frames(self) -> int:
        return sum(i.dropped + i.missed for i in self.indexers)

    def stats(self) -> dict:
        return {
            "frames": list(self.frames_received),
            "processed": self.frames_processed,
            "dropped": [i.dropped for i in self.indexers],
            "missed_triggers": [i.missed for i in self.indexers],
            "confused": [i.confused for i in self.indexers],
            "max_lag_frames": self.max_lag,
            "shots": self.shots_captured,
            "shots_sent": self.shots_sent,
            "false_alarms": self.monitor.false_alarms,
            "resyncs": self.resyncs,
            "controller_packet_errors": self.controller.packet_errors if self.controller else 0,
        }

    # ------------------------------------------------------------------ camera threads

    def _acquire(self, cam: int) -> None:
        camera = self.hardware.cameras[cam]
        ring, indexer = self.rings[cam], self.indexers[cam]
        timeout = self.cfg.hardware.camera_timeout_s
        while not self._stopping.is_set():
            try:
                frame = camera.read(timeout)
            except Exception:
                log.exception("camera %s failed", camera.serial)
                self._stopping.wait(1.0)
                continue
            if frame is None:
                continue
            self._last_frame_ns[cam] = time.monotonic_ns()
            if self._draining:
                continue  # left over from before the triggers were stopped
            ring.write(indexer.index(frame.frame_id, frame.timestamp_ns), frame)
            self.frames_received[cam] += 1
            with self._frame_arrived:
                self._frame_arrived.notify()

    def _work_ready(self) -> bool:
        if self._draining:
            return False
        latest = [ring.latest for ring in self.rings]
        if min(latest) >= self._next:
            return True
        # One camera has stopped delivering: do not wait for it for ever.
        return max(latest) - self._next > self.cfg.hardware.max_camera_lag_frames

    def _process(self) -> None:
        while not self._stopping.is_set():
            with self._frame_arrived:
                if not self._frame_arrived.wait_for(self._work_ready, timeout=0.05):
                    continue
            with self._process_lock:
                if not self._work_ready():
                    continue  # the train was restarted meanwhile
                index = self._next
                events = self.monitor.process(index)
                self._next = index + 1
                self.frames_processed += 1
                lag = max(ring.latest for ring in self.rings) - index
                if lag > self.max_lag:
                    self.max_lag = lag
            if events:
                self._emit(events)

    def _emit(self, events: list[Event]) -> None:
        for event in events:
            self._loop.call_soon_threadsafe(self._events.put_nowait, event)

    def _on_telemetry(self, records) -> None:
        if self._draining:
            return
        for record in records:
            delays = (
                wire.ticks_to_us(record.cam1_delay_ticks),
                wire.ticks_to_us(record.cam2_delay_ticks),
            )
            self.telemetry.add(record.frame_counter, delays, record.strobe_peak_adc)
            for cam, delay in enumerate(delays):
                if delay is None and self.rings[cam].has(record.frame_counter):
                    # A frame is numbered as a trigger this camera never exposed.
                    self._index_conflict = True

    # ------------------------------------------------------------------ trigger train

    def _restart_triggers(self, mode: str) -> None:
        """Stop, throw away what is in flight, and start again from frame 0 in `mode`."""
        hw = self.cfg.hardware
        board = self.controller
        timing = self.cfg.timing.timing(mode)
        self._draining = True
        board.stop_triggers()
        quiet_ns = round(hw.drain_quiet_s * 1e9)
        give_up = time.monotonic() + 2.0
        while time.monotonic_ns() - max(self._last_frame_ns) < quiet_ns:
            if time.monotonic() > give_up:
                log.warning("frames are still arriving 2 s after the triggers were stopped")
                break
            time.sleep(hw.drain_quiet_s / 4)
        with self._process_lock:
            for ring, indexer in zip(self.rings, self.indexers, strict=True):
                ring.clear()
                indexer.reset(round(timing.period_us * 1000))
            self.telemetry.clear()
            self._next = 0
            self._index_conflict = False
            self.mode = mode
            events = self.monitor.reset(mode, timing)
        self._emit(events)
        board.set_timing(timing, mode)
        board.arm()
        self._draining = False
        board.start_triggers()
        self.resyncs += 1
        log.info(
            "triggers running: %s flash, period %.0f us (%.0f fps)",
            mode,
            timing.period_us,
            1e6 / timing.period_us,
        )

    async def _resync(self, mode: str) -> None:
        async with self._resync_lock:
            try:
                await asyncio.to_thread(self._restart_triggers, mode)
            except ControllerError as exc:
                log.error("could not restart the triggers: %s", exc)
            await self._send_status()

    # ------------------------------------------------------------------ PC link

    def _hello(self) -> messages.Hello:
        return messages.Hello(
            software_version=SOFTWARE_VERSION,
            camera_serials=[camera.serial for camera in self.hardware.cameras],
            calibration_id=self.calibration_id,
        )

    def _status(self, ready: bool, ball_detected: bool) -> messages.Status:
        return messages.Status(
            ready=ready and not self.fault_latched,
            ball_detected=ball_detected,
            fps=round(self.fps, 1),
            dropped_frames=self.dropped_frames,
            controller_faults=self.fault_flags,
            mode=self.mode,
        )

    async def _send_status(self, event: StatusChanged | None = None) -> None:
        ready = self.monitor.ready if event is None else event.ready
        seen = self.monitor.ball_detected if event is None else event.ball_detected
        await self.link.send(self._status(ready, seen))

    async def _on_connect(self, peer: messages.Hello) -> None:
        if peer.calibration_id and peer.calibration_id != self.calibration_id:
            log.warning(
                "the analysis service has calibration '%s', this unit has '%s': "
                "its shots will be flagged",
                peer.calibration_id,
                self.calibration_id,
            )
        await self._send_status()

    async def _on_message(self, message: messages.Message) -> None:
        if isinstance(message, messages.SetMode):
            mode = choose_mode(self.cfg.modes, message.club, message.mode, self.mode)
            log.info("club '%s' -> %s flash", message.club, mode)
            if mode != self.mode:
                await self._resync(mode)
        elif isinstance(message, messages.Config):
            if message.values.get("clear_fault"):
                await self._clear_fault()
        else:
            log.debug("ignoring %s from the analysis service", type(message).__name__)

    async def _clear_fault(self) -> None:
        log.warning("clearing the control board's fault and restarting the triggers")
        try:
            await asyncio.to_thread(self.controller.clear_fault)
        except ControllerError as exc:
            log.error("could not clear the fault: %s", exc)
            return
        self.fault_latched = False
        await self._resync(self.mode)

    async def _dispatch(self) -> None:
        """Act on what the processing thread saw."""
        while True:
            event = await self._events.get()
            if self.on_event is not None:
                self.on_event(event)
            if isinstance(event, StatusChanged):
                log.info(
                    "%s",
                    "ready: ball at rest"
                    if event.ready
                    else (
                        "ball seen, waiting for it to settle" if event.ball_detected else "no ball"
                    ),
                )
                await self._send_status(event)
            elif isinstance(event, ShotCaptured):
                await self._deliver(event)
                self._film(event)
                self._record(
                    "shot", event.bundle.shot.shot_id, event.impact_index, event.closed_index
                )
            elif isinstance(event, Disturbed):
                log.info("no shot: %s (frame %d)", event.reason, event.impact_index)
                self._disturbances += 1
                name = f"{self.monitor.shot_prefix}-disturbed-{self._disturbances:04d}"
                latest = max(ring.latest for ring in self.rings)
                self._record("disturbed", name, event.impact_index, latest, event.reason)

    def _record(self, kind: str, name: str, impact: int, closed: int, reason: str = "") -> None:
        """Keep the raw frames around an event, if recording is on. Does not wait for the disk."""
        if not self.recorder.wants(kind):
            return
        if self._recording is not None and not self._recording.done():
            log.warning(
                "raw frames of %s not kept: the last recording is still being written", name
            )
            return
        timing = self.monitor.timing
        first, last = self.recorder.window(self.rings, impact, closed, timing.period_us)
        about = {
            "name": name,
            "kind": kind,
            "reason": reason,
            "software_version": SOFTWARE_VERSION,
            "mode": self.mode,
            "timing": timing,
            "timing_config": self.cfg.timing,
            "impact_index": impact,
            "closed_index": closed,
            "calibration": self.calibration,
        }

        def work() -> None:
            try:
                recording = snapshot(
                    self.rings, self.hardware.cameras, self.telemetry, first, last, **about
                )
                self.recorder.save(recording)
            except Exception:
                log.exception("raw recording of %s failed", name)

        self._recording = asyncio.create_task(asyncio.to_thread(work), name="recording")

    def _film(self, event: ShotCaptured) -> None:
        """Send the replay clip of a shot, after the shot itself. Does not wait for it."""
        cfg = self.cfg.clip
        if not cfg.enabled or not self.link.connected:
            return
        if self._clip is not None and not self._clip.done():
            log.warning("no replay clip of this shot: the last one is still being made")
            return
        camera = min(max(cfg.camera, 0), len(self.rings) - 1)
        ring, view = self.rings[camera], self.views[camera]
        shot_id = event.bundle.shot.shot_id
        period_us = event.bundle.shot.timing.period_us
        impact, closed = event.impact_index, event.closed_index
        last = clip_indices(impact, closed, cfg)[0][-1]

        async def work() -> None:
            # The club is still going through when the ball has gone: wait for it.
            deadline = time.monotonic() + cfg.wait_s
            while ring.latest < last and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            try:
                clip = await asyncio.to_thread(
                    build_clip,
                    ring,
                    view,
                    cfg,
                    shot_id=shot_id,
                    camera=camera,
                    impact=impact,
                    closed=closed,
                    period_us=period_us,
                )
            except Exception:
                log.exception("replay clip of %s failed", shot_id)
                return
            if clip is None:
                log.warning("no replay clip of %s: its frames are no longer held", shot_id)
            elif await self.link.send(*clip):
                self.clips_sent += 1
                log.debug(
                        "replay clip of %s: %d frames of %d x %d, %.0f kB",
                        shot_id, clip[0].n_frames, clip[0].width, clip[0].height,
                        len(clip[1]) / 1024,
                    )  # fmt: skip

        self._clip = asyncio.create_task(work(), name="clip")

    async def _deliver(self, event: ShotCaptured) -> None:
        bundle = event.bundle
        self.shots_captured += 1
        self.last_shots.append(bundle)
        info = self.rings[0].info(event.impact_index)
        sent = await self.link.send(bundle.shot, bundle.payload)
        self.shots_sent += int(sent)
        crops = sum(len(f.crops) for cam in bundle.shot.cameras for f in cam.frames)
        since = (
            "" if info is None else f", {(time.monotonic_ns() - info[2]) / 1e6:.0f} ms after impact"
        )
        log.info(
            "shot %s: impact at frame %d, %d crops, %.0f kB, %s%s",
            bundle.shot.shot_id,
            event.impact_index,
            crops,
            len(bundle.payload) / 1024,
            "sent" if sent else "NOT sent (no connection to the analysis service)",
            since,
        )

    async def _housekeeping(self) -> None:
        interval = self.cfg.link.status_interval_s
        before, at = sum(self.frames_received), time.monotonic()
        while True:
            await asyncio.sleep(interval)
            now, total = time.monotonic(), sum(self.frames_received)
            self.fps = (total - before) / 2 / max(now - at, 1e-6)
            before, at = total, now
            try:
                status = await asyncio.to_thread(self.controller.status)
            except ControllerError as exc:
                log.error("control board: %s", exc)
                status = None
            if status is not None:
                self.fault_flags = int(status.fault_flags)
                if status.state is wire.State.FAULT and not self.fault_latched:
                    self.fault_latched = True
                    log.error(
                        "the control board has latched a fault (%s); the strobe is off",
                        wire.Fault(status.fault_flags).name or hex(status.fault_flags),
                    )
                    if self.cfg.hardware.auto_clear_faults:
                        await self._clear_fault()
            if self._index_conflict:
                log.warning("frame numbering no longer matches the control board; restarting")
                await self._resync(self.mode)
            await self._send_status()
            log.debug("%s", self.stats())

    # ------------------------------------------------------------------ lifetime

    def stop(self) -> None:
        """Ask run() to finish. Safe from any thread."""
        if self._loop is not None and self._stop_requested is not None:
            self._loop.call_soon_threadsafe(self._stop_requested.set)

    async def run(self) -> None:
        """Run until stop() is called or the task is cancelled."""
        hw = self.cfg.hardware
        self._loop = asyncio.get_running_loop()
        self._events = asyncio.Queue()
        self._stop_requested = asyncio.Event()
        self._resync_lock = asyncio.Lock()
        self.controller = ControllerClient(
            self.hardware.controller,
            timeout_s=hw.controller_timeout_s,
            on_telemetry=self._on_telemetry,
        )
        self.link = PcLink(
            self.cfg.link, self._hello, on_message=self._on_message, on_connect=self._on_connect
        )
        tasks: list[asyncio.Task] = []
        try:
            pong = await asyncio.to_thread(self.controller.ping)
            status = await asyncio.to_thread(self.controller.status)
            log.info(
                "control board: firmware %d.%d.%d, %.1f V in, %.2f V rail",
                pong.fw_major,
                pong.fw_minor,
                pong.fw_patch,
                status.vin_mv / 1000,
                status.v5_mv / 1000,
            )
            if status.fault_flags:
                # Starting the daemon is a deliberate act, so begin with a clean slate.
                log.warning("clearing faults left on the control board: 0x%02X", status.fault_flags)
                await asyncio.to_thread(self.controller.clear_fault)
            for camera in self.hardware.cameras:
                camera.start()
            self._threads = [
                threading.Thread(target=self._acquire, args=(0,), name="camera-0", daemon=True),
                threading.Thread(target=self._acquire, args=(1,), name="camera-1", daemon=True),
                threading.Thread(target=self._process, name="processing", daemon=True),
            ]
            for thread in self._threads:
                thread.start()
            tasks = [
                asyncio.create_task(self.link.run(), name="pc-link"),
                asyncio.create_task(self._dispatch(), name="dispatch"),
            ]
            await self._resync(self.mode)
            tasks.append(asyncio.create_task(self._housekeeping(), name="housekeeping"))
            stop = asyncio.create_task(self._stop_requested.wait(), name="stop")
            done, _ = await asyncio.wait([stop, *tasks], return_when=asyncio.FIRST_COMPLETED)
            stop.cancel()
            for task in done:
                if task is not stop and task.exception() is not None:
                    raise task.exception()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._stopping.set()
            self._draining = True
            with contextlib.suppress(ControllerError):
                await asyncio.to_thread(self.controller.stop_triggers)
            for camera in self.hardware.cameras:
                with contextlib.suppress(Exception):
                    camera.stop()
            for thread in self._threads:
                await asyncio.to_thread(thread.join, 2.0)
            if self._clip is not None:
                self._clip.cancel()
            for pending in (self._recording, self._clip):
                if pending is not None:
                    await asyncio.gather(pending, return_exceptions=True)
            self.controller.close()
