"""Keeping the software up to date from this PC (project notes 10.16).

Both are started from the Setup page by a person, never by themselves:

UnitUpdate  sends the capture unit the release bundle that came with this app, over
            the link the shots arrive on, and watches the unit restart into it. The
            unit installs the release beside the one it is running, and goes back by
            itself if the new one cannot reach this PC.

AppUpdate   asks GitHub whether there is a newer release of this app, downloads its
            installer and runs it.

Nothing is signed (decided 2026-12-15). SHA-256 hashes catch a damaged file, not a
forged one: the unit trusts whatever PC it is set to connect to, and this app trusts
the release page it is set to ask.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kestrel.protocol import messages
from kestrel.protocol.version import __version__, newer, parse

from .config import UpdateConfig

log = logging.getLogger(__name__)

BUNDLE_NAME = "kestrel-pi"  # as kestrel.capture.launcher has it
BUNDLE_FORMAT = 1
INSTALLER_PREFIX = "kestrel-setup"
USER_AGENT = "kestrel-update-check"

IDLE = "idle"
SENDING = "sending"
INSTALLING = "installing"
RESTARTING = "restarting"
DONE = "done"
FAILED = "failed"


class UpdateRefused(Exception):
    """An update that cannot be started, or that failed. The text is shown on the page."""


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as data:
        while block := data.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


# ---------------------------------------------------------------------- the unit's bundle


@dataclass(frozen=True)
class PiBundle:
    path: Path
    version: str
    size: int


def read_bundle(path: Path) -> PiBundle | None:
    """What the bundle at `path` is, or None if it is not one this app can send."""
    try:
        with tarfile.open(path, "r:gz") as tar:
            first = tar.next()  # the manifest is the first thing in a bundle
            if first is None or first.name != "manifest.json":
                return None
            manifest = json.load(tar.extractfile(first))
        size = path.stat().st_size
    except (OSError, tarfile.TarError, ValueError, EOFError):
        return None
    if not isinstance(manifest, dict) or manifest.get("name") != BUNDLE_NAME:
        return None
    version = manifest.get("version")
    if manifest.get("format") != BUNDLE_FORMAT or not isinstance(version, str):
        return None
    return PiBundle(path, version, size)


def bundle_places(cfg: UpdateConfig) -> list[Path]:
    """Where the unit's bundle is looked for: files, or folders of kestrel-pi-*.tar.gz."""
    if cfg.pi_bundle:
        return [Path(cfg.pi_bundle)]
    places = []
    if os.environ.get("KESTREL_PI_BUNDLE"):
        places.append(Path(os.environ["KESTREL_PI_BUNDLE"]))
    if getattr(sys, "frozen", False):  # the installed app carries it in pi/
        places.append(Path(sys.executable).parent / "pi")
    places.append(Path("dist"))  # a source tree, after `uv run kestrel-pi-bundle`
    return places


def find_bundle(cfg: UpdateConfig) -> PiBundle | None:
    """The newest bundle in the first place that has one."""
    for place in bundle_places(cfg):
        files = [place] if place.is_file() else sorted(place.glob(f"{BUNDLE_NAME}-*.tar.gz"))
        found = [bundle for bundle in map(read_bundle, files) if bundle is not None]
        if found:
            return max(found, key=lambda bundle: parse(bundle.version) or ())
    return None


def unit_release(hello: messages.Hello | None, status: messages.Status | None) -> str:
    """The release the capture unit is running, from what it has said."""
    if status is not None and status.update is not None and status.update.release:
        return status.update.release
    if hello is None or parse(hello.software_version) is None:
        return ""
    return hello.software_version.split()[-1].lstrip("vV")


# ---------------------------------------------------------------------- updating the unit


class UnitUpdate:
    def __init__(self, cfg: UpdateConfig, service: Any) -> None:
        self.cfg = cfg
        self.service = service
        self.on_change: Callable[[], None] = lambda: None
        self.phase = IDLE
        self.release = ""
        self.sent = 0
        self.size = 0
        self.error = ""
        self.message = ""
        self._task: asyncio.Task | None = None
        self._bundle: PiBundle | None = None
        self._looked = 0.0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def bundle(self) -> PiBundle | None:
        if self._bundle is None or time.monotonic() - self._looked > 10.0:
            self._bundle = find_bundle(self.cfg)
            self._looked = time.monotonic()
        return self._bundle

    def _report(self, transfer: str = "") -> messages.UpdateReport | None:
        """What the unit last said of its updates; with `transfer`, of that attempt only."""
        status = self.service.pi_status
        report = status.update if status is not None else None
        if transfer and report is not None and report.transfer != transfer:
            return None
        return report

    def _why_not(self, bundle: PiBundle | None) -> str:
        """Why the unit cannot be given the bundle now, or "" if it can."""
        service = self.service
        if bundle is None:
            return "This PC has no release bundle for the capture unit."
        if not service.pi_connected:
            return "The capture unit is not connected."
        if not service.pi_supports_update:
            return (
                "The capture unit's software is too old to be updated from here: install "
                "the bundle on it by hand, once."
            )
        report = self._report()
        if report is None:
            return "Waiting to hear from the capture unit."
        if not report.managed:
            return (
                "The capture unit's software was started by hand, not by the kestrel "
                "launcher, so it cannot be updated from here."
            )
        return ""

    def state(self) -> dict[str, Any]:
        service = self.service
        bundle = self.bundle()
        running = unit_release(service.pi_hello, service.pi_status)
        report = self._report()
        why_not = self._why_not(bundle)
        return {
            "bundle": bundle.version if bundle is not None else "",
            "unit": running,
            "differs": bool(bundle is not None and running and bundle.version != running),
            "newer": bool(bundle is not None and running and newer(bundle.version, running)),
            "can_update": not why_not and not self.running,
            "why_not": why_not,
            # What the unit says of its last update: it went back, or refused a bundle.
            "unit_error": report.error if report is not None else "",
            "phase": self.phase,
            "release": self.release,
            "sent": self.sent,
            "size": self.size,
            "error": self.error,
            "message": self.message,
        }

    def start(self) -> None:
        """Begin sending the bundle. Raises UpdateRefused if that cannot be done now."""
        if self.running:
            raise UpdateRefused("an update of the capture unit is already under way")
        bundle = find_bundle(self.cfg)
        self._bundle, self._looked = bundle, time.monotonic()
        why_not = self._why_not(bundle)
        if why_not:
            raise UpdateRefused(why_not)
        if bundle.version == unit_release(self.service.pi_hello, self.service.pi_status):
            raise UpdateRefused(f"The capture unit is already on release {bundle.version}.")
        self.phase, self.release, self.sent, self.size = SENDING, bundle.version, 0, bundle.size
        self.error = self.message = ""
        self._task = asyncio.create_task(self._run(bundle), name="unit-update")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _set(self, phase: str) -> None:
        if phase != self.phase:
            self.phase = phase
            self.on_change()

    async def _run(self, bundle: PiBundle) -> None:
        try:
            await self._send_and_watch(bundle)
        except UpdateRefused as exc:
            self.error = str(exc)
            log.error("capture unit not updated to release %s: %s", bundle.version, exc)
            self._set(FAILED)
        except asyncio.CancelledError:
            self.error = "stopped"
            self.phase = FAILED
            raise
        except Exception as exc:
            log.exception("updating the capture unit failed")
            self.error = f"it failed on this PC: {exc}"
            self._set(FAILED)
        else:
            self.message = f"The capture unit is now on release {bundle.version}."
            log.warning("%s", self.message)
            self._set(DONE)
        self.on_change()

    async def _send_and_watch(self, bundle: PiBundle) -> None:
        service, release = self.service, bundle.version
        session = service.pi_hello  # a different hello later means the unit has restarted
        gone = "the capture unit disconnected while the bundle was being sent"
        transfer = uuid.uuid4().hex[:12]  # the unit repeats it in its reports on this attempt
        sha256 = await asyncio.to_thread(file_sha256, bundle.path)
        log.warning(
            "sending release %s to the capture unit (%.1f MB)", release, bundle.size / 2**20
        )
        if not service.send_to_pi(
            messages.UpdateBegin(
                release=release, size=bundle.size, sha256=sha256, transfer=transfer
            )
        ):
            raise UpdateRefused(gone)

        # The unit says whether it will take it: is there room, was it started by the launcher.
        deadline = time.monotonic() + self.cfg.reply_timeout_s
        while True:
            report = self._report(transfer)
            if report is not None:
                if report.state == messages.UPDATE_FAILED:
                    raise UpdateRefused(f"the capture unit refused it: {report.error}")
                if report.state == messages.UPDATE_RECEIVING:
                    break
            if service.pi_hello is not session:
                raise UpdateRefused(gone)
            if time.monotonic() > deadline:
                raise UpdateRefused("the capture unit did not answer")
            await asyncio.sleep(0.02)

        with open(bundle.path, "rb") as data:
            while block := await asyncio.to_thread(data.read, self.cfg.chunk_bytes):
                report = self._report(transfer)
                if report is not None and report.state == messages.UPDATE_FAILED:
                    raise UpdateRefused(f"the capture unit stopped it: {report.error}")
                chunk = messages.UpdateChunk(release=release, offset=self.sent)
                if service.pi_hello is not session or not service.send_to_pi(chunk, block):
                    raise UpdateRefused(gone)
                await service.drain_pi()
                self.sent += len(block)
                self.on_change()
        if not service.send_to_pi(messages.UpdateCommit(release=release)):
            raise UpdateRefused(gone)
        self._set(INSTALLING)

        # The unit checks and unpacks it, restarts, and says hello again from the new
        # release. If the new one cannot do that, the unit's launcher goes back to the
        # old one, which says hello instead and reports why.
        deadline = time.monotonic() + self.cfg.restart_timeout_s
        while True:
            await asyncio.sleep(0.05)
            hello = service.pi_hello
            report = self._report(transfer if hello is session else "")
            if hello is None:
                self._set(RESTARTING)
            elif hello is session:
                if report is not None and report.state == messages.UPDATE_FAILED:
                    raise UpdateRefused(f"the capture unit could not install it: {report.error}")
                if report is not None and report.state == messages.UPDATE_RESTARTING:
                    self._set(RESTARTING)
            elif unit_release(hello, service.pi_status) == release:
                return
            elif report is not None:  # it is back, on something else, and has said why
                raise UpdateRefused(
                    report.error
                    or f"the capture unit came back on release {unit_release(hello, None)}"
                )
            if time.monotonic() > deadline:
                raise UpdateRefused(
                    f"the capture unit did not come back within {self.cfg.restart_timeout_s:.0f} s"
                )


# ---------------------------------------------------------------------- updating this app


@dataclass(frozen=True)
class AppRelease:
    version: str
    page: str  # the release's page, for people
    installer: str  # where the installer is downloaded from, or "" if it has none
    name: str
    size: int
    sha256: str  # "" if the release page does not give one


def _allowed(url: str, asked: str) -> bool:
    """A download address is taken only over https, or from the server that was asked."""
    link, source = urllib.parse.urlsplit(url), urllib.parse.urlsplit(asked)
    return link.scheme == "https" or (link.scheme, link.netloc) == (source.scheme, source.netloc)


def parse_release(document: Any, asked: str) -> AppRelease:
    """GitHub's description of a release, as far as this app needs it."""
    if not isinstance(document, dict) or not isinstance(document.get("tag_name"), str):
        raise UpdateRefused("the release page's answer was not understood")
    version = document["tag_name"].lstrip("vV")
    if parse(version) is None:
        raise UpdateRefused(f"the newest release is called '{document['tag_name']}'")
    installer = name = sha256 = ""
    size = 0
    for asset in document.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        asset_name = str(asset.get("name", ""))
        url = str(asset.get("browser_download_url", ""))
        if (
            asset_name.startswith(INSTALLER_PREFIX)
            and asset_name.endswith(".exe")
            and "/" not in asset_name
            and "\\" not in asset_name
            and _allowed(url, asked)
        ):
            installer, name, size = url, asset_name, int(asset.get("size") or 0)
            digest = str(asset.get("digest") or "")
            sha256 = digest.removeprefix("sha256:") if digest.startswith("sha256:") else ""
            break
    return AppRelease(
        version=version,
        page=str(document.get("html_url", "")),
        installer=installer,
        name=name,
        size=size,
        sha256=sha256,
    )


def _open(url: str, timeout_s: float):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    )
    return urllib.request.urlopen(request, timeout=timeout_s)  # noqa: S310


def _run_installer(path: Path) -> None:
    """Start the installer, on its own: it outlives this app, which it replaces."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    # os.startfile would show the wizard. These switches run it with a progress bar only.
    subprocess.Popen(  # noqa: S603
        [str(path), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
        creationflags=flags,
        close_fds=True,
    )


class AppUpdate:
    """This app's own update: ask, download, run the installer."""

    def __init__(self, cfg: UpdateConfig) -> None:
        self.cfg = cfg
        self.on_change: Callable[[], None] = lambda: None
        # Set by the app that hosts the service: ends it, so the installer can replace it.
        self.on_quit: Callable[[], None] | None = None
        self.run_installer: Callable[[Path], None] = _run_installer
        self.phase = IDLE  # idle, checking, checked, downloading, installing, failed
        self.latest: AppRelease | None = None
        self.received = 0
        self.error = ""
        self.message = ""
        self._busy = asyncio.Lock()

    @property
    def can_install(self) -> bool:
        """Only the installed Windows app can be replaced by an installer."""
        return bool(getattr(sys, "frozen", False)) and sys.platform == "win32"

    def state(self) -> dict[str, Any]:
        latest = self.latest
        return {
            "version": __version__,
            "enabled": bool(self.cfg.releases_url),
            "phase": self.phase,
            "latest": latest.version if latest else "",
            "newer": bool(latest and newer(latest.version, __version__)),
            "page": latest.page if latest else "",
            "installer": bool(latest and latest.installer),
            "can_install": self.can_install,
            "received": self.received,
            "size": latest.size if latest else 0,
            "error": self.error,
            "message": self.message,
        }

    def _set(self, phase: str) -> None:
        self.phase = phase
        self.on_change()

    def _fail(self, text: str) -> UpdateRefused:
        self.error = text
        self._set(FAILED)
        return UpdateRefused(text)

    async def check(self) -> AppRelease:
        """Ask the release page for the newest release. Raises UpdateRefused."""
        if not self.cfg.releases_url:
            raise UpdateRefused("update.releases_url is empty: this app does not look for updates")
        async with self._busy:
            self.error = self.message = ""
            self._set("checking")
            try:
                document = await asyncio.to_thread(self._fetch_json)
                self.latest = parse_release(document, self.cfg.releases_url)
            except UpdateRefused as exc:
                raise self._fail(str(exc)) from exc
            if newer(self.latest.version, __version__):
                self.message = f"Release {self.latest.version} is available."
            else:
                self.message = f"This is the newest release ({__version__})."
            self._set("checked")
            return self.latest

    def _fetch_json(self) -> Any:
        try:
            with _open(self.cfg.releases_url, self.cfg.http_timeout_s) as reply:
                return json.loads(reply.read(4 * 1024 * 1024))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise UpdateRefused("no release has been published yet") from exc
            raise UpdateRefused(f"the release page answered {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise UpdateRefused(f"could not reach the release page: {exc}") from exc

    async def install(self) -> Path:
        """Download the newest release's installer and run it. Returns where it was put."""
        latest = self.latest
        if latest is None or not newer(latest.version, __version__):
            raise UpdateRefused("there is no newer release: check for one first")
        if not latest.installer:
            raise UpdateRefused(f"release {latest.version} has no installer: see {latest.page}")
        async with self._busy:
            self.error = self.message = ""
            self.received = 0
            self._set("downloading")
            loop = asyncio.get_running_loop()
            try:
                path = await asyncio.to_thread(
                    self._download, latest, lambda: loop.call_soon_threadsafe(self.on_change)
                )
            except UpdateRefused as exc:
                raise self._fail(str(exc)) from exc
            if not self.can_install:
                self.message = (
                    f"Release {latest.version}'s installer is at {path}. This is not the "
                    "installed app, so it was not run."
                )
                self._set("checked")
                return path
            try:
                self.run_installer(path)
            except OSError as exc:
                raise self._fail(f"could not start the installer: {exc}") from exc
            self.message = f"Installing release {latest.version}. This app closes now."
            self._set("installing")
            log.warning("release %s's installer started; closing", latest.version)
            if self.on_quit is not None:
                self.on_quit()
            return path

    def _download(self, latest: AppRelease, progress: Callable[[], None]) -> Path:
        folder = Path(self.cfg.download_dir)
        folder.mkdir(parents=True, exist_ok=True)
        path, part = folder / latest.name, folder / (latest.name + ".part")
        digest = hashlib.sha256()
        last = 0.0
        try:
            with _open(latest.installer, self.cfg.http_timeout_s) as reply, open(part, "wb") as out:
                while block := reply.read(256 * 1024):
                    out.write(block)
                    digest.update(block)
                    self.received += len(block)
                    if time.monotonic() - last > 0.25:
                        last = time.monotonic()
                        progress()
        except (OSError, ValueError) as exc:
            with contextlib.suppress(OSError):
                part.unlink()
            raise UpdateRefused(f"the download failed: {exc}") from exc
        wrong = ""
        if latest.size and self.received != latest.size:
            wrong = f"{self.received} bytes arrived, not {latest.size}"
        elif latest.sha256 and digest.hexdigest() != latest.sha256.lower():
            wrong = "its SHA-256 is not the one the release page gives"
        if wrong:
            part.unlink()
            raise UpdateRefused(f"the installer was damaged on the way: {wrong}")
        os.replace(part, path)
        return path
