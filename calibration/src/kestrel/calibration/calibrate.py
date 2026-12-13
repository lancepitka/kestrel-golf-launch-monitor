"""From a capture session to a calibration file: finds the board in every image, runs
the three solves and describes the result."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np

from kestrel.protocol import calibfile

from . import solve
from .board import BoardFinder, BoardView
from .config import CalibrateConfig
from .model import StereoRig
from .session import Session
from .solve import CalibrationFailed, LensSolution, RoomSolution, StereoSolution


@dataclass
class Outcome:
    calibration: calibfile.Calibration
    rig: StereoRig
    stereo: StereoSolution
    room: RoomSolution
    report: list[str] = field(default_factory=list)  # what to tell the person
    warnings: list[str] = field(default_factory=list)


def new_id(now: datetime | None = None) -> str:
    return f"cal-{(now or datetime.now()):%Y%m%d-%H%M%S}"


def find_views(
    session: Session, finder: BoardFinder, progress: Callable[[str], None] | None = None
) -> tuple[dict[int, BoardView], dict[int, BoardView]]:
    views: tuple[dict[int, BoardView], dict[int, BoardView]] = ({}, {})
    for number, files in session.views().items():
        for camera, path in files.items():
            views[camera][number] = finder.find(session.read(path))
        if progress:
            counts = [len(views[c][number]) if number in views[c] else "-" for c in (0, 1)]
            progress(f"view {number}: {counts[0]} and {counts[1]} corners")
    return views


def _find_room(session: Session, finder: BoardFinder) -> tuple[BoardView, BoardView]:
    found = []
    for camera in (0, 1):
        path = session.room_path(camera)
        if path.is_file():
            found.append(finder.find(session.read(path)))
        else:
            found.append(finder.find(np.zeros((8, 8), dtype=np.uint8)))  # nothing
    if not len(found[0]) and not len(found[1]):
        raise CalibrationFailed(
            f"no view of the board on the mat: {session.room_path(0).name} and "
            f"{session.room_path(1).name} are missing or do not show the board"
        )
    return found[0], found[1]


def _describe_lens(index: int, serial: str, lens: LensSolution, cfg: CalibrateConfig) -> list[str]:
    focal_mm = lens.K[0, 0] * cfg.lens.pixel_um / 1000.0
    lines = [
        f"camera {index} ({serial}): {len(lens.view_rms_px)} views, {lens.corners} corners, "
        f"error {lens.rms_px:.2f} px",
        f"  focal length {lens.K[0, 0]:.1f} px ({focal_mm:.2f} mm), centre "
        f"{lens.K[0, 2]:.1f}, {lens.K[1, 2]:.1f}, k1 {lens.dist[0]:+.4f}",
    ]
    lines += [f"  view {number} not used: {why}" for number, why in sorted(lens.dropped.items())]
    return lines


def _describe_rig(rig: StereoRig) -> list[str]:
    lines = []
    for index, cam in enumerate(rig.cameras):
        x, y, z = cam.centre
        axis = cam.R[2]  # the optical axis in the room frame
        pitch = np.degrees(np.arctan2(-axis[0], -axis[2]))
        side = "left" if y > 0 else "right"
        lines.append(
            f"  camera {index}: {z:.0f} mm above the mat, {x:.0f} mm downrange of the ball, "
            f"{abs(y):.0f} mm {side} of the target line, pitched {pitch:.1f} deg"
        )
    lines.append(
        f"  capture strips: OffsetY {rig.cameras[0].strip_offset_y} and "
        f"{rig.cameras[1].strip_offset_y}, {rig.cameras[0].strip_height} rows"
    )
    return lines


def _finish(
    session: Session,
    cfg: CalibrateConfig,
    stereo: StereoSolution,
    room: RoomSolution,
    report: list[str],
    warnings: list[str],
    *,
    calibration_id: str,
    created: str,
    strip_offsets: tuple[int, int] | None,
    notes: str,
) -> Outcome:
    cameras = session.info.cameras
    rig = solve.assemble(
        stereo,
        room,
        serials=(cameras[0].serial, cameras[1].serial),
        image_size=session.image_size,
        strip_height=cameras[0].strip_height,
        strip_offsets=strip_offsets,
        calibration_id=calibration_id,
        strip_increment=cfg.room.strip_increment,
    )
    report.append(
        f"room: board on the mat seen with {room.corners[0]} and {room.corners[1]} corners, "
        f"error {room.rms_px:.2f} px"
    )
    report += _describe_rig(rig)
    if room.rms_px > cfg.stereo.target_rms_px:
        warnings.append(
            f"the board on the mat fits to {room.rms_px:.2f} px. If the lens and stereo errors "
            "are low, the unit has probably moved since they were solved."
        )
    if rig.cameras[0].centre[1] < rig.cameras[1].centre[1]:
        warnings.append(
            "camera 0 is on the right of the target line. The cameras are probably listed "
            "the wrong way round in session.json, or downrange is set the wrong way."
        )
    calibration = rig.to_calibration(created=created, notes=notes)
    calibration.square_mm = cfg.board.square_mm
    errors = {
        "cam0": stereo.lenses[0].rms_px,
        "cam1": stereo.lenses[1].rms_px,
        "stereo": stereo.rms_px,
        "room": room.rms_px,
    }
    calibration.rms_px = {k: round(v, 4) for k, v in errors.items() if np.isfinite(v)}
    return Outcome(
        calibration=calibration, rig=rig, stereo=stereo, room=room, report=report, warnings=warnings
    )


def calibrate(
    session: Session,
    cfg: CalibrateConfig,
    *,
    calibration_id: str | None = None,
    created: str | None = None,
    centre_strips: bool = False,
    notes: str = "",
    progress: Callable[[str], None] | None = None,
) -> Outcome:
    """Lens, stereo and room from everything in the session.

    Each camera's capture strip is the one the session names, if it names one and
    `centre_strips` is not set; otherwise it is centred on the target line.
    """
    finder = BoardFinder(cfg.board)
    views = find_views(session, finder, progress)
    if not views[0] and not views[1]:
        raise CalibrationFailed(f"no view_NNN_camN.png images in {session.folder}")
    size = session.image_size
    report: list[str] = []
    warnings: list[str] = []
    lenses = []
    for camera in (0, 1):
        try:
            lens = solve.solve_lens(views[camera], finder.object_points, size, cfg.lens)
        except CalibrationFailed as exc:
            raise CalibrationFailed(f"camera {camera}: {exc}") from exc
        lenses.append(lens)
        report += _describe_lens(camera, session.info.cameras[camera].serial, lens, cfg)
        if lens.rms_px > cfg.lens.target_rms_px:
            warnings.append(
                f"camera {camera}: lens error {lens.rms_px:.2f} px is above the "
                f"{cfg.lens.target_rms_px} px target"
            )
    stereo = solve.solve_stereo(
        views[0], views[1], finder.object_points, tuple(lenses), size, cfg.stereo, cfg.lens
    )
    report.append(
        f"stereo: {len(stereo.views)} views, error {stereo.rms_px:.2f} px, "
        f"cameras {stereo.baseline_mm:.1f} mm apart"
    )
    if stereo.rms_px > cfg.stereo.target_rms_px:
        warnings.append(
            f"stereo error {stereo.rms_px:.2f} px is above the {cfg.stereo.target_rms_px} px "
            "target. Were both cameras' images of each view taken at the same moment?"
        )
    room = solve.solve_room(*_find_room(session, finder), stereo, cfg.board, cfg.room)
    now = datetime.now()
    cameras = session.info.cameras
    strip_offsets = None
    if not centre_strips and all(c.strip_offset_y is not None for c in cameras):
        strip_offsets = (cameras[0].strip_offset_y, cameras[1].strip_offset_y)
    return _finish(
        session, cfg, stereo, room, report, warnings,
        calibration_id=calibration_id or new_id(now),
        created=created or now.date().isoformat(),
        strip_offsets=strip_offsets,
        notes=notes,
    )  # fmt: skip


def recalibrate_room(
    session: Session,
    cfg: CalibrateConfig,
    existing: calibfile.Calibration,
    *,
    calibration_id: str | None = None,
    created: str | None = None,
    recentre_strips: bool = False,
    notes: str = "",
) -> Outcome:
    """The room frame again, keeping the lenses and the stereo pair of `existing`.

    For when the unit has been bumped or moved: one view of the board on the mat.
    """
    for index, (was, now) in enumerate(zip(existing.cameras, session.info.cameras, strict=True)):
        if was.serial != now.serial:
            raise CalibrationFailed(
                f"camera {index} is {now.serial} in the session but {was.serial} in the "
                "calibration being updated"
            )
    lenses = tuple(
        LensSolution(
            K=np.array(cam.K, dtype=float),
            dist=np.array(cam.dist, dtype=float),
            rms_px=existing.rms_px.get(f"cam{index}", float("nan")),
            view_rms_px={},
        )
        for index, cam in enumerate(existing.cameras)
    )
    stereo = StereoSolution(
        R=np.array(existing.stereo_R, dtype=float),
        T=np.array(existing.stereo_T, dtype=float),
        rms_px=existing.rms_px.get("stereo", float("nan")),
        views=[],
        lenses=lenses,
    )
    finder = BoardFinder(cfg.board)
    room = solve.solve_room(*_find_room(session, finder), stereo, cfg.board, cfg.room)
    report = [
        f"lenses and stereo pair kept from calibration '{existing.calibration_id}' "
        f"({stereo.baseline_mm:.1f} mm apart)"
    ]
    offsets = None
    if not recentre_strips:
        offsets = (existing.cameras[0].strip_offset_y, existing.cameras[1].strip_offset_y)
    when = datetime.now()
    return _finish(
        session, cfg, stereo, room, report, [],
        calibration_id=calibration_id or new_id(when),
        created=created or when.date().isoformat(),
        strip_offsets=offsets,
        notes=notes or f"Room frame solved again; lenses, stereo from {existing.calibration_id}.",
    )  # fmt: skip
