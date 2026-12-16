"""Taking a new release of the capture software from the PC (project notes 10.16).

The PC sends a bundle in pieces over the link the shots go the other way on. This
module writes it to <home>/incoming/, checks it, and has the launcher's code unpack
it beside the running release and mark it for trial. The daemon then stops with
launcher.RESTART_CODE and the launcher starts the new release. Nothing here touches
the release that is running, so a bundle that is refused or damaged costs nothing.

Only a daemon started by the launcher can be updated this way: one run by hand from a
source tree has no releases folder to install into, and says so.
"""

import hashlib
import logging
import os
import shutil
from pathlib import Path

from kestrel.protocol import messages

from . import launcher

log = logging.getLogger(__name__)

# Room wanted on the disk for a bundle of a given size: the bundle itself, and its
# packages unpacked.
_SPACE_FACTOR = 5


class UpdateError(RuntimeError):
    """An update that cannot go ahead. The text goes to the Setup page."""


class UpdateReceiver:
    def __init__(self, home: Path | None, release: str = "", trial_marker: str = "") -> None:
        self.home = home
        self.release = release
        self._trial_marker = trial_marker
        self.state = messages.UPDATE_IDLE
        self.incoming = ""
        self.transfer = ""
        self.received = 0
        self.size = 0
        self.error = ""
        self._sha256 = ""
        self._digest = hashlib.sha256()
        self._file = None
        if home is not None:
            failed = launcher.read_state(home).get("failed")
            if isinstance(failed, dict) and failed.get("release"):
                self.state = messages.UPDATE_FAILED
                self.error = (
                    f"release {failed['release']} was installed, but {failed.get('reason', '')}. "
                    f"The unit went back to release {release or 'before'}."
                )
                log.error("%s", self.error)

    @classmethod
    def from_environment(cls) -> "UpdateReceiver":
        """What the launcher said when it started this daemon, if one did."""
        home = os.environ.get(launcher.ENV_HOME)
        release = os.environ.get(launcher.ENV_RELEASE, "")
        if not home or not release:
            return cls(None)
        return cls(Path(home), release, os.environ.get(launcher.ENV_TRIAL_MARKER, ""))

    @property
    def managed(self) -> bool:
        return self.home is not None

    def report(self) -> messages.UpdateReport:
        return messages.UpdateReport(
            managed=self.managed,
            release=self.release,
            state=self.state,
            incoming=self.incoming,
            transfer=self.transfer,
            received=self.received,
            size=self.size,
            error=self.error,
        )

    def reached_pc(self) -> None:
        """The PC has answered this daemon's hello: a release on trial has passed."""
        if not self._trial_marker:
            return
        try:
            Path(self._trial_marker).write_text(self.release, encoding="utf-8")
        except OSError as exc:
            log.error("could not tell the launcher that the PC was reached: %s", exc)
        else:
            log.info("release %s has reached the PC", self.release)
        self._trial_marker = ""

    # ------------------------------------------------------------------ the bundle arriving

    def _path(self) -> Path:
        return self.home / "incoming" / f"{self.incoming}.bundle"

    def _close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def _refuse(self, text: str) -> UpdateError:
        self._close()
        self.state = messages.UPDATE_FAILED
        self.error = text
        if self.home is not None:
            shutil.rmtree(self.home / "incoming", ignore_errors=True)
        return UpdateError(text)

    def begin(self, message: messages.UpdateBegin) -> None:
        self._close()
        self.incoming, self.received, self.size = message.release, 0, message.size
        self.transfer = message.transfer
        self._sha256 = message.sha256
        self._digest = hashlib.sha256()
        self.error = ""
        if not self.managed:
            raise self._refuse(
                "this capture daemon was not started by the kestrel launcher, so there is "
                "nowhere to install a release"
            )
        if message.release == self.release:
            raise self._refuse(f"release {message.release} is the one already running")
        if not 0 < message.size <= launcher.MAX_BUNDLE_BYTES:
            raise self._refuse(f"a bundle of {message.size} bytes cannot be right")
        try:
            folder = self.home / "incoming"
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            free = shutil.disk_usage(folder).free
            if free < _SPACE_FACTOR * message.size:
                raise self._refuse(
                    f"not enough room on the capture unit's disk: {free // 2**20} MB free, "
                    f"about {_SPACE_FACTOR * message.size // 2**20} MB wanted"
                )
            self._file = open(self._path(), "wb")  # noqa: SIM115  (kept open across messages)
        except OSError as exc:
            raise self._refuse(f"could not make room for the bundle: {exc}") from exc
        self.state = messages.UPDATE_RECEIVING
        log.warning(
            "release %s is arriving from the PC (%d kB)", message.release, message.size // 1024
        )

    def chunk(self, message: messages.UpdateChunk, payload: bytes | memoryview) -> None:
        if self.state != messages.UPDATE_RECEIVING or self._file is None:
            return  # left over from a transfer that was refused: the PC hears why in Status
        if message.release != self.incoming or message.offset != self.received:
            raise self._refuse(
                f"the bundle arrived out of order (byte {message.offset} of {message.release}, "
                f"expected byte {self.received} of {self.incoming})"
            )
        if self.received + len(payload) > self.size:
            raise self._refuse("the bundle is longer than it was announced")
        try:
            self._file.write(payload)
        except OSError as exc:
            raise self._refuse(f"could not write the bundle: {exc}") from exc
        self._digest.update(payload)
        self.received += len(payload)

    def commit(self, message: messages.UpdateCommit) -> None:
        """Check the bundle and install it for trial. The caller then restarts the daemon."""
        if self.state != messages.UPDATE_RECEIVING or message.release != self.incoming:
            if self.state == messages.UPDATE_FAILED:
                raise UpdateError(self.error)
            raise self._refuse(f"release {message.release} was not being received")
        self._close()
        if self.received != self.size:
            raise self._refuse(f"only {self.received} of the bundle's {self.size} bytes arrived")
        if self._digest.hexdigest() != self._sha256.lower():
            raise self._refuse("the bundle was damaged on the way: its SHA-256 does not match")
        self.state = messages.UPDATE_INSTALLING
        try:
            name = launcher.install(self.home, self._path(), release=self.incoming)
            launcher.activate(self.home, name, trial=True)
        except launcher.InstallError as exc:
            raise self._refuse(str(exc)) from exc
        except OSError as exc:
            raise self._refuse(f"could not install the release: {exc}") from exc
        shutil.rmtree(self.home / "incoming", ignore_errors=True)
        self.state = messages.UPDATE_RESTARTING
        log.warning("release %s is installed; restarting into it", name)
