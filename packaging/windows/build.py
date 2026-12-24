"""Build the Windows app, and with --installer its installer (project notes 10.16).

    uv run --group package python packaging/windows/build.py [--installer] [--no-bundle]

It makes, under dist/:

    kestrel-pi-<version>.tar.gz   the capture unit's bundle (kestrel-pi-bundle)
    kestrel/                      the app: kestrel.exe, its libraries, and pi/ with the bundle
    kestrel-setup-<version>.exe   the installer, with --installer (needs Inno Setup 6)
    SHA256SUMS.txt                the hashes of the bundle and the installer

Nothing is signed (decided 2026-12-15), so Windows SmartScreen warns about the installer.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from kestrel.analysis.app import icon_image
from kestrel.protocol.version import __version__
from kestrel.tools import release

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
DIST = REPO / "dist"
BUILD = REPO / "build"


def find_iscc() -> str | None:
    found = shutil.which("iscc") or shutil.which("ISCC")
    if found:
        return found
    for folder in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
        path = Path(os.environ.get(folder, "")) / "Inno Setup 6" / "ISCC.exe"
        if os.environ.get(folder) and path.is_file():
            return str(path)
    return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as data:
        while block := data.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--installer", action="store_true", help="also build the installer")
    parser.add_argument(
        "--no-bundle", action="store_true", help="use the unit's bundle that is in dist/ already"
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("build.py: the Windows app is built on Windows")

    bundle = DIST / release.bundle_name(__version__)
    if not args.no_bundle or not bundle.is_file():
        print(f"building the capture unit's bundle, release {__version__} ...", flush=True)
        try:
            bundle = release.build(DIST)
        except release.ReleaseError as exc:
            sys.exit(f"build.py: {exc}")

    BUILD.mkdir(exist_ok=True)
    sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256)]
    icon_image(256).save(BUILD / "kestrel.ico", sizes=sizes)

    print("building the app with PyInstaller ...", flush=True)
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", str(HERE / "kestrel.spec"), "--noconfirm",
            "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"),
            "--log-level", "WARN",
        ],
        cwd=REPO,
        check=True,
    )  # fmt: skip
    app = DIST / "kestrel"
    shutil.rmtree(app / "pi", ignore_errors=True)
    (app / "pi").mkdir()
    shutil.copyfile(bundle, app / "pi" / bundle.name)  # what the app sends to the unit
    size = sum(p.stat().st_size for p in app.rglob("*") if p.is_file())
    print(f"{app}: {size / 2**20:.0f} MB")

    made = [bundle]
    if args.installer:
        iscc = find_iscc()
        if iscc is None:
            sys.exit(
                "build.py: Inno Setup 6 (ISCC.exe) was not found: install it, "
                "or leave out --installer"
            )
        print("building the installer with Inno Setup ...", flush=True)
        subprocess.run(
            [iscc, f"/DAppVersion={__version__}", "/Qp", str(HERE / "kestrel.iss")],
            cwd=REPO,
            check=True,
        )
        made.append(DIST / f"kestrel-setup-{__version__}.exe")
    lines = [f"{sha256(path)}  {path.name}\n" for path in made]
    (DIST / "SHA256SUMS.txt").write_text("".join(lines), encoding="utf-8", newline="\n")
    for path in made:
        print(f"{path}: {path.stat().st_size / 2**20:.1f} MB")


if __name__ == "__main__":
    main()
