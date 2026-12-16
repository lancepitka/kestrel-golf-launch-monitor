"""The simulated rig as the capture daemon's hardware.

`open_hardware` builds a world, two simulated cameras and a simulated control board,
and returns them as the `Hardware` the daemon expects. With a real-time clock it
also starts a `Session`: a thread that puts balls on the mat and strikes them, so
shots keep coming while the daemon runs.
"""

import logging
import threading
from dataclasses import dataclass

import numpy as np

from kestrel.capture.interfaces import Hardware
from kestrel.protocol.result import BallLaunch

from . import config as sim_config
from .bundles import SimRig
from .camera import SimCamera
from .club import club_for
from .controller import SimController, SimSerial
from .world import RealClock, SimWorld

log = logging.getLogger(__name__)

LEAD_S = 0.05  # schedule this far ahead, so that nothing lands in the past


class Session(threading.Thread):
    """Scripts the mat: put a ball down, strike it after a while, repeat."""

    def __init__(self, world: SimWorld, cfg: sim_config.SessionConfig) -> None:
        super().__init__(name="sim-session", daemon=True)
        self.world = world
        self.cfg = cfg
        self._stopping = threading.Event()
        self._rng = np.random.default_rng(cfg.seed)

    def stop(self) -> None:
        self._stopping.set()

    def _wait_until(self, at_s: float) -> bool:
        """Sleep until world time `at_s`. False if the session was stopped first."""
        while self.world.time_s < at_s:
            if self._stopping.wait(0.02):
                return False
        return not self._stopping.is_set()

    def _launch(self) -> BallLaunch:
        cfg, rng = self.cfg, self._rng
        timing = self.world.run.timing
        two_flashes = timing is not None and len(timing.flash_offsets_us) == 2
        low, high = cfg.speed_mps if two_flashes else cfg.slow_speed_mps
        return BallLaunch.from_angles(
            speed_mps=float(rng.uniform(low, high)),
            vla_deg=float(rng.uniform(*cfg.vla_deg)),
            hla_deg=float(rng.uniform(*cfg.hla_deg)),
            total_spin_rpm=float(rng.uniform(*cfg.spin_rpm)),
            spin_axis_deg=float(rng.uniform(-15.0, 15.0)),
        )

    def _wait_for_triggers(self) -> bool:
        """World time only means something while the triggers run. False if stopped first."""
        while not self.world.run.running:
            if self._stopping.wait(0.02):
                return False
        return not self._stopping.is_set()

    def run(self) -> None:
        try:
            self._script()
        except Exception:
            # Stopped in the middle of a render: the helper process was ended under
            # it (SimWorld.close), and nobody is waiting for the picture any more.
            if not self._stopping.is_set():
                raise

    def _script(self) -> None:
        cfg, world = self.cfg, self.world
        if cfg.kind == "empty" or not self._wait_for_triggers():
            return
        place_at = world.time_s + cfg.first_ball_s
        count = 0
        while not self._stopping.is_set():
            offset = tuple(float(v) for v in self._rng.uniform(-1, 1, 2) * cfg.place_error_mm)
            if cfg.kind == "idle":
                staged = world.stage(offset)
                world.place_ball(max(place_at, world.time_s + LEAD_S), staged=staged)
                return
            # Everything is rendered before it is scheduled, so that no frame is late.
            # If the flash mode changes meanwhile the pictures are no use: render again.
            shot = orientation = None
            while shot is None or shot.called_off:
                if not self._wait_for_triggers():
                    return
                launch = self._launch()
                club = None
                if cfg.club:
                    club = club_for(world.sim.cfg.club, launch.speed_mps, face_deg=launch.hla_deg)
                staged = world.stage(offset, launch, orientation=orientation, club=club)
                if orientation is None:
                    shot = world.play(staged, max(place_at, world.time_s + LEAD_S), cfg.address_s)
                else:  # the ball is already lying there
                    shot = world.shoot_staged(world.time_s + min(cfg.address_s, 1.0), staged)
                if shot is None:
                    continue
                orientation = staged.orientation
                log.info(
                    "simulator: shot at %.1f s: %.1f mph, launch %.1f deg, direction %+.1f deg",
                    shot.impact_ns / 1e9,
                    launch.speed_mph,
                    launch.vla_deg,
                    launch.hla_deg,
                )
                if not self._wait_until(shot.impact_ns / 1e9 + 0.1):
                    return
            count += 1
            if cfg.shots and count >= cfg.shots:
                return
            place_at = shot.impact_ns / 1e9 + cfg.between_s


@dataclass
class SimHardware(Hardware):
    world: SimWorld | None = None
    board: SimController | None = None
    session: Session | None = None
    # The simulated cameras deliver only the simulated unit's own strips (serial ->
    # OffsetY). The Setup page's solve is told, and keeps them.
    fixed_strips: dict[str, int] | None = None

    def expecting(self, text: str) -> None:
        """Setup mode: put in view what the PC's Setup page says it is waiting for."""
        if self.world is not None:
            self.world.scene.expecting(text)

    def close(self) -> None:
        if self.session is not None:
            self.session.stop()
        if self.world is not None:
            self.world.close()
        super().close()


def open_hardware(
    cfg: sim_config.SimConfig | None = None,
    *,
    clock=None,
    session: bool = True,
    sim: SimRig | None = None,
    seed: int = 0,
) -> SimHardware:
    """Build the simulated rig. `clock` defaults to real time at normal speed."""
    cfg = cfg or sim_config.load()
    sim = sim or SimRig.build(cfg)
    world = SimWorld(sim, clock if clock is not None else RealClock(), seed=seed)
    if world.clock.real_time:
        # Everything slow happens now or in a helper process, so that frames are on time.
        for mode in ("double", "single"):
            world.warm_up(cfg.timing.timing(mode))
        world.start_render_process()
    board = SimController(world, seed=seed)
    cameras = (
        SimCamera(world, 0, buffer_frames=cfg.camera.buffer_frames),
        SimCamera(world, 1, buffer_frames=cfg.camera.buffer_frames),
    )
    script = None
    if session and world.clock.real_time:
        script = Session(world, cfg.session)
        script.start()
    return SimHardware(
        cameras=cameras,
        controller=SimSerial(board),
        description=f"simulated rig, calibration '{sim.truth.calibration_id}'",
        world=world,
        board=board,
        session=script,
        fixed_strips={cam.serial: cam.strip_offset_y for cam in sim.truth.cameras},
    )
