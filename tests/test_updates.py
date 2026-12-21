"""Releases and updates (project notes 10.16): the version number, the capture unit's
bundle, the launcher that runs and replaces releases, the daemon taking a bundle from
the PC, and the PC app's own update. The last two tests run the whole thing: the real
service sends a bundle to a real daemon that the real launcher started."""

import asyncio
import functools
import hashlib
import http.server
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

from kestrel.analysis import update as pc_update
from kestrel.analysis import viewer as pc_viewer
from kestrel.analysis.config import AnalysisConfig, UpdateConfig, ViewerConfig
from kestrel.analysis.service import AnalysisService
from kestrel.analysis.viewer import Viewer
from kestrel.capture import launcher
from kestrel.capture.update import UpdateError, UpdateReceiver
from kestrel.protocol import messages
from kestrel.protocol import version as release_version
from kestrel.protocol.version import __version__
from kestrel.tools import release

REPO = Path(__file__).resolve().parents[1]
TAG = launcher.python_tag()


def scenario(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 300))

    return wrapper


def small_bundle(folder: Path, version: str, *, tag: str = TAG, **kwargs) -> Path:
    """A bundle with one small file where the packages would be."""
    site = folder / f"site-of-{version}"
    (site / "pkg").mkdir(parents=True, exist_ok=True)
    (site / "pkg" / "about.txt").write_text(f"release {version}\n", encoding="utf-8")
    extras = {"launcher.py": b"# a newer launcher\n", "config/capture.toml": b'host = "x"\n'}
    kwargs.setdefault("platform", "any")
    return release.pack(
        folder / release.bundle_name(version), version, {tag: site}, extras=extras, **kwargs
    )


# ---------------------------------------------------------------------- the version


def test_every_package_carries_the_release_version():
    assert set(release.versions().values()) == {__version__}, release.versions()
    assert release_version.parse(__version__) is not None


def test_versions_compare_as_numbers(tmp_path):
    assert release_version.newer("0.10.0", "0.9.3")
    assert release_version.newer("v1.0.0", "kestrel-capture 0.9.3")
    assert not release_version.newer("0.2.0", "0.2.0")
    assert not release_version.newer("sim-0.1.0", "0.0.1")  # not a version: never newer

    for name in (*release.VERSIONED, release.VERSION_FILE):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / name, tmp_path / name)
    assert len(release.bump("7.8.9", tmp_path)) == len(release.VERSIONED) + 1
    assert set(release.versions(tmp_path).values()) == {"7.8.9"}
    assert release.bump("7.8.9", tmp_path) == []
    with pytest.raises(release.ReleaseError):
        release.bump("7.8", tmp_path)


# ---------------------------------------------------------------------- bundles


def test_a_bundle_is_installed_file_by_file_against_its_hashes(tmp_path):
    home = tmp_path / "home"
    bundle = small_bundle(tmp_path, "1.0.0")
    assert small_bundle(tmp_path / "again", "1.0.0").read_bytes() == bundle.read_bytes()
    about = release.describe(bundle)
    assert about["version"] == "1.0.0" and about["python"] == [TAG]

    assert launcher.install(home, bundle, sha256=about["sha256"]) == "1.0.0"
    assert (home / "releases/1.0.0/site/pkg/about.txt").read_text() == "release 1.0.0\n"
    assert launcher.current_release(home) == "1.0.0"  # the only one there is
    launcher.activate(home, "1.0.0", trial=False)
    assert launcher.read_state(home) == {"current": "1.0.0"}
    assert launcher.seed_config(home, "1.0.0") == ["capture.toml"]
    (home / "config/capture.toml").write_text("mine", encoding="utf-8")
    assert launcher.seed_config(home, "1.0.0") == []  # settings that are there are kept
    assert (home / "config/capture.toml").read_text() == "mine"

    with pytest.raises(launcher.InstallError, match="the one in use"):
        launcher.install(home, bundle)
    with pytest.raises(launcher.InstallError, match="SHA-256"):
        launcher.install(home, small_bundle(tmp_path, "1.0.1"), sha256="00" * 32)
    with pytest.raises(launcher.InstallError, match="not 1.0.2 as announced"):
        launcher.install(home, small_bundle(tmp_path, "1.0.1"), release="1.0.2")
    with pytest.raises(launcher.InstallError, match="no packages for this Python"):
        launcher.install(home, small_bundle(tmp_path, "1.0.3", tag="cp39"))
    with pytest.raises(launcher.InstallError, match="the bundle is for linux-riscv"):
        launcher.install(home, small_bundle(tmp_path, "1.0.4", platform="linux-riscv"))
    junk = tmp_path / "junk.tar.gz"
    junk.write_bytes(b"this is not a bundle")
    with pytest.raises(launcher.InstallError, match="not a kestrel bundle"):
        launcher.install(home, junk)
    assert launcher.installed(home) == ["1.0.0"]
    assert sorted(p.name for p in (home / "releases").iterdir()) == ["1.0.0"]  # nothing half-made


def rewritten(bundle: Path, out: Path, change) -> Path:
    """A copy of `bundle` with `change(name, data)` applied to each file: it returns
    the (name, data) to store, or None to leave the file out."""
    with tarfile.open(bundle, "r:gz") as source, tarfile.open(out, "w:gz") as target:
        for member in source:
            kept = change(member.name, source.extractfile(member).read())
            if kept is not None:
                info = tarfile.TarInfo(kept[0])
                info.size = len(kept[1])
                target.addfile(info, io.BytesIO(kept[1]))
    return out


def test_a_damaged_or_dishonest_bundle_is_refused(tmp_path):
    home = tmp_path / "home"
    good = small_bundle(tmp_path, "2.0.0")
    site_file = f"site-{TAG}/pkg/about.txt"

    def install(change, match):
        with pytest.raises(launcher.InstallError, match=match):
            launcher.install(home, rewritten(good, tmp_path / "bad.tar.gz", change))
        assert launcher.installed(home) == []
        assert not list((home / "releases").glob("*"))

    install(lambda n, d: (n, b"changed" if n == site_file else d), "does not match its hash")
    install(lambda n, d: None if n == site_file else (n, d), "1 files are missing")
    install(lambda n, d: ("../outside.txt", d) if n == "launcher.py" else (n, d), "not allowed")

    def extra(name, data):  # a file the manifest does not list
        return (name, data)

    with tarfile.open(good, "r:gz") as source:
        names = source.getnames()
    out = tmp_path / "extra.tar.gz"
    with tarfile.open(good, "r:gz") as source, tarfile.open(out, "w:gz") as target:
        for member in source:
            target.addfile(member, source.extractfile(member))
        info = tarfile.TarInfo(f"site-{TAG}/sneaked.py")
        info.size = 4
        target.addfile(info, io.BytesIO(b"x=1\n"))
    assert f"site-{TAG}/sneaked.py" not in names
    with pytest.raises(launcher.InstallError, match="does not list"):
        launcher.install(home, out)
    assert not (tmp_path / "outside.txt").exists()


def test_the_pi_bundle_gets_the_pis_hardware_settings():
    text = release.pi_config((REPO / "config" / "capture.toml").read_text(encoding="utf-8"))
    assert 'backend = "galaxy"' in text and 'controller_port = "/dev/ttyAMA0"' in text
    assert 'listen = "0.0.0.0"' in text  # provision.sh adds the key this needs
    with pytest.raises(release.ReleaseError):
        release.pi_config(text)  # the lines it changes are gone: say so, do not guess
    extras = release.bundle_extras()
    assert set(extras) == {*release.EXTRAS, "config/capture.toml"}
    assert extras["pi/provision.sh"].startswith(b"#!/bin/bash\n")
    assert b'backend = "galaxy"' in extras["config/capture.toml"]


def test_files_for_the_pi_get_unix_line_endings_from_a_windows_checkout(tmp_path):
    for name, source in {**release.EXTRAS, "config/capture.toml": "config/capture.toml"}.items():
        (tmp_path / source).parent.mkdir(parents=True, exist_ok=True)
        unix = (REPO / source).read_bytes().replace(b"\r\n", b"\n")
        (tmp_path / source).write_bytes(unix.replace(b"\n", b"\r\n"))  # as git on Windows may
        assert name
    extras = release.bundle_extras(tmp_path)
    assert all(b"\r" not in data for data in extras.values())
    assert extras["launcher.py"] == release.bundle_extras()["launcher.py"]
    (tmp_path / release.EXTRAS["pi/provision.sh"]).unlink()
    with pytest.raises(release.ReleaseError, match="provision.sh is missing"):
        release.bundle_extras(tmp_path)


# ---------------------------------------------------------------------- the launcher

GOOD = "import os, pathlib; pathlib.Path(os.environ['KESTREL_TRIAL_MARKER']).write_text('ok')"
STEADY = "import os; assert 'KESTREL_TRIAL_MARKER' not in os.environ"
CRASH = "import sys; sys.exit(3)"
HANG = "import time; time.sleep(600)"


def two_releases(tmp_path) -> Path:
    """A home with release 1.0.0 in use and 2.0.0 installed for trial."""
    home = tmp_path / "home"
    launcher.activate(home, launcher.install(home, small_bundle(tmp_path, "1.0.0")), trial=False)
    launcher.activate(home, launcher.install(home, small_bundle(tmp_path, "2.0.0")), trial=True)
    assert launcher.read_state(home) == {
        "current": "2.0.0",
        "previous": "1.0.0",
        "trial": {"release": "2.0.0", "attempts": 0},
    }
    return home


def run_launcher(home: Path, scripts: dict[str, str], **kwargs) -> tuple[int, list[str]]:
    started = []

    def command(home, release, arguments):
        started.append(release)
        return [sys.executable, "-c", scripts[release]]

    kwargs.setdefault("restart_delay_s", 0.01)
    kwargs.setdefault("poll_s", 0.01)
    code = launcher.run(home, [], command=command, **kwargs)
    return code, started


def test_a_release_on_trial_stays_once_it_has_reached_the_pc(tmp_path):
    home = two_releases(tmp_path)
    # The trial daemon leaves the marker and carries on; stopped by the launcher's caller.
    stop = threading.Event()
    result = []
    script = GOOD + "; import time; time.sleep(600)"
    runner = threading.Thread(
        target=lambda: result.append(run_launcher(home, {"2.0.0": script}, stop=stop))
    )
    runner.start()
    try:
        for _ in range(600):
            if "trial" not in launcher.read_state(home):
                break
            threading.Event().wait(0.05)
    finally:
        stop.set()
        runner.join(30)
    assert result == [(0, ["2.0.0"])]
    assert launcher.read_state(home) == {"current": "2.0.0", "previous": "1.0.0"}
    assert not (home / launcher.TRIAL_MARKER).exists()
    assert launcher.installed(home) == ["1.0.0", "2.0.0"]  # the one before is kept


def test_a_release_that_keeps_stopping_is_taken_back(tmp_path):
    home = two_releases(tmp_path)
    code, started = run_launcher(home, {"2.0.0": CRASH, "1.0.0": STEADY})
    assert code == 0 and started == ["2.0.0", "2.0.0", "2.0.0", "1.0.0"]
    state = launcher.read_state(home)
    assert state["current"] == "1.0.0" and "trial" not in state and "previous" not in state
    assert state["failed"]["release"] == "2.0.0"
    assert "stopped 3 times before it had reached the PC" in state["failed"]["reason"]
    assert launcher.installed(home) == ["1.0.0"]  # the failed one is removed

    # The daemon that is running again tells the PC what happened.
    receiver = UpdateReceiver(home, "1.0.0")
    report = receiver.report()
    assert report.state == messages.UPDATE_FAILED and report.release == "1.0.0"
    assert "release 2.0.0 was installed, but it stopped 3 times" in report.error
    assert "went back to release 1.0.0" in report.error


def test_a_release_that_never_reaches_the_pc_is_taken_back(tmp_path):
    home = two_releases(tmp_path)
    code, started = run_launcher(home, {"2.0.0": HANG, "1.0.0": STEADY}, trial_timeout_s=0.5)
    assert code == 0 and started == ["2.0.0", "1.0.0"]
    state = launcher.read_state(home)
    assert state["current"] == "1.0.0"
    assert "did not reach the PC within" in state["failed"]["reason"]


def test_a_trial_survives_a_restart_of_the_launcher_and_counts_on(tmp_path):
    home = two_releases(tmp_path)
    state = launcher.read_state(home)
    state["trial"]["attempts"] = 2  # the power went twice while it was starting
    launcher.write_state(home, state)
    code, started = run_launcher(home, {"2.0.0": CRASH, "1.0.0": STEADY})
    assert code == 0 and started == ["2.0.0", "1.0.0"]


def test_with_nothing_to_go_back_to_the_release_is_kept(tmp_path):
    home = tmp_path / "home"
    launcher.activate(home, launcher.install(home, small_bundle(tmp_path, "1.0.0")), trial=False)
    assert launcher.roll_back(home, "taken back by hand") == ""
    assert launcher.current_release(home) == "1.0.0"
    # A daemon that fails with no trial is started again, with a growing wait, for ever.
    stop = threading.Event()
    started = []

    def command(home, release, arguments):
        started.append(release)
        if len(started) == 3:
            stop.set()
        return [sys.executable, "-c", CRASH]

    assert launcher.run(home, [], command=command, restart_delay_s=0.01, stop=stop) == 0
    assert started == ["1.0.0"] * 3
    assert launcher.run(tmp_path / "empty", [], stop=stop) == 0  # already stopped
    assert launcher.run(tmp_path / "empty", []) == 2  # nothing installed


def test_installing_by_hand_from_the_command_line(tmp_path, capsys):
    home = tmp_path / "home"
    first = small_bundle(tmp_path, "1.0.0")
    assert launcher.main(["install", str(first), "--home", str(home)]) == 0
    assert (home / "launcher.py").read_text() == "# a newer launcher\n"
    assert (home / "config/capture.toml").is_file()
    assert launcher.main(["install", str(first), "--home", str(home)]) == 0  # again: harmless
    assert "already installed" in capsys.readouterr().out
    assert (
        launcher.main(["install", str(small_bundle(tmp_path, "1.1.0")), "--home", str(home)]) == 0
    )
    assert launcher.read_state(home) == {"current": "1.1.0", "previous": "1.0.0"}  # no trial
    assert launcher.main(["status", "--home", str(home)]) == 0
    assert "in use:    1.1.0" in capsys.readouterr().out
    assert launcher.main(["rollback", "--home", str(home)]) == 0
    assert launcher.current_release(home) == "1.0.0"
    assert launcher.main(["install", str(tmp_path / "missing.tar.gz"), "--home", str(home)]) == 1


# ---------------------------------------------------------------------- the daemon's receiver


def send(receiver: UpdateReceiver, bundle: Path, *, release: str, piece: int = 100, **changes):
    data = bundle.read_bytes()
    begin = {"release": release, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    begin.update(changes)
    receiver.begin(messages.UpdateBegin(transfer="t1", **begin))
    for offset in range(0, len(data), piece):
        receiver.chunk(
            messages.UpdateChunk(release=release, offset=offset), data[offset : offset + piece]
        )
    receiver.commit(messages.UpdateCommit(release=release))


def test_the_daemon_installs_a_bundle_for_trial(tmp_path):
    home = tmp_path / "home"
    launcher.activate(home, launcher.install(home, small_bundle(tmp_path, "1.0.0")), trial=False)
    receiver = UpdateReceiver(home, "1.0.0")
    assert receiver.report() == messages.UpdateReport(managed=True, release="1.0.0")

    send(receiver, small_bundle(tmp_path, "2.0.0"), release="2.0.0")
    report = receiver.report()
    assert report.state == messages.UPDATE_RESTARTING and report.transfer == "t1"
    assert report.received == report.size > 0
    state = launcher.read_state(home)
    assert state["current"] == "2.0.0" and state["trial"] == {"release": "2.0.0", "attempts": 0}
    assert not (home / "incoming").exists()

    # The new release's daemon, started on trial, passes it by reaching the PC.
    marker = home / launcher.TRIAL_MARKER
    trial = UpdateReceiver(home, "2.0.0", str(marker))
    assert not marker.exists()
    trial.reached_pc()
    assert marker.read_text() == "2.0.0"


def test_the_daemon_refuses_what_it_cannot_install(tmp_path):
    home = tmp_path / "home"
    launcher.activate(home, launcher.install(home, small_bundle(tmp_path, "1.0.0")), trial=False)
    next_bundle = small_bundle(tmp_path, "2.0.0")

    def refused(match, **kwargs):
        receiver = UpdateReceiver(home, "1.0.0")
        with pytest.raises(UpdateError, match=match):
            send(receiver, next_bundle, **kwargs)
        report = receiver.report()
        assert report.state == messages.UPDATE_FAILED and report.error
        assert launcher.read_state(home) == {"current": "1.0.0"}
        assert not (home / "incoming").exists()
        return receiver

    refused("already running", release="1.0.0")
    refused("SHA-256 does not match", release="2.0.0", sha256="ab" * 32)
    refused("is release 2.0.0, not 2.0.1", release="2.0.1")
    refused("cannot be right", release="2.0.0", size=0)
    size = next_bundle.stat().st_size
    refused(f"only {size} of the bundle's {size + 1} bytes", release="2.0.0", size=size + 1)

    receiver = UpdateReceiver(home, "1.0.0")
    receiver.begin(messages.UpdateBegin(release="2.0.0", size=1000, sha256="", transfer="t2"))
    with pytest.raises(UpdateError, match="out of order"):
        receiver.chunk(messages.UpdateChunk(release="2.0.0", offset=50), b"x" * 10)
    receiver.chunk(messages.UpdateChunk(release="2.0.0", offset=0), b"x")  # ignored now
    with pytest.raises(UpdateError, match="out of order"):
        receiver.commit(messages.UpdateCommit(release="2.0.0"))

    by_hand = UpdateReceiver(None)  # a daemon run from a source tree
    assert by_hand.report() == messages.UpdateReport()
    with pytest.raises(UpdateError, match="not started by the kestrel launcher"):
        by_hand.begin(messages.UpdateBegin(release="2.0.0", size=10, sha256=""))
    by_hand.reached_pc()  # nothing to do, and no error


# ---------------------------------------------------------------------- the PC's side


def test_the_pc_finds_the_newest_bundle_it_has(tmp_path):
    cfg = UpdateConfig(pi_bundle=str(tmp_path / "bundles"))
    assert pc_update.find_bundle(cfg) is None
    for version in ("0.9.0", "0.10.0", "0.2.0"):
        small_bundle(tmp_path / "bundles", version)
    (tmp_path / "bundles" / "kestrel-pi-9.9.9.tar.gz").write_bytes(b"not a bundle")
    found = pc_update.find_bundle(cfg)
    assert found.version == "0.10.0" and found.size == found.path.stat().st_size
    one = UpdateConfig(pi_bundle=str(tmp_path / "bundles" / "kestrel-pi-0.2.0.tar.gz"))
    assert pc_update.find_bundle(one).version == "0.2.0"
    assert pc_update.BUNDLE_NAME == launcher.BUNDLE_NAME
    assert pc_update.BUNDLE_FORMAT == launcher.BUNDLE_FORMAT

    hello = messages.Hello(software_version="kestrel-capture 0.3.1", camera_serials=[])
    assert pc_update.unit_release(hello, None) == "0.3.1"
    report = messages.UpdateReport(managed=True, release="0.4.0")
    status = messages.Status(ready=True, ball_detected=False, update=report)
    assert pc_update.unit_release(hello, status) == "0.4.0"
    assert (
        pc_update.unit_release(messages.Hello(software_version="pi", camera_serials=[]), None) == ""
    )


class ReleasePage:
    """A stand-in for GitHub's release page, on this computer."""

    def __init__(self, version: str, installer: bytes = b"MZ installer", **asset) -> None:
        self.version, self.installer, self.asset = version, installer, asset
        self.agents: list[str] = []
        page = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                page.agents.append(self.headers.get("User-Agent", ""))
                if self.path == "/latest":
                    body = json.dumps(page.document()).encode()
                elif self.path == "/files/" + page.name:
                    body = page.installer
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def name(self) -> str:
        return f"kestrel-setup-{self.version}.exe"

    def document(self) -> dict:
        asset = {
            "name": self.name,
            "browser_download_url": f"{self.url}/files/{self.name}",
            "size": len(self.installer),
            "digest": "sha256:" + hashlib.sha256(self.installer).hexdigest(),
        }
        asset.update(self.asset)
        other = {"name": "kestrel-pi-9.tar.gz", "browser_download_url": self.url + "/x"}
        return {
            "tag_name": "v" + self.version,
            "html_url": self.url + "/release",
            "assets": [other, asset],
        }

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def app_update(tmp_path, page: ReleasePage) -> pc_update.AppUpdate:
    cfg = UpdateConfig(releases_url=page.url + "/latest", download_dir=str(tmp_path / "updates"))
    return pc_update.AppUpdate(cfg)


@scenario
async def test_the_app_finds_downloads_and_runs_a_newer_installer(tmp_path, monkeypatch):
    page = ReleasePage("99.0.0")
    try:
        app = app_update(tmp_path, page)
        assert app.state()["phase"] == "idle" and not app.state()["newer"]
        with pytest.raises(pc_update.UpdateRefused, match="check for one first"):
            await app.install()
        latest = await app.check()
        assert latest.version == "99.0.0" and latest.name == page.name
        state = app.state()
        assert state["newer"] and state["installer"] and state["latest"] == "99.0.0"
        assert page.agents == [pc_update.USER_AGENT]  # and nothing about this PC

        # From a source tree the installer is fetched and checked, but not run.
        ran, quit_asked = [], []
        app.run_installer, app.on_quit = ran.append, lambda: quit_asked.append(True)
        path = await app.install()
        assert path.read_bytes() == page.installer and not ran
        assert "was not run" in app.state()["message"]

        # The installed app runs it and closes.
        monkeypatch.setattr(pc_update.AppUpdate, "can_install", True)
        assert await app.install() == path
        assert ran == [path] and quit_asked == [True]
        assert app.state()["phase"] == "installing"
    finally:
        page.close()


@scenario
async def test_the_app_refuses_a_bad_release_page_or_a_damaged_installer(tmp_path):
    older = ReleasePage("0.0.1")
    damaged = ReleasePage("99.0.0", digest="sha256:" + "12" * 32)
    short = ReleasePage("99.0.0", size=5)
    elsewhere = ReleasePage("99.0.0", browser_download_url="http://203.0.113.9/kestrel-setup.exe")
    try:
        app = app_update(tmp_path, older)
        await app.check()
        assert not app.state()["newer"] and "newest release" in app.state()["message"]
        with pytest.raises(pc_update.UpdateRefused, match="no newer release"):
            await app.install()

        for page, match in ((damaged, "SHA-256"), (short, "bytes arrived, not 5")):
            app = app_update(tmp_path, page)
            await app.check()
            with pytest.raises(pc_update.UpdateRefused, match=match):
                await app.install()
            assert app.state()["phase"] == "failed"
            assert not list((tmp_path / "updates").glob("*"))  # nothing left to run by mistake

        app = app_update(tmp_path, elsewhere)  # a download from some other, plain-http place
        await app.check()
        assert not app.state()["installer"]
        with pytest.raises(pc_update.UpdateRefused, match="has no installer"):
            await app.install()

        gone = pc_update.AppUpdate(UpdateConfig(releases_url=older.url + "/nothing"))
        with pytest.raises(pc_update.UpdateRefused, match="no release has been published"):
            await gone.check()
        off = pc_update.AppUpdate(UpdateConfig(releases_url=""))
        assert not off.state()["enabled"]
        with pytest.raises(pc_update.UpdateRefused, match="does not look for updates"):
            await off.check()
    finally:
        for page in (older, damaged, short, elsewhere):
            page.close()
    unreachable = pc_update.AppUpdate(UpdateConfig(releases_url=older.url + "/latest"))
    with pytest.raises(pc_update.UpdateRefused, match="could not reach the release page"):
        await unreachable.check()
    with pytest.raises(pc_update.UpdateRefused, match="not understood"):
        pc_update.parse_release(["no"], "https://example.invalid")


# ---------------------------------------------------------------------- the whole thing


def source_bundle(folder: Path, version: str, *, broken: bool = False) -> Path:
    """A bundle of this source tree's capture daemon, saying that it is `version`. The
    third-party packages are not in it: the daemon under test finds this
    environment's."""
    site = folder / f"site-of-{version}"
    for package in ("protocol", "capture"):
        shutil.copytree(
            REPO / package / "src" / "kestrel" / package,
            site / "kestrel" / package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    stated = site / "kestrel" / "protocol" / "version.py"
    text = stated.read_text(encoding="utf-8")
    assert f'__version__ = "{__version__}"' in text
    stated.write_text(text.replace(f'"{__version__}"', f'"{version}"'), encoding="utf-8")
    if broken:
        (site / "kestrel" / "capture" / "cli.py").write_text("raise SystemExit(3)\n")
    return release.pack(folder / release.bundle_name(version), version, {TAG: site}, platform="any")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class InstalledUnit:
    """The real service and Setup page on this side; on the other, the real launcher
    running the capture daemon, on the simulated rig, from an installed release."""

    def __init__(self, tmp_path: Path, offered: Path) -> None:
        self.home = tmp_path / "unit"
        first = source_bundle(tmp_path / "first", "1.0.0")
        launcher.activate(self.home, launcher.install(self.home, first), trial=False)
        self.cfg = cfg = AnalysisConfig()
        cfg.unit.port = free_port()  # each release the launcher starts listens there
        cfg.unit.reconnect_s = 0.1
        cfg.service.shot_dir = str(tmp_path / "shots")
        cfg.setup.session_dir = str(tmp_path / "sessions")
        cfg.update.pi_bundle = str(offered)
        cfg.update.chunk_bytes = 64 * 1024  # several pieces
        cfg.update.releases_url = ""
        self.viewer = Viewer(ViewerConfig(port=0, open_window=False))
        self.service = AnalysisService(
            cfg, None, [], viewer=self.viewer, calibration_path=tmp_path / "pc" / "calibration.json"
        )  # no calibration, and none to be found
        self.stop = threading.Event()

    async def __aenter__(self) -> "InstalledUnit":
        await self.viewer.start()
        await self.service.start()
        (self.home / "config").mkdir(exist_ok=True)
        (self.home / "config" / "capture.toml").write_text(
            f'[link]\nlisten = "127.0.0.1"\nport = {self.cfg.unit.port}\n'
            "status_interval_s = 0.1\n"
            '[hardware]\nbackend = "sim"\nring_seconds = 0.25\n',
            encoding="utf-8",
        )
        arguments = ["--session", "empty", "--report", "3600"]
        self._launcher = asyncio.create_task(
            asyncio.to_thread(
                launcher.run,
                self.home,
                arguments,
                trial_timeout_s=120.0,
                restart_delay_s=0.1,
                poll_s=0.05,
                stop=self.stop,
            )  # fmt: skip
        )
        await self.until(lambda: self.report() is not None and self.report().managed)
        return self

    async def __aexit__(self, *exc) -> None:
        self.stop.set()
        await asyncio.gather(self._launcher, return_exceptions=True)
        await self.service.stop()
        await self.viewer.stop()

    def report(self) -> messages.UpdateReport | None:
        status = self.service.pi_status
        return status.update if status is not None else None

    def software(self) -> dict:
        return self.service.setup.state()["software"]["unit"]

    async def until(self, condition, timeout: float = 120.0) -> None:
        async def poll() -> None:
            while not condition():
                if self._launcher.done():
                    raise AssertionError(f"the launcher ended: {self._launcher.result()}")
                await asyncio.sleep(0.02)

        await asyncio.wait_for(poll(), timeout)

    async def post(self, action: str) -> tuple[int, dict]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.viewer.port)
        head = (
            f"POST /setup/do/{action} HTTP/1.1\r\nHost: 127.0.0.1:{self.viewer.port}\r\n"
            "X-Kestrel: setup\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        )
        writer.write(head.encode())
        await writer.drain()
        answer = await reader.read()
        writer.close()
        head, _, body = answer.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), json.loads(body)


@scenario
async def test_the_setup_page_updates_a_unit_which_restarts_into_the_new_release(tmp_path):
    offered = source_bundle(tmp_path / "offered", "9.9.9")
    async with InstalledUnit(tmp_path, offered) as unit:
        assert unit.service.pi_hello.software_version == "kestrel-capture 1.0.0"
        software = unit.software()
        assert (software["unit"], software["bundle"]) == ("1.0.0", "9.9.9")
        assert software["differs"] and software["newer"] and software["can_update"]

        assert (await unit.post("update_unit"))[0] == 200
        update = unit.service.unit_update
        await unit.until(lambda: update.phase in (pc_update.DONE, pc_update.FAILED))
        assert update.phase == pc_update.DONE, update.error
        assert update.sent == update.size == offered.stat().st_size

        assert unit.service.pi_hello.software_version == "kestrel-capture 9.9.9"
        await unit.until(lambda: unit.report() is not None)
        assert unit.report().release == "9.9.9" and unit.report().state == messages.UPDATE_IDLE
        # Having reached this PC, the new release is no longer on trial.
        await unit.until(lambda: "trial" not in launcher.read_state(unit.home))
        assert launcher.read_state(unit.home) == {"current": "9.9.9", "previous": "1.0.0"}
        software = unit.software()
        assert software["unit"] == "9.9.9" and not software["differs"]
        assert "now on release 9.9.9" in software["message"]

        status, body = await unit.post("update_unit")  # nothing more to do
        assert status == 409 and "already on release 9.9.9" in body["error"]


@scenario
async def test_a_release_that_cannot_start_is_taken_back_and_the_page_says_why(tmp_path):
    offered = source_bundle(tmp_path / "offered", "9.9.8", broken=True)
    async with InstalledUnit(tmp_path, offered) as unit:
        assert (await unit.post("update_unit"))[0] == 200
        update = unit.service.unit_update
        await unit.until(lambda: update.phase in (pc_update.DONE, pc_update.FAILED))
        assert update.phase == pc_update.FAILED
        assert "release 9.9.8 was installed, but it stopped 3 times" in update.error
        assert "went back to release 1.0.0" in update.error

        assert unit.service.pi_hello.software_version == "kestrel-capture 1.0.0"
        state = launcher.read_state(unit.home)
        assert state["current"] == "1.0.0" and state["failed"]["release"] == "9.9.8"
        assert launcher.installed(unit.home) == ["1.0.0"]
        software = unit.software()
        assert software["unit"] == "1.0.0" and software["phase"] == "failed"
        assert software["can_update"]  # it may be tried again


# ---------------------------------------------------------------------- the PC app

APP_SETTINGS = (
    '[service]\nhost = "127.0.0.1"\nport = 0\nworkers = 1\n'
    "[viewer]\nport = 0\nopen_window = false\n"
    '[update]\nreleases_url = ""\n'
)


def test_the_app_keeps_its_files_in_a_folder_of_the_persons_own(tmp_path, monkeypatch):
    from kestrel.analysis import app as pc_app

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.delenv("KESTREL_DATA", raising=False)
    if sys.platform == "win32":
        assert pc_app.data_dir() == tmp_path / "local" / "kestrel"
    monkeypatch.setenv("KESTREL_DATA", str(tmp_path / "elsewhere"))
    assert pc_app.data_dir() == tmp_path / "elsewhere"
    assert pc_app.data_dir("given") == Path("given")

    monkeypatch.chdir(tmp_path)  # prepare() changes it; this puts it back afterwards
    data = tmp_path / "data"
    assert pc_app.prepare(data) == ["analysis.toml", "calibrate.toml"]  # from this source tree
    assert Path.cwd() == data and (data / "logs").is_dir()
    assert not (data / "config" / "calibration.json").exists()  # a new unit has none
    (data / "config" / "analysis.toml").write_text(APP_SETTINGS, encoding="utf-8")
    assert pc_app.prepare(data) == []  # the person's settings are never replaced
    assert (data / "config" / "analysis.toml").read_text(encoding="utf-8") == APP_SETTINGS

    with pc_app.OnlyOne("kestrel-test-only-one") as first:
        assert first
        if sys.platform == "win32":
            with pc_app.OnlyOne("kestrel-test-only-one") as second:
                assert not second
    with pc_app.OnlyOne("kestrel-test-only-one") as again:
        assert again  # the first has let go


def test_a_second_start_reaches_the_app_that_is_running():
    from kestrel.analysis import app as pc_app

    name = f"kestrel-test-show-{os.getpid()}"
    assert not pc_app.SecondStart(name).send()  # nobody is listening
    told = threading.Event()
    running = pc_app.SecondStart(name)
    if sys.platform != "win32":
        assert not running.listen(told.set)
        return
    assert running.listen(told.set)
    try:
        assert pc_app.SecondStart(name).send() and told.wait(10)
        told.clear()
        assert pc_app.SecondStart(name).send() and told.wait(10)  # and each time after
    finally:
        running.close()
    assert not pc_app.SecondStart(name).send()  # it has gone


def test_the_app_runs_the_service_behind_its_icon_until_asked_to_quit(tmp_path, monkeypatch):
    from kestrel.analysis import app as pc_app

    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    (data / "config").mkdir(parents=True)
    (data / "config" / "analysis.toml").write_text(APP_SETTINGS, encoding="utf-8")
    pc_app.prepare(data)

    class Icon:  # pystray's, as far as the app uses it
        def __init__(self, name, image, title, menu) -> None:
            self.title, self.menu = title, menu
            self._stopped = threading.Event()

        def run(self) -> None:
            shown.set()
            assert self._stopped.wait(60)

        def stop(self) -> None:
            self._stopped.set()

        def notify(self, message, title=None) -> None:
            notices.append((title, message))

    class Menu:
        SEPARATOR = None

        def __init__(self, *items) -> None:
            self.items = items

    tray_module = type(sys)("pystray")
    tray_module.Icon, tray_module.Menu = Icon, Menu
    tray_module.MenuItem = lambda text, action, **kwargs: (text, action)
    shown = threading.Event()
    notices: list[tuple] = []
    monkeypatch.setitem(sys.modules, "pystray", tray_module)
    monkeypatch.setattr(pc_app, "icon_image", lambda size=64: None)
    windows: list[str] = []
    monkeypatch.setattr(pc_app, "open_window", lambda cfg, url: windows.append(url))
    monkeypatch.setattr(pc_viewer, "_CLOSED_GRACE_S", 0.3)

    def open_and_close_the_replay_page() -> None:
        port = int(app.url.rsplit(":", 1)[1].strip("/"))
        with socket.create_connection(("127.0.0.1", port), timeout=10) as page:
            page.sendall(b"GET /events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert b"text/event-stream" in page.recv(4096)

    def until(done, timeout_s: float = 15.0) -> bool:
        end = time.monotonic() + timeout_s
        while not done() and time.monotonic() < end:
            time.sleep(0.05)
        return done()

    app = pc_app.App(data)
    assert app.start()
    try:
        assert app.url.startswith("http://127.0.0.1:")
        with pc_update.urllib.request.urlopen(app.url + "setup/state", timeout=10) as reply:
            software = json.load(reply)["software"]
        assert software["app"]["version"] == __version__
        tray = threading.Thread(target=pc_app.run_tray, args=(app,))
        tray.start()
        assert shown.wait(30)
        # Started a second time, it is not restarted: its replay window is shown.
        app.started_again()
        assert until(lambda: windows == [app.url]) and notices == []
        # Closing the replay window does not stop the app. Its icon says so, once.
        open_and_close_the_replay_page()
        assert until(lambda: len(notices) == 1)
        assert notices == [("kestrel is still running", pc_app.STILL_RUNNING)]
        assert "Quit" in pc_app.STILL_RUNNING
        open_and_close_the_replay_page()
        time.sleep(1.5)
        assert len(notices) == 1 and app.wait(0) is False
        # An update's installer asks the app to close in the same way as its Quit does.
        app.service.app_update.on_quit()
        tray.join(30)
        assert not tray.is_alive() and app.wait(30) and app.failure is None
    finally:
        app.quit()
        app.wait(30)
