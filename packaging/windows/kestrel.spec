# PyInstaller spec for the PC app (docs/project-notes.md 10.16). Built by build.py:
#
#     uv run --group package python packaging/windows/build.py
#
# One folder, dist/kestrel/, with kestrel.exe in it: a windowed program, no console.

from pathlib import Path

REPO = Path(SPECPATH).resolve().parents[1]
ICON = REPO / "build" / "kestrel.ico"  # written by build.py

datas = [
    # The replay and Setup pages, read with importlib.resources.
    (str(REPO / "analysis" / "src" / "kestrel" / "analysis" / "web"), "kestrel/analysis/web"),
    # The settings files a new data folder starts with (kestrel.analysis.app.prepare).
    (str(REPO / "config" / "analysis.toml"), "defaults"),
    (str(REPO / "config" / "calibrate.toml"), "defaults"),
    (str(REPO / "LICENSE"), "."),
]

a = Analysis(
    [str(REPO / "packaging" / "windows" / "kestrel_app.py")],
    pathex=[],
    datas=datas,
    hiddenimports=["pystray._win32"],
    # Not used by the service, and large.
    excludes=["tkinter", "pytest", "IPython", "matplotlib", "PyInstaller"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="kestrel",
    console=False,
    icon=str(ICON) if ICON.is_file() else None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="kestrel")
