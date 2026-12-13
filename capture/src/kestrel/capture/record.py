"""Raw frames around a shot, kept for later.

The shot bundle sent to the PC holds only crops. A recording holds the whole capture
strips of both cameras from just before impact until the shot is closed, with their
frame numbers, camera timestamps and the control board's telemetry, so the same
frames can be played back through the capture daemon (backends/replay.py) after its
code has changed. That is the regression test for real shots.

A recording is a folder:

    recording.json       what was recorded, and the calibration the unit had
    cam0.raw, cam1.raw   the strips, 8 bits a pixel, one after another

A double-flash shot is about 55 frames per camera, 75 MB in all. Nothing is ever
deleted: recording stops when the folder reaches `record.max_total_mb`.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import msgspec
import numpy as np

from kestrel.protocol import calibfile
from kestrel.protocol.messages import Timing
from kestrel.protocol.timing import TimingConfig

from .config import RecordConfig
from .interfaces import FrameSource
from .ring import FrameRing, TelemetryLog

log = logging.getLogger(__name__)

INFO_FILE = "recording.json"
VERSION = 1


class RecordingError(RuntimeError):
    pass


class CameraRecord(msgspec.Struct, kw_only=True):
    serial: str
    width: int
    height: int
    offset_y: int
    # One entry per frame in the camera's .raw file, in order.
    indices: list[int]  # trigger number
    frame_ids: list[int]  # the camera's FrameID
    timestamps_ns: list[int]  # the camera's clock
    host_ns: list[int]  # when the frame reached the daemon


class TelemetryRow(msgspec.Struct, kw_only=True):
    index: int
    delays_us: tuple[float | None, float | None]  # None: the camera did not expose
    strobe: int


class RecordingInfo(msgspec.Struct, kw_only=True):
    version: int = VERSION
    name: str
    created: str  # ISO 8601, UTC
    software_version: str = ""
    kind: str  # "shot", or "disturbed" when the daemon decided it was not one
    reason: str = ""
    mode: str
    timing: Timing
    timing_config: TimingConfig
    first_index: int
    last_index: int
    impact_index: int
    closed_index: int
    cameras: list[CameraRecord]
    telemetry: list[TelemetryRow]
    calibration: calibfile.Calibration
    notes: str = ""


@dataclass
class Recording:
    info: RecordingInfo
    frames: tuple[np.ndarray, np.ndarray]  # per camera: (frames, height, width) uint8

    def megabytes(self) -> float:
        return sum(frames.nbytes for frames in self.frames) / 1e6

    def save(self, folder: str | Path) -> Path:
        folder = Path(folder)
        if folder.exists():
            raise RecordingError(f"{folder} already exists")
        folder.mkdir(parents=True)
        for cam, frames in enumerate(self.frames):
            with open(folder / f"cam{cam}.raw", "wb") as out:
                out.write(np.ascontiguousarray(frames).data)
        # Written last: a folder without it is a recording that was cut short.
        text = msgspec.json.format(msgspec.json.encode(self.info), indent=1)
        (folder / INFO_FILE).write_bytes(text)
        return folder


def load(folder: str | Path) -> Recording:
    """Read a recording. The pixels are mapped from the files, not loaded."""
    folder = Path(folder)
    path = folder / INFO_FILE
    if not path.is_file():
        raise RecordingError(f"{folder} is not a recording (no {INFO_FILE})")
    try:
        info = msgspec.json.decode(path.read_bytes(), type=RecordingInfo)
    except msgspec.MsgspecError as exc:
        raise RecordingError(f"{path}: {exc}") from exc
    if info.version != VERSION:
        raise RecordingError(f"{path}: version {info.version}, this software reads {VERSION}")
    if len(info.cameras) != 2:
        raise RecordingError(f"{path}: {len(info.cameras)} cameras, expected 2")
    frames = []
    for cam, record in enumerate(info.cameras):
        raw = folder / f"cam{cam}.raw"
        count = len(record.indices)
        if not (len(record.frame_ids) == len(record.timestamps_ns) == count):
            raise RecordingError(f"{path}: camera {cam}'s frame lists differ in length")
        expected = count * record.height * record.width
        size = raw.stat().st_size if raw.is_file() else -1
        if size != expected:
            raise RecordingError(f"{raw}: {size} bytes, expected {expected} for {count} frames")
        shape = (count, record.height, record.width)
        frames.append(
            np.memmap(raw, dtype=np.uint8, mode="r", shape=shape)
            if count
            else np.zeros(shape, dtype=np.uint8)
        )
    return Recording(info=info, frames=(frames[0], frames[1]))


def snapshot(
    rings: tuple[FrameRing, FrameRing],
    cameras: tuple[FrameSource, FrameSource],
    telemetry: TelemetryLog,
    first: int,
    last: int,
    **about,
) -> Recording:
    """Copy frames `first` to `last` out of the rings. `about`: the rest of RecordingInfo.

    Safe while the cameras are writing: a frame the ring overwrote during the copy is
    left out, like one that never arrived.
    """
    records, stacks = [], []
    for ring, camera in zip(rings, cameras, strict=True):
        pixels = np.empty((last - first + 1, camera.height, camera.width), dtype=np.uint8)
        record = CameraRecord(
            serial=camera.serial,
            width=camera.width,
            height=camera.height,
            offset_y=camera.offset_y,
            indices=[],
            frame_ids=[],
            timestamps_ns=[],
            host_ns=[],
        )
        for index in range(first, last + 1):
            image = ring.image(index)
            if image is None:
                continue
            np.copyto(pixels[len(record.indices)], image)
            info = ring.info(index)
            if info is None:
                continue  # overwritten while it was being copied
            record.indices.append(index)
            record.frame_ids.append(info[0])
            record.timestamps_ns.append(info[1])
            record.host_ns.append(info[2])
        records.append(record)
        stacks.append(pixels[: len(record.indices)])
    rows = []
    for index in range(first, last + 1):
        if telemetry.exposed(index, 0) is None:
            continue  # the board's record of this frame has not arrived (or never will)
        rows.append(
            TelemetryRow(
                index=index,
                delays_us=(
                    telemetry.exposure_delay_us(index, 0),
                    telemetry.exposure_delay_us(index, 1),
                ),
                strobe=telemetry.strobe(index) or 0,
            )
        )
    info = RecordingInfo(
        created=datetime.now(UTC).isoformat(timespec="seconds"),
        first_index=first,
        last_index=last,
        cameras=records,
        telemetry=rows,
        **about,
    )
    return Recording(info=info, frames=(stacks[0], stacks[1]))


def folder_megabytes(folder: Path) -> float:
    if not folder.is_dir():
        return 0.0
    return sum(path.stat().st_size for path in folder.rglob("*.raw")) / 1e6


class Recorder:
    """Decides what the daemon records, and writes it."""

    def __init__(self, cfg: RecordConfig) -> None:
        self.cfg = cfg
        self.folder = Path(cfg.folder)
        self.saved = 0
        self.full = False

    def wants(self, kind: str) -> bool:
        if not self.cfg.enabled or self.full:
            return False
        return kind == "shot" or self.cfg.disturbances

    def window(self, rings, impact: int, closed: int, period_us: float) -> tuple[int, int]:
        """The frames to keep: from `pre_ms` before impact to `post_ms` after the shot closed."""
        per_ms = 1000.0 / period_us
        oldest = max(ring.oldest for ring in rings)
        latest = max(ring.latest for ring in rings)
        first = max(impact - round(self.cfg.pre_ms * per_ms), oldest + 2, 0)
        last = min(closed + round(self.cfg.post_ms * per_ms), latest)
        last = min(last, first + self.cfg.max_frames - 1)
        return first, max(first, last)

    def save(self, recording: Recording) -> Path | None:
        """Write a recording under the folder. None, with a log line, if it is not written."""
        used = folder_megabytes(self.folder)
        if used + recording.megabytes() > self.cfg.max_total_mb:
            self.full = True
            log.warning(
                "raw recording is off: %s holds %.0f MB and the limit (record.max_total_mb) "
                "is %.0f MB. Move recordings away to record more.",
                self.folder,
                used,
                self.cfg.max_total_mb,
            )
            return None
        target = self.folder / recording.info.name
        try:
            recording.save(target)
        except (RecordingError, OSError) as exc:
            log.error("raw recording %s was not written: %s", recording.info.name, exc)
            return None
        self.saved += 1
        counts = [len(record.indices) for record in recording.info.cameras]
        log.info(
            "raw frames %d to %d written to %s (%d + %d frames, %.0f MB)",
            recording.info.first_index,
            recording.info.last_index,
            target,
            counts[0],
            counts[1],
            recording.megabytes(),
        )
        return target
