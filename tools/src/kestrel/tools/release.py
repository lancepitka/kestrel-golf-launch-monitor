"""Building a release: the capture unit's bundle, and the version number (notes 10.16).

    uv run kestrel-pi-bundle [--out dist] [--python 3.11 3.13]
    uv run kestrel-bump-version 0.2.0

The bundle is one file, `kestrel-pi-<version>.tar.gz`, holding everything the Pi's
capture software needs except Python itself and the camera maker's SDK:

    manifest.json        name, version, platform, the SHA-256 of every file
    launcher.py          what systemd starts (kestrel.capture.launcher)
    config/capture.toml  default settings, copied into place only where there are none
    pi/                  the systemd unit and the script that sets a new Pi up
    site-cp311/ ...      the Python packages, once for each Python the Pi may have

The packages are the kestrel wheels and the pinned third-party ones from uv.lock, as
built for 64-bit ARM Linux. uv fetches those from any computer, so the bundle is made
on the PC or in CI, and the Pi never has to reach the internet to be updated.

The bundle is not signed (decided 2026-12-15). The hashes catch damage, not forgery.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from kestrel.capture import launcher
from kestrel.protocol.version import __version__

REPO = Path(__file__).resolve().parents[4]
PI_PLATFORM = "linux-aarch64"
# What uv is asked for. Raspberry Pi OS Bookworm has glibc 2.36 and Trixie 2.41.
UV_PLATFORM = "aarch64-manylinux_2_28"
# Python on Raspberry Pi OS: 3.11 on Bookworm, 3.13 on Trixie.
DEFAULT_PYTHONS = ("3.11", "3.13")
# The workspace's packages the capture daemon is made of.
PACKAGES = ("kestrel-protocol", "kestrel-capture")
# Files of the repository that go into the bundle as they are: name there, path here.
# config/capture.toml goes in too, with the Pi's hardware in it (pi_config).
EXTRAS = {
    "launcher.py": "capture/src/kestrel/capture/launcher.py",
    "pi/kestrel-capture.service": "packaging/pi/kestrel-capture.service",
    "pi/provision.sh": "packaging/pi/provision.sh",
    "pi/install-camera-sdk.sh": "packaging/pi/install-camera-sdk.sh",
    "pi/realign_library.py": "tools/pi-setup/realign_library.py",
    "LICENSE": "LICENSE",
}
VERSIONED = (
    "pyproject.toml",
    "protocol/pyproject.toml",
    "calibration/pyproject.toml",
    "sim/pyproject.toml",
    "capture/pyproject.toml",
    "analysis/pyproject.toml",
    "tools/pyproject.toml",
)
VERSION_FILE = "protocol/src/kestrel/protocol/version.py"


class ReleaseError(RuntimeError):
    pass


def bundle_name(version: str) -> str:
    return f"{launcher.BUNDLE_NAME}-{version}.tar.gz"


def python_tag(version: str) -> str:
    major, minor = version.split(".")[:2]
    return f"cp{major}{minor}"


def pi_config(text: str) -> str:
    """config/capture.toml as a new Pi should have it: the real cameras and the UART, and
    open to the network (provision.sh puts in the pairing key that this then needs)."""
    for old, new in (
        ('listen = "127.0.0.1"\n', 'listen = "0.0.0.0"\n'),
        ('backend = "sim"\n', 'backend = "galaxy"\n'),
        ('controller_port = ""\n', 'controller_port = "/dev/ttyAMA0"\n'),
    ):
        if text.count(old) != 1:
            raise ReleaseError(f"config/capture.toml no longer has the line {old.strip()!r}")
        text = text.replace(old, new)
    return text


def bundle_extras(repo: Path = REPO) -> dict[str, bytes]:
    """The bundle's files that are not packages, as they must be on the Pi.

    With Unix line endings, whatever the checkout has: git on Windows may have given
    these files Windows ones, and a shell script with those does not run.
    """
    extras = {}
    for name, source in EXTRAS.items():
        if not (repo / source).is_file():
            raise ReleaseError(f"{source} is missing (it becomes {name} in the bundle)")
        extras[name] = (repo / source).read_bytes()
    defaults = (repo / "config" / "capture.toml").read_text(encoding="utf-8")
    extras["config/capture.toml"] = pi_config(defaults).encode()
    return {name: data.replace(b"\r\n", b"\n") for name, data in extras.items()}


def _sha256(source: Path | bytes) -> str:
    if isinstance(source, bytes):
        return hashlib.sha256(source).hexdigest()
    return launcher.file_sha256(source)


def pack(
    out: Path,
    version: str,
    sites: dict[str, Path],
    *,
    extras: dict[str, Path | bytes] | None = None,
    platform: str = PI_PLATFORM,
) -> Path:
    """Write a bundle to `out` from package folders that are already made.

    `sites` maps a Python tag ("cp311") to a folder of packages for it. `extras` maps
    a name in the bundle to a file, or to its contents. The same input gives the
    same bytes.
    """
    members: list[tuple[str, Path | bytes]] = list((extras or {}).items())
    for tag, folder in sorted(sites.items()):
        for path in sorted(Path(folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                members.append((f"site-{tag}/{path.relative_to(folder).as_posix()}", path))
    members.sort(key=lambda member: member[0])
    manifest = {
        "name": launcher.BUNDLE_NAME,
        "format": launcher.BUNDLE_FORMAT,
        "version": version,
        "platform": platform,
        "python": {tag: f"site-{tag}" for tag in sorted(sites)},
        "files": {name: _sha256(source) for name, source in members},
    }
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    def add(tar: tarfile.TarFile, name: str, source: Path | bytes) -> None:
        info = tarfile.TarInfo(name)
        info.mode = 0o755 if name.endswith(".sh") else 0o644
        if isinstance(source, bytes):
            info.size = len(source)
            tar.addfile(info, io.BytesIO(source))
        else:
            info.size = source.stat().st_size
            with open(source, "rb") as data:
                tar.addfile(info, data)

    with (
        open(out, "wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as packed,
        tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        text = json.dumps(manifest, indent=1, sort_keys=True) + "\n"
        add(tar, "manifest.json", text.encode())  # first, so it is quick to read
        for name, source in members:
            add(tar, name, source)
    return out


def describe(bundle: Path) -> dict:
    """What a bundle is: its version, size and SHA-256, and the Pythons it carries."""
    manifest = launcher.read_manifest(bundle)
    return {
        "path": str(bundle),
        "version": manifest["version"],
        "platform": manifest.get("platform", "any"),
        "python": sorted(manifest.get("python") or {}),
        "files": len(manifest.get("files") or {}),
        "size": bundle.stat().st_size,
        "sha256": launcher.file_sha256(bundle),
    }


# ---------------------------------------------------------------------- building with uv


def _uv() -> str:
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        raise ReleaseError("uv was not found: run this with `uv run`, or put uv on the PATH")
    return uv


def _run(*command: str) -> None:
    done = subprocess.run(command, cwd=REPO, capture_output=True, text=True)
    if done.returncode != 0:
        shown = " ".join(command[:4])
        raise ReleaseError(f"`{shown} ...` failed:\n{(done.stderr or done.stdout).strip()}")


def build(
    out_dir: Path, pythons: tuple[str, ...] = DEFAULT_PYTHONS, *, work_dir: Path | None = None
) -> Path:
    """Build the bundle for this source tree with uv. Needs the network the first time."""
    uv = _uv()
    extras = bundle_extras()
    with tempfile.TemporaryDirectory(dir=work_dir) as temporary:
        work = Path(temporary)
        for package in PACKAGES:
            _run(uv, "build", "--package", package, "--wheel", "-o", str(work / "wheels"), "-q")
        wheels = sorted(str(p) for p in (work / "wheels").glob("*.whl"))
        if len(wheels) != len(PACKAGES):
            raise ReleaseError(f"expected {len(PACKAGES)} wheels, built {len(wheels)}")
        _run(
            uv, "export", "--package", "kestrel-capture", "--no-dev", "--no-emit-workspace",
            "--frozen", "-q", "-o", str(work / "requirements.txt"),
        )  # fmt: skip
        sites = {}
        for python in pythons:
            site = work / f"site-{python_tag(python)}"
            target = (
                "--target", str(site), "--python-version", python,
                "--python-platform", UV_PLATFORM, "--only-binary", ":all:", "--no-deps", "-q",
            )  # fmt: skip
            # The pinned packages, checked against the lock file's hashes; then ours.
            _run(uv, "pip", "install", *target, "-r", str(work / "requirements.txt"))
            _run(uv, "pip", "install", *target, *wheels)
            shutil.rmtree(site / "bin", ignore_errors=True)  # scripts made for this computer
            if not (site / "kestrel" / "capture" / "cli.py").is_file():
                raise ReleaseError(f"the packages for Python {python} hold no capture daemon")
            sites[python_tag(python)] = site
        return pack(Path(out_dir) / bundle_name(__version__), __version__, sites, extras=extras)


def bundle_main(argv: list[str] | None = None) -> None:
    """kestrel-pi-bundle: build the capture unit's release bundle from this source tree."""
    parser = argparse.ArgumentParser(prog="kestrel-pi-bundle", description=bundle_main.__doc__)
    parser.add_argument("--out", default="dist", help="folder to write it to (default dist)")
    parser.add_argument(
        "--python", nargs="+", default=list(DEFAULT_PYTHONS), metavar="X.Y",
        help="Python versions to carry packages for (default: %(default)s)",
    )  # fmt: skip
    args = parser.parse_args(argv)
    try:
        bundle = build(Path(args.out), tuple(args.python))
    except ReleaseError as exc:
        sys.exit(f"kestrel-pi-bundle: {exc}")
    about = describe(bundle)
    print(
        f"{bundle}: release {about['version']} for {about['platform']}, "
        f"Python {', '.join(about['python'])}; {about['files']} files, "
        f"{about['size'] / 2**20:.1f} MB\nSHA-256 {about['sha256']}"
    )


# ---------------------------------------------------------------------- the version number

_VERSION_LINE = re.compile(r'^(version|__version__) = "[^"]*"$', re.MULTILINE)


def versions(repo: Path = REPO) -> dict[str, str]:
    """The version each file gives, for the test that they all agree."""
    found = {}
    for name in (*VERSIONED, VERSION_FILE):
        match = _VERSION_LINE.search((repo / name).read_text(encoding="utf-8"))
        found[name] = match.group(0).split('"')[1] if match else ""
    return found


def bump(new: str, repo: Path = REPO) -> list[str]:
    """Write `new` as the version everywhere it is written. Returns the files changed."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise ReleaseError(f"'{new}' is not a version like 0.2.0")
    changed = []
    for name in (*VERSIONED, VERSION_FILE):
        path = repo / name
        text = path.read_text(encoding="utf-8")
        edited, count = _VERSION_LINE.subn(lambda m: f'{m.group(1)} = "{new}"', text, count=1)
        if count != 1:
            raise ReleaseError(f"{name} has no version line")
        if edited != text:
            path.write_text(edited, encoding="utf-8", newline="\n")
            changed.append(name)
    return changed


def bump_main(argv: list[str] | None = None) -> None:
    """kestrel-bump-version: write a new version number everywhere it is written."""
    parser = argparse.ArgumentParser(prog="kestrel-bump-version", description=bump_main.__doc__)
    parser.add_argument("version", help="the new version, such as 0.2.0")
    args = parser.parse_args(argv)
    try:
        changed = bump(args.version.lstrip("v"))
    except ReleaseError as exc:
        sys.exit(f"kestrel-bump-version: {exc}")
    for name in changed:
        print(f"updated {name}")
    print("now run `uv lock`, so that uv.lock carries the new version too")
