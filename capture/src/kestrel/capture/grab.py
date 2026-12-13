"""kestrel-grab: save still pictures from both cameras.

    kestrel-grab view SESSION     the calibration board held up: the next view_NNN_cam0/1.png
    kestrel-grab room SESSION     the board flat on the mat: room_cam0/1.png
    kestrel-grab strip DIR        the capture strips, for kestrel-check-ball: NAME_cam0/1.png

`view` and `room` take the full sensor and build the session folder that
`kestrel-calibrate solve` reads. The first of them in a new folder needs --serials
(camera 0 is the one left of the target line). `strip` needs the calibration file,
which says where each camera's strip is.

Every grab runs the strobe at a slow rate with one flash per frame, waits a few
frames, and averages the next few. Nothing may move while it does.

With the real cameras this is NOT YET RUN: see capture/backends/galaxy.py.
"""

import argparse
import contextlib
import json
import logging
import struct
import sys
import threading
import zlib
from pathlib import Path

import numpy as np

from kestrel.protocol import calibfile
from kestrel.protocol.config import ConfigError
from kestrel.protocol.messages import MODE_SINGLE, Timing

from . import config
from .controller import ControllerClient, ControllerError
from .interfaces import Hardware

log = logging.getLogger("kestrel.grab")


class GrabFailed(RuntimeError):
    pass


def write_png(path: Path, image: np.ndarray) -> None:
    """An 8-bit greyscale PNG. (Written here so the Pi does not need an imaging library.)"""
    if image.ndim != 2 or image.dtype != np.uint8:
        raise ValueError("write_png takes an 8-bit greyscale image")
    height, width = image.shape
    rows = np.zeros((height, width + 1), dtype=np.uint8)  # each row starts with filter type 0
    rows[:, 1:] = image

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows.tobytes(), 6))
        + chunk(b"IEND", b"")
    )


def grab_pair(hardware: Hardware, cfg: config.CaptureConfig) -> tuple[np.ndarray, np.ndarray]:
    """One still picture from each camera: the average of a few frames under the strobe."""
    grab = cfg.grab
    timing = Timing(
        period_us=grab.period_ms * 1000.0,
        exposure_us=cfg.timing.exposure_us,
        flash_offsets_us=(cfg.timing.flash1_us,),
        flash_width_us=cfg.timing.flash_width_us,
    )
    board = ControllerClient(hardware.controller, timeout_s=cfg.hardware.controller_timeout_s)
    wanted = grab.settle_frames + grab.average
    sums: list[np.ndarray | None] = [None, None]
    counts = [0, 0]
    seen = [0, 0]
    gaps = [0, 0]

    def collect(index: int) -> None:
        camera = hardware.cameras[index]
        last_id = None
        while seen[index] < wanted:
            frame = camera.read(grab.timeout_s)
            if frame is None:
                return
            if last_id is not None and frame.frame_id != last_id + 1:
                gaps[index] += 1
            last_id = frame.frame_id
            seen[index] += 1
            if seen[index] > grab.settle_frames:
                if sums[index] is None:
                    sums[index] = np.zeros(frame.image.shape, dtype=np.uint32)
                sums[index] += frame.image
                counts[index] += 1

    try:
        with contextlib.suppress(ControllerError):
            board.stop_triggers()  # in case a daemon left them running
        for camera in hardware.cameras:
            camera.start()
        board.set_timing(timing, MODE_SINGLE)
        board.arm()
        threads = [threading.Thread(target=collect, args=(index,)) for index in (0, 1)]
        for thread in threads:
            thread.start()
        board.start_triggers()
        for thread in threads:
            thread.join()
    except ControllerError as exc:
        raise GrabFailed(f"the control board: {exc}") from exc
    finally:
        with contextlib.suppress(ControllerError):
            board.stop_triggers()
        for camera in hardware.cameras:
            with contextlib.suppress(Exception):
                camera.stop()
        board.close()

    for index in (0, 1):
        if counts[index] < grab.average:
            raise GrabFailed(
                f"camera {index} ({hardware.cameras[index].serial}) delivered "
                f"{seen[index]} of {wanted} frames. Are the triggers reaching it?"
            )
        if gaps[index]:
            log.warning("camera %d skipped %d frames during the grab", index, gaps[index])
    return tuple(
        np.rint(total / count).astype(np.uint8) for total, count in zip(sums, counts, strict=True)
    )


# ------------------------------------------------------------------ the session folder

SESSION_FILE = "session.json"


def read_session(folder: Path) -> dict | None:
    path = folder / SESSION_FILE
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise GrabFailed(f"{path} is not valid JSON: {exc}") from exc


def write_session(folder: Path, hardware: Hardware, strip_height: int) -> None:
    """The file `kestrel-calibrate` reads to learn which cameras took the pictures."""
    info = {
        "cameras": [
            {
                "serial": camera.serial,
                "image_size": [camera.width, camera.height],
                "strip_height": strip_height,
            }
            for camera in hardware.cameras
        ],
        "version": 1,
        "notes": "Captured with kestrel-grab.",
    }
    folder.mkdir(parents=True, exist_ok=True)
    (folder / SESSION_FILE).write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")


def next_view(folder: Path) -> int:
    numbers = [
        int(path.name[5:8])
        for path in folder.glob("view_[0-9][0-9][0-9]_cam[01].png")
        if path.name[5:8].isdigit()
    ]
    return max(numbers, default=-1) + 1


# ------------------------------------------------------------------ command line


def _open(cfg: config.CaptureConfig, args: argparse.Namespace, serials, full_frame: bool):
    backend = cfg.hardware.backend
    if backend == "galaxy":
        from .backends import galaxy

        if full_frame:
            specs = [
                galaxy.CameraSpec(serial=serial, sensor_height=cfg.camera.sensor_height)
                for serial in serials
            ]
        else:
            specs = galaxy.specs_from_calibration(calibfile.load(cfg.hardware.calibration_file))
        try:
            return galaxy.open_hardware(cfg, specs, full_frame=full_frame)
        except galaxy.CameraError as exc:
            raise GrabFailed(str(exc)) from exc
    if backend == "sim":
        if full_frame:
            raise GrabFailed(
                "the simulated cameras deliver capture strips only. For a simulated calibration "
                "session use: kestrel-sim calibration-session --out <folder>"
            )
        from kestrel.sim import backend as sim_backend
        from kestrel.sim import config as sim_config
        from kestrel.sim.world import RealClock

        sim_cfg = sim_config.load(args.sim_config)
        hardware = sim_backend.open_hardware(sim_cfg, clock=RealClock(), session=False)
        if args.ball is not None:
            world = hardware.world
            world.place_ball(world.time_s + 0.05, (args.ball[0], args.ball[1]))
        return hardware
    raise GrabFailed(f"unknown hardware backend '{backend}'")


def _run(args: argparse.Namespace) -> None:
    cfg = config.load(args.config)
    if args.backend:
        cfg.hardware.backend = args.backend
    if args.calibration:
        cfg.hardware.calibration_file = args.calibration
    if args.average:
        cfg.grab.average = args.average
    folder = Path(args.folder)
    full_frame = args.what in ("view", "room")

    serials = None
    if full_frame:
        session = read_session(folder)
        if session is not None:
            serials = [camera["serial"] for camera in session["cameras"]]
            if args.serials and list(args.serials) != serials:
                raise GrabFailed(
                    f"{folder / SESSION_FILE} was started with cameras {serials}, "
                    f"not {list(args.serials)}"
                )
        elif args.serials:
            serials = list(args.serials)
        else:
            raise GrabFailed(
                f"{folder} is a new session: give --serials CAM0 CAM1 (camera 0 is the one "
                "left of the target line, facing the target)"
            )

    hardware = _open(cfg, args, serials, full_frame)
    try:
        log.info("hardware: %s", hardware.description)
        images = grab_pair(hardware, cfg)
        if full_frame and read_session(folder) is None:
            write_session(folder, hardware, cfg.camera.strip_height)
    finally:
        hardware.close()

    if args.what == "view":
        stem = f"view_{next_view(folder):03d}"
    elif args.what == "room":
        stem = "room"
    else:
        stem = args.name
    for index, image in enumerate(images):
        path = folder / f"{stem}_cam{index}.png"
        write_png(path, image)
        print(f"wrote {path}  ({image.shape[1]} x {image.shape[0]}, mean {image.mean():.0f}, "
              f"brightest {image.max()})")  # fmt: skip
        if image.max() >= 255:
            print("  some pixels are saturated: lower the gain or the flash width")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="kestrel-grab", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("what", choices=["view", "room", "strip"])
    parser.add_argument("folder", help="the session folder, or for `strip` where to write")
    parser.add_argument("--name", default="ball", help="strip: file name stem (ball, mat, ...)")
    parser.add_argument("--serials", nargs=2, metavar=("CAM0", "CAM1"), help="new session only")
    parser.add_argument("--average", type=int, help="frames averaged into each picture")
    parser.add_argument("--config", help="capture settings (default config/capture.toml)")
    parser.add_argument("--backend", choices=["sim", "galaxy"])
    parser.add_argument("--calibration", help="strip: the unit's calibration file")
    sim = parser.add_argument_group("simulated backend")
    sim.add_argument("--sim-config", help="simulator settings (default config/sim.toml)")
    sim.add_argument(
        "--ball", type=float, nargs=2, metavar=("X", "Y"), help="put a ball here first, mm"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        _run(args)
    except (GrabFailed, ConfigError, calibfile.CalibrationError, FileNotFoundError) as exc:
        print(f"kestrel-grab: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
