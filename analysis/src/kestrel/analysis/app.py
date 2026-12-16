"""The PC app: the analysis service as an installed program (project notes 10.16).

    kestrel-app [--data DIR] [--no-tray] [-v]

`kestrel-service` is run from a source tree and keeps its files there. This is what
the Windows installer installs. It differs in four ways:

  - Its files live in a folder of the person's own, %LOCALAPPDATA%\\kestrel, not beside
    the program: config/ (made from the defaults the first time), the calibration,
    captures/, logs/ and updates/. That folder is its working directory, so every
    relative path in the settings means the same as in a source tree.
  - It has no console. What it would print goes to logs/kestrel.log.
  - It shows an icon by the clock, with a menu: the replay window, the Setup page, the
    data folder, quit. It is a program in the person's session and not a Windows
    service, because the replay window is a browser window that it opens itself.
  - Only one runs at a time. Starting it again does not restart it: the one that is
    running shows its replay window.
  - Closing the replay window does not stop it: it goes on measuring shots. Its icon
    says so the first time, and how to stop it.

The icon needs pystray and Pillow (`uv sync --group package`). Without them, or with
--no-tray, it runs with no icon until it is stopped.
"""

import argparse
import asyncio
import contextlib
import logging
import logging.handlers
import os
import shutil
import sys
import threading
import webbrowser
from pathlib import Path

from kestrel.calibration.model import StereoRig
from kestrel.protocol import calibfile
from kestrel.protocol.version import __version__

from . import config as analysis_config
from . import service as analysis_service
from .viewer import open_window

log = logging.getLogger(__name__)

APP_NAME = "kestrel"
# Held while the app runs. The installer waits for it to go before replacing the files.
MUTEX_NAME = "kestrel-app-running"
SHOW_EVENT = "kestrel-app-show"  # a second start sets it: the first one then shows itself
SEEDED = ("analysis.toml", "calibrate.toml")  # the settings files the service reads


def data_dir(given: str | None = None) -> Path:
    if given:
        return Path(given)
    if os.environ.get("KESTREL_DATA"):
        return Path(os.environ["KESTREL_DATA"])
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP_NAME


def defaults_dir() -> Path | None:
    """The default settings files that came with the program, if any did."""
    if getattr(sys, "frozen", False):
        folder = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "defaults"
    else:
        folder = Path(__file__).resolve().parents[4] / "config"  # a source tree
    return folder if (folder / SEEDED[0]).is_file() else None


def prepare(data: Path) -> list[str]:
    """Make the data folder the working directory, with settings files in it.

    Returns the settings files written. One that is there is never replaced.
    """
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "logs").mkdir(exist_ok=True)
    made = []
    defaults = defaults_dir()
    if defaults is not None:
        for name in SEEDED:
            if (defaults / name).is_file() and not (data / "config" / name).exists():
                shutil.copyfile(defaults / name, data / "config" / name)
                made.append(name)
    os.chdir(data)
    return made


def start_logging(data: Path, verbose: bool) -> None:
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(
            data / "logs" / "kestrel.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


class OnlyOne:
    """Claims to be the one running app, on Windows, where the installer looks for it.

    with OnlyOne() as first:
        if not first: ...another kestrel is running
    """

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self.name = name
        self._handle = None

    def __enter__(self) -> bool:
        if sys.platform != "win32":
            return True
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        self._handle = kernel32.CreateMutexW(None, False, self.name)
        return bool(self._handle) and ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS

    def __exit__(self, *exc) -> None:
        if self._handle:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(self._handle)
            self._handle = None


class SecondStart:
    """How a second start reaches the kestrel that is running: a named Windows event.

    The one that is running listens; one started later sends, and leaves.
    """

    def __init__(self, name: str = SHOW_EVENT) -> None:
        self.name = name
        self._handle = None
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _kernel32():
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateEventW.restype = kernel32.OpenEventW.restype = ctypes.c_void_p
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p,
        ]  # fmt: skip
        kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetEvent.argtypes = kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        return kernel32

    def listen(self, on_start) -> bool:
        """Call `on_start`, on a thread of its own, each time a second start sends."""
        if sys.platform != "win32":
            return False
        kernel32 = self._kernel32()
        self._handle = kernel32.CreateEventW(None, False, False, self.name)  # resets itself
        if not self._handle:
            return False

        def wait() -> None:
            while not self._closing.is_set():
                if kernel32.WaitForSingleObject(self._handle, 250) == 0:  # it was set
                    try:
                        on_start()
                    except Exception:
                        log.exception("could not show the app to a second start")

        self._thread = threading.Thread(target=wait, name="kestrel-second-start", daemon=True)
        self._thread.start()
        return True

    def send(self) -> bool:
        """Tell the kestrel that is running. False if none is listening."""
        if sys.platform != "win32":
            return False
        kernel32 = self._kernel32()
        handle = kernel32.OpenEventW(0x0002, False, self.name)  # EVENT_MODIFY_STATE
        if not handle:
            return False
        try:
            return bool(kernel32.SetEvent(handle))
        finally:
            kernel32.CloseHandle(handle)

    def close(self) -> None:
        self._closing.set()
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None
        if self._handle:
            self._kernel32().CloseHandle(self._handle)
            self._handle = None


def icon_image(size: int = 64):
    """The kestrel mark (site/img/favicon.svg), drawn with Pillow: a ball leaving a
    dotted trail on a dark tile."""
    from PIL import Image, ImageDraw

    scale = 4  # drawn large and reduced, for smooth edges
    side = 64 * scale
    image = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, side - 1, side - 1), radius=14 * scale, fill="#1b2026")
    # The trail: dots along the curve from (10, 50) by (30, 46) to (41, 26).
    for i in range(6):
        t = i / 5 * 0.86
        x = (1 - t) ** 2 * 10 + 2 * t * (1 - t) * 30 + t * t * 41
        y = (1 - t) ** 2 * 50 + 2 * t * (1 - t) * 46 + t * t * 26
        r = 2.0
        draw.ellipse(
            ((x - r) * scale, (y - r) * scale, (x + r) * scale, (y + r) * scale), fill="#e9925f"
        )
    draw.ellipse((36 * scale, 8 * scale, 56 * scale, 28 * scale), fill="#faf8f4")
    return image.resize((size, size), Image.LANCZOS)


class App:
    """The service on a thread of its own, so that the icon can have the main one."""

    def __init__(self, data: Path) -> None:
        self.data = data
        self.cfg = analysis_config.load(None)
        self.service: analysis_service.AnalysisService | None = None
        self.failure: BaseException | None = None
        self.on_ended = lambda: None  # the service has ended: by quit(), an update or an error
        self.on_replay_closed = lambda: None  # the icon says that kestrel is still running
        self._told_still_running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._started = threading.Event()
        self._thread = threading.Thread(target=self._run, name="kestrel-service", daemon=True)

    def _calibration(self):
        path = self.cfg.service.calibration_file
        try:
            calibration = calibfile.load(path)
            return StereoRig.from_calibration(calibration), calibration
        except FileNotFoundError:
            log.warning("no calibration at %s yet: make one with the Setup page", path)
        except ValueError as exc:
            log.error("the calibration at %s cannot be used (%s): make a new one", path, exc)
        return None, None

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        rig, calibration = self._calibration()

        def started(service: analysis_service.AnalysisService) -> None:
            self.service = service
            if service.viewer is not None:
                service.viewer.on_replay_closed = self.replay_closed
            service.app_update.on_quit = self._stop.set  # the installer replaces this app
            self._started.set()

        await analysis_service.run(
            self.cfg,
            rig,
            calibration=calibration,
            calibration_path=self.cfg.service.calibration_file,
            stop=self._stop,
            on_started=started,
        )

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as exc:
            self.failure = exc
            log.exception("the service stopped with an error")
        finally:
            self._started.set()
            self.on_ended()

    def start(self, timeout_s: float = 60.0) -> bool:
        """Start the service. False if it had not started, or had failed, in time."""
        self._thread.start()
        return self._started.wait(timeout_s) and self.service is not None

    def quit(self) -> None:
        if self._loop is not None and self._stop is not None and self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._stop.set)

    def wait(self, timeout_s: float | None = None) -> bool:
        self._thread.join(timeout_s)
        return not self._thread.is_alive()

    def started_again(self) -> None:
        """Somebody started kestrel while this one runs: they get its replay window."""
        log.info("started a second time: this one carries on, and shows its replay window")
        self.show_replay()

    def replay_closed(self) -> None:
        """The last replay page has been closed. The app carries on, which is not what
        closing a program's only window usually does: say so, the first time."""
        if self._told_still_running or (self._stop is not None and self._stop.is_set()):
            return
        self._told_still_running = True
        log.info("the replay window was closed: kestrel carries on")
        self.on_replay_closed()

    # ------------------------------------------------------------------ what the menu does

    @property
    def url(self) -> str:
        viewer = self.service.viewer if self.service is not None else None
        return viewer.url if viewer is not None else ""

    def show_replay(self) -> None:
        viewer = self.service.viewer if self.service is not None else None
        if viewer is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(open_window, viewer.cfg, viewer.url)

    def show_setup(self) -> None:
        if self.url:
            webbrowser.open(self.url + "setup")

    def show_data(self) -> None:
        if sys.platform == "win32":
            os.startfile(self.data)  # noqa: S606
        else:
            webbrowser.open(self.data.as_uri())


STILL_RUNNING = (
    "Shots are still measured. Click this icon for the replay window, "
    "or right-click it and choose Quit to stop kestrel."
)


def run_tray(app: App) -> bool:
    """Show the icon and its menu until the app ends. False if there can be no icon."""
    try:
        import pystray
    except Exception as exc:  # not installed, or no desktop to put an icon on
        log.warning("no tray icon (%s): running without one", exc)
        return False

    def quit_app(icon, item) -> None:
        app.quit()

    menu = pystray.Menu(
        pystray.MenuItem("Replay window", lambda icon, item: app.show_replay(), default=True),
        pystray.MenuItem("Setup and health", lambda icon, item: app.show_setup()),
        pystray.MenuItem("Open the data folder", lambda icon, item: app.show_data()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(f"Quit kestrel {__version__}", quit_app),
    )
    icon = pystray.Icon(APP_NAME, icon_image(), f"kestrel {__version__}", menu)

    def still_running() -> None:
        with contextlib.suppress(Exception):  # Windows may have notifications turned off
            icon.notify(STILL_RUNNING, "kestrel is still running")

    app.on_replay_closed = still_running
    app.on_ended = icon.stop
    if app.wait(0):  # it ended before the icon was there to be told
        return True
    icon.run()
    return True


def already_running(cfg: analysis_config.AnalysisConfig) -> None:
    """Another kestrel has the mutex and is not listening: show its replay window."""
    host = cfg.viewer.host if cfg.viewer.host not in ("0.0.0.0", "::", "") else "127.0.0.1"
    open_window(cfg.viewer, f"http://{host}:{cfg.viewer.port}/")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kestrel-app", description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", help="the folder for settings, calibration, captures and logs")
    parser.add_argument("--no-tray", action="store_true", help="no icon: run until stopped")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    data = data_dir(args.data).resolve()
    made = prepare(data)
    start_logging(data, args.verbose)
    log.info("kestrel %s; data folder %s", __version__, data)
    for name in made:
        log.info("default settings written to config/%s", name)

    with OnlyOne() as first:
        if not first:
            if SecondStart().send():
                log.info("kestrel is already running: it was asked for its replay window")
            else:
                log.info("kestrel is already running: showing its replay window")
                already_running(analysis_config.load(None))
            return 0
        app = App(data)
        second = SecondStart()
        second.listen(app.started_again)
        try:
            if not app.start():
                log.error("the service did not start: see %s", data / "logs" / "kestrel.log")
                app.quit()
                app.wait(15)
                return 1
            if args.no_tray or not run_tray(app):
                with contextlib.suppress(KeyboardInterrupt):
                    while not app.wait(0.5):
                        pass
            app.quit()
            app.wait(30)
        finally:
            second.close()
    return 1 if app.failure is not None else 0


if __name__ == "__main__":
    sys.exit(main())
