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

Setup mode (setup.py): when the PC's Setup page asks, shots stop, the cameras deliver
the full sensor, the triggers run slowly and stills go to the PC. The PC can also send
a new calibration, which is stored and used from then on. With no calibration file at
all the daemon starts anyway and waits in that state for the Setup page.

Lights (lights.py): the laser and the red and green LED strips follow every status
report: red while no ball is ready, green once one is.

Updates (update.py): the PC can send a new release of this software. It is installed
beside the running one, and the daemon then stops for the launcher to start it.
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
from kestrel.protocol.version import __version__

from .clip import build_clip, clip_indices
from .config import CaptureConfig, ModeConfig
from .controller import ControllerClient, ControllerError
from .geometry import camera_views
from .interfaces import Hardware
from .lights import OFF, Lights, NoLights, light_state
from .link import PcLink
from .monitor import BallMonitor, Disturbed, Event, ShotCaptured, StatusChanged
from .record import Recorder, snapshot
from .ring import FrameIndexer, FrameRing, TelemetryLog
from .setup import (
    SETUP_MODE,
    SetupError,
    Stills,
    order_cameras,
    read_calibration,
    set_region,
    setup_timing,
    still_message,
)
from .update import UpdateError, UpdateReceiver

log = logging.getLogger(__name__)

SOFTWARE_VERSION = f"kestrel-capture {__version__}"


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
        calibration: calibfile.Calibration | None,
        *,
        shot_prefix: str | None = None,
        lights: Lights | None = None,
    ) -> None:
        self.cfg = cfg
        self.hardware = hardware
        # The laser and the LED strips. Whoever passes them in closes them.
        self.lights: Lights = lights if lights is not None else NoLights()
        self.mode = cfg.modes.default
        period_ns = round(cfg.timing.period_us * 1000)
        self.indexers = (FrameIndexer(period_ns), FrameIndexer(period_ns))
        self.telemetry = TelemetryLog()
        self._shot_prefix = shot_prefix or datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        self._adoptions = 0
        # Everything below depends on the calibration, and is rebuilt by _adopt when
        # the PC installs another. None of it exists while there is no calibration.
        self.calibration: calibfile.Calibration | None = None
        self.calibration_id = ""
        self.views: tuple = ()
        self.rings: tuple[FrameRing, ...] = ()
        self.monitor: BallMonitor | None = None
        self._built_for: calibfile.Calibration | None = None  # what the monitor was built for
        if calibration is not None and hardware.setup_only:
            # Kept for the PC to compare with its own. Nothing is watched for.
            self.calibration, self.calibration_id = calibration, calibration.calibration_id
        elif calibration is not None:
            self._adopt(calibration)

        # Setup mode.
        self.stills = Stills()
        self.stills_sent = 0
        self.setup_error = ""  # why the last setup request could not be carried out
        self._setup = False
        self._setup_rate_hz = 4.0
        self._setup_timing = setup_timing(cfg)
        self._board_status: wire.Status | None = None
        self._firmware = ""
        # A release sent by the PC. When one has been installed, run() ends and
        # `restart_requested` tells whoever started the daemon to start it again.
        self.updates = UpdateReceiver.from_environment()
        self.restart_requested = False
        # The camera threads hold their camera's lock while they read a frame and put
        # it away. Whoever changes the cameras or the rings takes both.
        self._camera_locks = (threading.Lock(), threading.Lock())
        self._cameras_held = False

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

    # ------------------------------------------------------------------ calibration

    def _adopt(self, calibration: calibfile.Calibration) -> None:
        """Build everything that depends on the calibration. The cameras must already
        deliver its strips, and no frame may be on its way through the daemon."""
        cfg, cameras = self.cfg, self.hardware.cameras
        views = camera_views(calibration)
        for camera, view, cal in zip(cameras, views, calibration.cameras, strict=True):
            if camera.serial != view.serial:
                raise HardwareMismatch(
                    f"camera {camera.serial} is connected where the calibration "
                    f"'{calibration.calibration_id}' expects {view.serial}"
                )
            if (camera.offset_y, camera.height) != (cal.strip_offset_y, cal.strip_height):
                raise HardwareMismatch(
                    f"camera {camera.serial} captures rows {camera.offset_y}+{camera.height}, "
                    f"the calibration says {cal.strip_offset_y}+{cal.strip_height}"
                )
        self.calibration = calibration
        self.calibration_id = calibration.calibration_id
        self.views = views
        shapes = [(camera.height, camera.width) for camera in cameras]
        if [ring.pixels.shape[1:] for ring in self.rings] == shapes:
            for ring in self.rings:
                ring.clear()
        else:
            period_ns = round(cfg.timing.period_us * 1000)
            capacity = max(64, round(cfg.hardware.ring_seconds * 1e9 / period_ns))
            self.rings = ()  # let go of the old ones first: they are large
            self.rings = tuple(FrameRing(capacity, height, width) for height, width in shapes)
        self.telemetry.clear()
        # Shot numbers begin again with each calibration, so the name says which.
        prefix = self._shot_prefix
        if self._adoptions:
            prefix = f"{prefix}-c{self._adoptions + 1}"
        self._adoptions += 1
        self.monitor = BallMonitor(
            self.rings,
            self.views,
            cfg,
            self.telemetry,
            calibration_id=self.calibration_id,
            shot_prefix=prefix,
        )
        self._built_for = calibration

    @property
    def state(self) -> str:
        if self._setup:
            return messages.STATE_SETUP
        if self.hardware.setup_only:
            return messages.STATE_NO_BOARD
        return messages.STATE_CAPTURE if self.monitor is not None else messages.STATE_UNCALIBRATED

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
            "false_alarms": self.monitor.false_alarms if self.monitor else 0,
            "resyncs": self.resyncs,
            "controller_packet_errors": self.controller.packet_errors if self.controller else 0,
        }

    def health(self) -> dict:
        """What the Setup page's health panel shows of this end (Status.stats)."""
        s = self.stats()
        out = {
            "cameras": [
                {
                    "serial": camera.serial,
                    "rows": [camera.offset_y, camera.height],
                    "frames": s["frames"][index] + self.stills.frames[index],
                    "lost": s["dropped"][index] + s["missed_triggers"][index],
                }
                for index, camera in enumerate(self.hardware.cameras)
            ],
            "most_behind_frames": s["max_lag_frames"],
            "trigger_restarts": s["resyncs"],
            "shots": s["shots"],
            "false_alarms": s["false_alarms"],
            "board_packet_errors": s["controller_packet_errors"],
            "firmware": self._firmware,
            "placement_mm": self.cfg.ready.placement_mm,  # the page draws the ready zone
        }
        fixed = getattr(self.hardware, "fixed_strips", None)
        if fixed:  # cameras that can deliver only these strips: a solve must keep them
            out["fixed_strips"] = dict(fixed)
        board = self._board_status
        if self.hardware.setup_only:
            out["no_board"] = True
        elif board is not None:
            out["board"] = {
                "state": board.state.name.lower(),
                "vin_v": round(board.vin_mv / 1000, 2),
                "v5_v": round(board.v5_mv / 1000, 2),
                "temperature_c": round(board.temperature_dc / 10, 1),
                "faults": [fault.name for fault in wire.Fault if fault & board.fault_flags],
            }
        return out

    # ------------------------------------------------------------------ camera threads

    def _acquire(self, cam: int) -> None:
        timeout = self.cfg.hardware.camera_timeout_s
        lock = self._camera_locks[cam]
        while not self._stopping.is_set():
            if self._cameras_held:  # the cameras are being changed: keep off them
                self._stopping.wait(0.005)
                continue
            failed = stored = False
            with lock:
                camera = self.hardware.cameras[cam]
                try:
                    frame = camera.read(timeout)
                except Exception:
                    log.exception("camera %s failed", camera.serial)
                    frame, failed = None, True
                if frame is not None:
                    self._last_frame_ns[cam] = time.monotonic_ns()
                    if self._setup:
                        self.stills.offer(cam, frame)
                    elif not self._draining and self.rings:  # or it is left over from a stop
                        ring = self.rings[cam]
                        if frame.image.shape == ring.pixels.shape[1:]:
                            index = self.indexers[cam].index(frame.frame_id, frame.timestamp_ns)
                            ring.write(index, frame)
                            self.frames_received[cam] += 1
                            stored = True
            if failed:
                self._stopping.wait(1.0)
            elif stored:
                with self._frame_arrived:
                    self._frame_arrived.notify()

    @contextlib.contextmanager
    def _cameras_parked(self):
        """Keep both camera threads off the cameras and the rings while they change."""
        self._cameras_held = True
        try:
            with self._camera_locks[0], self._camera_locks[1]:
                yield
        finally:
            self._cameras_held = False

    def _work_ready(self) -> bool:
        if self._draining or not self.rings:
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
            self.telemetry.add(record.frame_counter, delays, record.strobe_adc())
            for cam, delay in enumerate(delays):
                if delay is None and self.rings[cam].has(record.frame_counter):
                    # A frame is numbered as a trigger this camera never exposed.
                    self._index_conflict = True

    # ------------------------------------------------------------------ trigger train

    def _stop_triggers(self) -> None:
        """Stop the train and wait until no more frames are on their way."""
        hw = self.cfg.hardware
        self._draining = True
        self.controller.stop_triggers()
        quiet_ns = round(hw.drain_quiet_s * 1e9)
        give_up = time.monotonic() + 2.0
        while time.monotonic_ns() - max(self._last_frame_ns) < quiet_ns:
            if time.monotonic() > give_up:
                log.warning("frames are still arriving 2 s after the triggers were stopped")
                break
            time.sleep(hw.drain_quiet_s / 4)

    def _restart_triggers(self, mode: str) -> None:
        """Stop, throw away what is in flight, and start again from frame 0 in `mode`."""
        board = self.controller
        timing = self.cfg.timing.timing(mode)
        self._stop_triggers()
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
            if self.state != messages.STATE_CAPTURE:
                self.mode = mode  # used when shots are being watched for again
            else:
                try:
                    await asyncio.to_thread(self._restart_triggers, mode)
                except ControllerError as exc:
                    log.error("could not restart the triggers: %s", exc)
            await self._send_status()

    # ------------------------------------------------------------------ setup mode

    def _set_regions(self, full_sensor: bool, calibration: calibfile.Calibration | None) -> None:
        """Every camera to the full sensor, or to its capture strip. Triggers stopped."""
        with self._cameras_parked():
            cameras = self.hardware.cameras
            if not full_sensor:
                cameras = order_cameras(cameras, calibration)
            for camera in cameras:
                camera.stop()
            try:
                for index, camera in enumerate(cameras):
                    if full_sensor:
                        set_region(camera, self.cfg.camera.sensor_height, 0)
                    else:
                        cal = calibration.cameras[index]
                        set_region(camera, cal.strip_height, cal.strip_offset_y)
            finally:
                for camera in cameras:
                    camera.start()
            self.hardware.cameras = cameras

    def _begin_setup(self) -> None:
        board = self.controller
        self._stop_triggers()
        if self.monitor is not None:
            with self._process_lock:
                self._emit(self.monitor.reset(self.mode, self.cfg.timing.timing(self.mode)))
        self._set_regions(True, None)
        self.stills.reset()
        self._setup_timing = setup_timing(self.cfg)
        board.set_timing(self._setup_timing, SETUP_MODE)
        board.arm()
        self._setup = True
        board.start_triggers()
        log.info(
            "setup mode: the full sensor at %.0f frames a second, no shots",
            1e6 / self._setup_timing.period_us,
        )

    def _use(self, calibration: calibfile.Calibration) -> None:
        """Put the cameras on this calibration's strips and watch for shots with it."""
        self._stop_triggers()
        self._setup = False
        self._set_regions(False, calibration)
        with self._cameras_parked(), self._process_lock:
            self._next = 0
            if self._built_for is not calibration:
                self._adopt(calibration)
        self._restart_triggers(self.mode)

    def _end_setup(self) -> None:
        self._stop_triggers()
        self._setup = False
        if self.hardware.setup_only:
            log.info("setup mode left: with no control board there is nothing to watch with")
            return
        if self.calibration is None:
            log.warning("setup mode left with no calibration installed: nothing to watch with")
            return
        self._use(self.calibration)
        log.info("setup mode left: watching for shots with calibration '%s'", self.calibration_id)

    async def _carry_out(self, what: str, work, *args) -> bool:
        """Run a setup step in a thread, and tell the PC how it went."""
        async with self._resync_lock:
            try:
                await asyncio.to_thread(work, *args)
                self.setup_error = ""
            except (SetupError, ControllerError, HardwareMismatch, OSError) as exc:
                self.setup_error = f"{what}: {exc}"
                log.error("%s", self.setup_error)
            await self._send_status()
        return not self.setup_error

    async def _on_setup(self, message: messages.Setup) -> None:
        self._setup_rate_hz = min(max(message.rate_hz, 0.2), 20.0)
        if message.active and not self._setup:
            await self._carry_out("could not start setup mode", self._begin_setup)
        elif not message.active and self._setup:
            await self._carry_out("could not leave setup mode", self._end_setup)
        elif message.active == self._setup and self.setup_error:
            self.setup_error = ""
            await self._send_status()
        # Only in setup mode. The PC names the page's step in every SETUP, also in the
        # one that tells a daemon which has just connected that setup mode is off. A
        # simulated rig handed that would work out its setup scene in a thread of its
        # own while frames are being rendered for the cameras (notes 10.11a).
        if message.expecting and self._setup:
            log.info("the Setup page is waiting for: %s", message.expecting)
            pose = getattr(self.hardware, "expecting", None)
            if pose is not None:  # the simulated rig puts that in front of its cameras
                await asyncio.to_thread(pose, message.expecting)

    def _install(self, message: messages.InstallCalibration) -> None:
        calibration = read_calibration(message)
        order_cameras(self.hardware.cameras, calibration)  # refuses another unit's file
        kept = calibfile.install(calibration, self.cfg.hardware.calibration_file)
        log.warning(
            "calibration '%s' installed from the PC%s",
            calibration.calibration_id,
            f"; the one before it is kept as {kept}" if kept else "",
        )
        if self._setup or self.hardware.setup_only:
            self.calibration = calibration  # used when setup mode is left
            self.calibration_id = calibration.calibration_id
        else:
            self._use(calibration)

    async def _send_stills(self) -> None:
        """In setup mode: a few times a second, one frame from each camera to the PC."""
        self.still_sequence = 0  # the number of the last still taken in this visit to setup mode
        while True:
            await asyncio.sleep(1.0 / self._setup_rate_hz)
            if not self._setup or not self.link.connected:
                self.still_sequence = 0
                continue
            wait_s = max(0.5, 4 * self._setup_timing.period_us / 1e6)
            frames = await asyncio.to_thread(self.stills.take, wait_s)
            if not self._setup:
                continue
            self.still_sequence += 1
            still = still_message(
                self.still_sequence, self.hardware.cameras, frames, self._setup_timing
            )
            if await self.link.send(*still):
                self.stills_sent += 1

    # ------------------------------------------------------------------ PC link

    def _hello(self) -> messages.Hello:
        return messages.Hello(
            software_version=SOFTWARE_VERSION,
            camera_serials=[camera.serial for camera in self.hardware.cameras],
            calibration_id=self.calibration_id,
        )

    def _status(self, ready: bool, ball_detected: bool) -> messages.Status:
        capturing = self.state == messages.STATE_CAPTURE
        return messages.Status(
            ready=ready and capturing and not self.fault_latched,
            ball_detected=ball_detected and capturing,
            fps=round(self.fps, 1),
            dropped_frames=self.dropped_frames,
            controller_faults=self.fault_flags,
            mode=self.mode,
            state=self.state,
            calibration_id=self.calibration_id,
            error=self.setup_error,
            stats=self.health(),
            update=self.updates.report(),
        )

    async def _send_status(self, event: StatusChanged | None = None) -> None:
        monitor = self.monitor
        if event is not None:
            ready, seen = event.ready, event.ball_detected
        else:
            ready = monitor is not None and monitor.ready
            seen = monitor is not None and monitor.ball_detected
        status = self._status(ready, seen)
        self.lights.set(light_state(self.cfg.lights, state=self.state, ready=status.ready))
        await self.link.send(status)

    async def _on_connect(self, peer: messages.Hello) -> None:
        if peer.calibration_id and peer.calibration_id != self.calibration_id:
            log.warning(
                "the analysis service has calibration '%s', this unit has '%s': "
                "its shots will be flagged",
                peer.calibration_id,
                self.calibration_id,
            )
        self.updates.reached_pc()  # a release on trial has now shown that it works
        await self._send_status()

    async def _on_update(self, message: messages.Message, payload: memoryview) -> None:
        updates = self.updates
        try:
            if isinstance(message, messages.UpdateBegin):
                await asyncio.to_thread(updates.begin, message)
                await self._send_status()
            elif isinstance(message, messages.UpdateChunk):
                await asyncio.to_thread(updates.chunk, message, payload)
            else:
                await asyncio.to_thread(updates.commit, message)
                await self._send_status()
                self.restart_requested = True
                self.stop()
        except UpdateError as exc:
            log.error("release %s not installed: %s", updates.incoming, exc)
            await self._send_status()

    async def _on_message(self, message: messages.Message, payload: memoryview = b"") -> None:
        if isinstance(message, messages.SetMode):
            mode = choose_mode(self.cfg.modes, message.club, message.mode, self.mode)
            log.info("club '%s' -> %s flash", message.club, mode)
            if mode != self.mode:
                await self._resync(mode)
        elif isinstance(message, messages.Config):
            if message.values.get("clear_fault"):
                await self._clear_fault()
        elif isinstance(message, messages.Setup):
            await self._on_setup(message)
        elif isinstance(message, messages.InstallCalibration):
            await self._carry_out(
                f"calibration '{message.calibration_id}' not installed", self._install, message
            )
        elif isinstance(
            message, messages.UpdateBegin | messages.UpdateChunk | messages.UpdateCommit
        ):
            await self._on_update(message, payload)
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

        def frames() -> int:
            return sum(self.frames_received) + sum(self.stills.frames)

        before, at = frames(), time.monotonic()
        while True:
            await asyncio.sleep(interval)
            now, total = time.monotonic(), frames()
            self.fps = max(0.0, total - before) / 2 / max(now - at, 1e-6)
            before, at = total, now
            try:
                status = await asyncio.to_thread(self.controller.status)
            except ControllerError as exc:
                log.error("control board: %s", exc)
                status = None
            if status is not None:
                self._board_status = status
                self.fault_flags = int(status.fault_flags)
                if status.state is wire.State.FAULT and not self.fault_latched:
                    self.fault_latched = True
                    log.error(
                        "the control board has latched a fault (%s); the strobe is off",
                        wire.Fault(status.fault_flags).name or hex(status.fault_flags),
                    )
                    if self.cfg.hardware.auto_clear_faults:
                        await self._clear_fault()
            if self._index_conflict and self.state == messages.STATE_CAPTURE:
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
            self._firmware = f"{pong.fw_major}.{pong.fw_minor}.{pong.fw_patch}"
            self._board_status = status
            if not self.hardware.setup_only:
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
                asyncio.create_task(self._send_stills(), name="stills"),
            ]
            if self.hardware.setup_only:
                log.warning("no control board: the Setup page works, and no shots will be taken")
            elif self.monitor is None:
                log.warning(
                    "no calibration: no shots will be taken until the Setup page on the PC "
                    "has made one and installed it"
                )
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
            self._setup = False
            self.lights.set(OFF)
            with contextlib.suppress(ControllerError):
                await asyncio.to_thread(self.controller.stop_triggers)
            # The threads first: a camera stopped while one is reading it fails that read.
            for thread in self._threads:
                await asyncio.to_thread(thread.join, 2.0)
            for camera in self.hardware.cameras:
                with contextlib.suppress(Exception):
                    camera.stop()
            if self._clip is not None:
                self._clip.cancel()
            for pending in (self._recording, self._clip):
                if pending is not None:
                    await asyncio.gather(pending, return_exceptions=True)
            self.controller.close()
