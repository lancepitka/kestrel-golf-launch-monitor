"""The launcher: runs the capture daemon from an installed release (project notes 10.16).

On the Pi the software is not a source tree. Each release is a bundle, unpacked into a
folder of its own, and this program starts the daemon from the one in use:

    <home>/                  /opt/kestrel on the Pi; also the daemon's working directory
        launcher.py          a copy of this file: what systemd starts
        state.json           the release in use, the one before it, and a trial if any
        releases/<version>/  manifest.json and site/ (the Python packages) of a release
        incoming/            a bundle while it arrives from the PC
        config/  captures/   the unit's settings, its calibration and its recordings

An update from the PC is installed by the running daemon beside its own release, as a
trial, and the daemon then stops with RESTART_CODE. This program starts the new one.
When that daemon has said hello to the PC it leaves a marker, and the trial is over.
If it stops several times first, or the marker does not come in time, this program
goes back to the release before and notes why in state.json, for that daemon to tell
the PC. So a release that cannot reach the PC never stays in use.

This file uses the standard library only and imports nothing from kestrel. The copy
at <home>/launcher.py is not replaced by an update, because it is what puts a bad
update right: it must keep working whatever is unpacked beside it.

    launcher.py run [--home DIR] [-- arguments for kestrel-capture]
    launcher.py install BUNDLE [--home DIR]    by hand: in use at once, with no trial
    launcher.py status [--home DIR]
    launcher.py rollback [--home DIR]          go back to the release before
"""

import argparse
import contextlib
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path, PurePosixPath

LAUNCHER_VERSION = 1
BUNDLE_FORMAT = 1
BUNDLE_NAME = "kestrel-pi"
# The daemon stops with this when it has installed a release and wants to be started again.
RESTART_CODE = 75
DEFAULT_HOME = "/opt/kestrel"
MAX_BUNDLE_BYTES = 1024 * 1024 * 1024

ENV_HOME = "KESTREL_HOME"
ENV_RELEASE = "KESTREL_RELEASE"
ENV_LAUNCHER = "KESTREL_LAUNCHER"
ENV_TRIAL_MARKER = "KESTREL_TRIAL_MARKER"

TRIAL_MARKER = "trial-ok"


class InstallError(RuntimeError):
    """A bundle that cannot be installed here. The text is for people."""


def log(text: str) -> None:
    print(f"kestrel-launcher: {text}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------- state


def python_tag() -> str:
    return f"cp{sys.version_info.major}{sys.version_info.minor}"


def this_platform() -> str:
    return f"{sys.platform}-{platform.machine().lower()}"


def read_state(home: Path) -> dict:
    """state.json, or {} if there is none or it cannot be read."""
    try:
        state = json.loads((home / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def write_state(home: Path, state: dict) -> None:
    """Replace state.json in one step, so a power cut leaves the old one or the new one."""
    home.mkdir(parents=True, exist_ok=True)
    temporary = home / "state.json.new"
    with open(temporary, "w", encoding="utf-8") as out:
        json.dump(state, out, indent=2, sort_keys=True)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, home / "state.json")


def release_dir(home: Path, release: str) -> Path:
    return home / "releases" / release


def installed(home: Path) -> list[str]:
    folder = home / "releases"
    if not folder.is_dir():
        return []
    return sorted(
        p.name for p in folder.iterdir() if p.is_dir() and (p / "manifest.json").is_file()
    )


def current_release(home: Path) -> str:
    """The release in use: what state.json names, or the only one there is."""
    release = read_state(home).get("current", "")
    if release and (release_dir(home, release) / "manifest.json").is_file():
        return release
    have = installed(home)
    return have[0] if len(have) == 1 else ""


# ---------------------------------------------------------------------- bundles


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as data:
        for block in iter(lambda: data.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_manifest(bundle: Path) -> dict:
    """A bundle's manifest, checked as far as its format, name and version go."""
    try:
        with tarfile.open(bundle, "r:*") as tar:
            member = tar.extractfile("manifest.json")
            manifest = json.load(member) if member is not None else None
    except (OSError, KeyError, tarfile.TarError, ValueError) as exc:
        raise InstallError(f"{bundle.name} is not a kestrel bundle ({exc})") from exc
    if not isinstance(manifest, dict) or manifest.get("name") != BUNDLE_NAME:
        raise InstallError(f"{bundle.name} is not a kestrel bundle for the capture unit")
    if manifest.get("format") != BUNDLE_FORMAT:
        raise InstallError(
            f"{bundle.name} is bundle format {manifest.get('format')}; this software reads "
            f"format {BUNDLE_FORMAT}"
        )
    release = manifest.get("version")
    if not isinstance(release, str) or not _plain_name(release):
        raise InstallError(f"{bundle.name} has no usable version")
    return manifest


def _plain_name(name: str) -> bool:
    """A release name is used as a folder name: letters, digits, dots, dashes only."""
    return bool(name) and not name.startswith(".") and all(c.isalnum() or c in ".-+_" for c in name)


def _site_for_this_python(manifest: dict) -> str:
    wanted = manifest.get("platform", "any")
    if wanted != "any" and wanted != this_platform():
        raise InstallError(f"the bundle is for {wanted}; this computer is {this_platform()}")
    sites = manifest.get("python") or {}
    site = sites.get(python_tag())
    if not site:
        have = ", ".join(sorted(sites)) or "none"
        raise InstallError(
            f"the bundle has no packages for this Python ({python_tag()}); it has: {have}"
        )
    return site.strip("/")


def _safe_parts(name: str) -> tuple[str, ...]:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise InstallError(f"the bundle holds a path that is not allowed: {name}")
    return path.parts


def _rename(work: Path, final: Path) -> None:
    """Put the unpacked release in its place. On Windows (the tests; a unit runs Linux)
    that is refused while another program, such as a virus scanner, has one of the new
    files open: try again for a moment."""
    for _ in range(40 if os.name == "nt" else 0):
        try:
            os.replace(work, final)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(work, final)


def install(home: Path, bundle: Path, *, release: str = "", sha256: str = "") -> str:
    """Unpack `bundle` as a release under `home`. It is not yet the one in use.

    `release` and `sha256`, if given, are what the bundle was announced as. Of the
    packages only those for this computer's Python are unpacked, as site/. Every
    file is checked against the manifest's hash. Returns the release's name.
    """
    if sha256 and file_sha256(bundle) != sha256.lower():
        raise InstallError("the bundle is damaged: its SHA-256 is not the one announced")
    manifest = read_manifest(bundle)
    name = manifest["version"]
    if release and name != release:
        raise InstallError(f"the bundle is release {name}, not {release} as announced")
    if name == read_state(home).get("current"):
        raise InstallError(f"release {name} is the one in use")
    site = _site_for_this_python(manifest)
    hashes = manifest.get("files") or {}

    final = release_dir(home, name)
    work = final.with_name(f".{name}.unpacking")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    wanted = set()
    for listed in hashes:
        parts = _safe_parts(listed)
        if parts[0] == site or not parts[0].startswith("site-"):
            wanted.add(listed)
    try:
        with tarfile.open(bundle, "r:*") as tar:
            for member in tar:
                parts = _safe_parts(member.name)
                if parts[0].startswith("site-") and parts[0] != site:
                    continue  # packages for another Python
                target = work.joinpath("site" if parts[0] == site else parts[0], *parts[1:])
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise InstallError(
                        f"the bundle holds something that is not a file: {member.name}"
                    )
                if member.name != "manifest.json" and member.name not in hashes:
                    raise InstallError(
                        f"the bundle holds a file its manifest does not list: {member.name}"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                source = tar.extractfile(member)
                with open(target, "wb") as out:
                    while block := source.read(1024 * 1024):
                        digest.update(block)
                        out.write(block)
                if member.name != "manifest.json":
                    if digest.hexdigest() != hashes[member.name]:
                        raise InstallError(
                            f"the bundle is damaged: {member.name} does not match its hash"
                        )
                    wanted.discard(member.name)
        if wanted:
            raise InstallError(
                f"the bundle is incomplete: {len(wanted)} files are missing, "
                f"such as {sorted(wanted)[0]}"
            )
        if not (work / "site").is_dir():
            raise InstallError("the bundle holds no packages for this Python")
        if hasattr(os, "sync"):
            os.sync()  # on the card before anything is told to use it
        shutil.rmtree(final, ignore_errors=True)
        _rename(work, final)
    except (OSError, tarfile.TarError) as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise InstallError(f"could not unpack the bundle: {exc}") from exc
    except InstallError:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return name


def activate(home: Path, release: str, *, trial: bool) -> None:
    """Make `release` the one the next start uses. With `trial`, only on approval."""
    if not (release_dir(home, release) / "site").is_dir():
        raise InstallError(f"release {release} is not installed")
    state = read_state(home)
    before = state.get("current", "")
    if before and before != release:
        state["previous"] = before
    state["current"] = release
    state.pop("failed", None)
    if trial and before and before != release:
        state["trial"] = {"release": release, "attempts": 0}
    else:
        state.pop("trial", None)
    write_state(home, state)


def seed_config(home: Path, release: str) -> list[str]:
    """Copy the release's default settings into <home>/config, where there are none yet."""
    made = []
    source = release_dir(home, release) / "config"
    if source.is_dir():
        (home / "config").mkdir(parents=True, exist_ok=True)
        for default in sorted(source.iterdir()):
            target = home / "config" / default.name
            if default.is_file() and not target.exists():
                shutil.copyfile(default, target)
                made.append(default.name)
    return made


def prune(home: Path) -> None:
    """Remove every release but the one in use and the one before it."""
    state = read_state(home)
    keep = {state.get("current"), state.get("previous")}
    folder = home / "releases"
    if not folder.is_dir():
        return
    for entry in folder.iterdir():
        if entry.is_dir() and entry.name not in keep:
            shutil.rmtree(entry, ignore_errors=True)


def roll_back(home: Path, reason: str) -> str:
    """Go back to the release before. Returns it, or "" if there is none to go back to."""
    state = read_state(home)
    failed, previous = state.get("current", ""), state.get("previous", "")
    state.pop("trial", None)
    if not previous or not (release_dir(home, previous) / "site").is_dir():
        state["failed"] = {"release": failed, "reason": reason, "kept": True}
        write_state(home, state)
        return ""
    state["current"] = previous
    state.pop("previous", None)
    state["failed"] = {"release": failed, "reason": reason}
    write_state(home, state)
    if failed and failed != previous:
        shutil.rmtree(release_dir(home, failed), ignore_errors=True)
    return previous


# ---------------------------------------------------------------------- running


def daemon_command(home: Path, release: str, arguments: list[str]) -> list[str]:
    # -P: the working directory is the unit's data folder, not a place to import from.
    return [sys.executable, "-P", "-m", "kestrel.capture.cli", *arguments]


def child_environment(home: Path, release: str, trial: bool) -> dict[str, str]:
    env = dict(os.environ)
    site = str(release_dir(home, release) / "site")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (site, env.get("PYTHONPATH", "")) if p)
    env[ENV_HOME] = str(home)
    env[ENV_RELEASE] = release
    env[ENV_LAUNCHER] = str(LAUNCHER_VERSION)
    env.pop(ENV_TRIAL_MARKER, None)
    if trial:
        env[ENV_TRIAL_MARKER] = str(home / TRIAL_MARKER)
    return env


def _stop_child(child: subprocess.Popen, timeout_s: float) -> None:
    if child.poll() is not None:
        return
    with contextlib.suppress(OSError):
        if os.name == "posix":
            child.send_signal(signal.SIGINT)  # the daemon stops its triggers and cameras
        else:
            child.terminate()
    try:
        child.wait(timeout_s)
    except subprocess.TimeoutExpired:
        log("the daemon did not stop when asked; killing it")
        child.kill()
        child.wait()


def run(
    home: Path,
    arguments: list[str],
    *,
    trial_timeout_s: float = 120.0,
    max_attempts: int = 3,
    restart_delay_s: float = 2.0,
    max_restart_delay_s: float = 30.0,
    stop_timeout_s: float = 15.0,
    poll_s: float = 0.25,
    command=daemon_command,
    stop: threading.Event | None = None,
) -> int:
    """Run the daemon from the release in use until it ends or `stop` is set.

    Returns the exit code for this program. A daemon that stops with an error is
    started again, after a wait that doubles each time it stops soon after starting;
    one that stops with 0 ends this program too.
    """
    stop = stop or threading.Event()
    marker = home / TRIAL_MARKER
    delay = restart_delay_s
    while not stop.is_set():
        state = read_state(home)
        release = current_release(home)
        if not release:
            log(f"no release is installed under {home}")
            return 2
        trial = state.get("trial") if isinstance(state.get("trial"), dict) else None
        if trial is not None and trial.get("release") != release:
            trial = None
            state.pop("trial", None)
            write_state(home, state)
        if trial is not None:
            if int(trial.get("attempts", 0)) >= max_attempts:
                reason = f"it stopped {max_attempts} times before it had reached the PC"
                back = roll_back(home, reason)
                log(
                    f"release {release}: {reason}; "
                    + (f"back to {back}" if back else "nothing to go back to")
                )
                continue
            trial["attempts"] = int(trial.get("attempts", 0)) + 1
            write_state(home, state)
            with contextlib.suppress(OSError):
                marker.unlink()
            log(
                f"starting release {release} on trial "
                f"(attempt {trial['attempts']} of {max_attempts})"
            )
        else:
            log(f"starting release {release}")

        child = subprocess.Popen(
            command(home, release, arguments),
            cwd=home,
            env=child_environment(home, release, trial is not None),
            start_new_session=os.name == "posix",  # signals reach it through this program only
        )
        started = time.monotonic()
        timed_out = False
        while child.poll() is None:
            if stop.wait(poll_s):
                _stop_child(child, stop_timeout_s)
                break
            if trial is None:
                continue
            if marker.exists():
                state = read_state(home)
                state.pop("trial", None)
                write_state(home, state)
                with contextlib.suppress(OSError):
                    marker.unlink()
                prune(home)
                trial = None
                log(f"release {release} has reached the PC: it stays")
            elif time.monotonic() - started > trial_timeout_s:
                timed_out = True
                _stop_child(child, stop_timeout_s)
        code = child.returncode
        if stop.is_set():
            return 0
        if timed_out:
            reason = f"it did not reach the PC within {trial_timeout_s:.0f} s"
            back = roll_back(home, reason)
            log(
                f"release {release}: {reason}; "
                + (f"back to {back}" if back else "nothing to go back to")
            )
            continue
        if code == RESTART_CODE:
            log("the daemon installed a release and asked to be started again")
            continue
        if code == 0:
            return 0
        if time.monotonic() - started > 60.0:
            delay = restart_delay_s  # it had been running: this is a new trouble
        log(f"the daemon stopped with code {code}; starting it again in {delay:.0f} s")
        stop.wait(delay)
        delay = min(2 * delay, max(max_restart_delay_s, restart_delay_s))
    return 0


# ---------------------------------------------------------------------- commands


def _install_by_hand(home: Path, bundle: Path) -> int:
    try:
        release = read_manifest(bundle)["version"]
        if release == current_release(home):
            # Setting a unit up again must not fail, nor disturb a running daemon.
            print(f"release {release} is already installed under {home} and in use")
            return 0
        release = install(home, bundle)
        activate(home, release, trial=False)
    except InstallError as exc:
        log(str(exc))
        return 1
    made = seed_config(home, release)
    own = release_dir(home, release) / "launcher.py"
    if own.is_file():  # someone is here to see it work: the launcher may be replaced too
        shutil.copyfile(own, home / "launcher.py.new")
        os.replace(home / "launcher.py.new", home / "launcher.py")
    prune(home)
    print(f"release {release} installed under {home} and in use from the next start")
    if made:
        print(f"default settings written: {', '.join('config/' + name for name in made)}")
    return 0


def _status(home: Path) -> int:
    state = read_state(home)
    print(f"home:      {home}")
    print(f"launcher:  {LAUNCHER_VERSION}")
    print(f"python:    {python_tag()} on {this_platform()}")
    print(f"in use:    {current_release(home) or 'nothing'}")
    print(f"before it: {state.get('previous') or 'nothing'}")
    print(f"installed: {', '.join(installed(home)) or 'nothing'}")
    if isinstance(state.get("trial"), dict):
        print(
            f"on trial:  {state['trial'].get('release')} (attempt {state['trial'].get('attempts')})"
        )
    if isinstance(state.get("failed"), dict):
        print(f"failed:    {state['failed'].get('release')}: {state['failed'].get('reason')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    passed: list[str] = []
    if "--" in argv:
        at = argv.index("--")
        argv, passed = argv[:at], argv[at + 1 :]
    parser = argparse.ArgumentParser(prog="launcher.py", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "command", nargs="?", default="run", choices=["run", "install", "status", "rollback"]
    )
    parser.add_argument("bundle", nargs="?", help="for install: the bundle file")
    parser.add_argument("--home", default=os.environ.get(ENV_HOME, DEFAULT_HOME))
    parser.add_argument(
        "--trial-timeout",
        type=float,
        default=120.0,
        help="seconds a new release has to reach the PC",
    )
    args = parser.parse_args(argv)
    home = Path(args.home).resolve()

    if args.command == "install":
        if not args.bundle:
            parser.error("install needs the bundle file")
        return _install_by_hand(home, Path(args.bundle))
    if args.command == "status":
        return _status(home)
    if args.command == "rollback":
        back = roll_back(home, "taken back by hand")
        print(f"back to release {back}" if back else "there is no release to go back to")
        return 0 if back else 1

    stop = threading.Event()
    for name in ("SIGTERM", "SIGINT"):
        signal.signal(getattr(signal, name), lambda *_: stop.set())
    return run(home, passed, trial_timeout_s=args.trial_timeout, stop=stop)


if __name__ == "__main__":
    sys.exit(main())
