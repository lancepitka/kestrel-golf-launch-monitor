# packaging

Building a release, and what is installed where. The design is in [project notes 10.16](../docs/project-notes.md).

One version number covers the PC app, the Pi's capture software and (later) the firmware. It is written in `protocol/src/kestrel/protocol/version.py` and repeated in each `pyproject.toml`:

```
uv run kestrel-bump-version 0.2.0     # writes it everywhere; then run `uv lock`
```

**Nothing is signed.** The bundle and the installer carry SHA-256 hashes, which catch damage and not forgery. Keep the Pi on a network you trust, or on a cable of its own to the PC. Windows SmartScreen warns about the installer.

## What gets built

```
uv run kestrel-pi-bundle                                                  # dist/kestrel-pi-<version>.tar.gz
uv run --group package python packaging/windows/build.py                  # dist/kestrel/ (the app), on Windows
uv run --group package python packaging/windows/build.py --installer     # and dist/kestrel-setup-<version>.exe
```

| Output | What it is |
|---|---|
| `kestrel-pi-<version>.tar.gz` | Everything the Pi's capture software needs except Python and the camera maker's SDK: the kestrel packages and the pinned 64-bit ARM builds of NumPy, msgspec and pyserial, for Python 3.11 and 3.13. About 30 MB. Builds on any computer: uv fetches the ARM packages. |
| `dist/kestrel/` | The PC app as a folder: `kestrel.exe`, its libraries, and `pi/` with the bundle above. Built by PyInstaller from `windows/kestrel.spec`. |
| `kestrel-setup-<version>.exe` | The installer, made from that folder by Inno Setup 6 (`windows/kestrel.iss`). |

A tag `v<version>` runs `.github/workflows/release.yml`, which builds all three on a Windows runner and attaches the bundle, the installer and their hashes to a **draft** GitHub release. Installed apps see a release only once the draft is published.

## The PC

The installer puts the app in `Program Files\kestrel` for all users. It can start it at sign-in. It adds no firewall rule: the app connects to the capture unit, and nothing needs to connect to the app.

`kestrel.exe` is `kestrel-app`: the analysis service with an icon by the clock. Its files are in `%LOCALAPPDATA%\kestrel`, which the installer and the uninstaller leave alone:

| Folder | Contents |
|---|---|
| `config\` | `analysis.toml` and `calibrate.toml`, copied from the defaults the first time and never replaced; `calibration.json` once the Setup page has made one |
| `captures\` | Shots, calibration sessions |
| `logs\kestrel.log` | What the service would print |
| `updates\` | A downloaded installer |

To try the app from a source tree, with no installer: `uv run --group package kestrel-app --data captures/appdata`.

To connect it to a capture unit, set `[unit] host` (the unit's name, such as `kestrel.local`, or its address) and `[unit] key` (the pairing key `provision.sh` showed) in `config\analysis.toml`, then restart the app. The Setup page's health panel says where it is looking and, while it is not connected, why.

To see shots with no hardware, write the simulated unit's calibration into the app's `config\` folder with `uv run kestrel-sim calibration --out "$env:LOCALAPPDATA\kestrel\config\calibration.json"`, then run `uv run kestrel-capture`. The app takes the file up without a restart.

The app stops with Quit in its icon's menu. Closing the replay window does not stop it: it goes on measuring shots, and the first time its icon says so. Starting it again does not restart it either: the one that is running shows its replay window. Settings are read when it starts.

## The Pi

Set a Pi up once. Copy the bundle to it, then:

```
mkdir kestrel-setup
tar -xzf kestrel-pi-<version>.tar.gz -C kestrel-setup launcher.py pi
sudo kestrel-setup/pi/provision.sh kestrel-pi-<version>.tar.gz
```

That installs the release under `/opt/kestrel`, makes the unit's pairing key and installs the `kestrel-capture` systemd service. At the end it shows the two lines to put under `[unit]` in the PC app's `analysis.toml`: the unit's name and its key. The unit listens on port 5378 and serves only a PC that proves it holds the key (project notes 10.8). Running it again keeps the key. Settings from a release before 2026-12-20, when the Pi still connected to the PC, are moved aside as `capture.toml.before-pairing`. It says which boot settings are missing; `--boot-settings` adds them and keeps the old files as `*.before-kestrel`. Three things stay jobs done by hand: the camera maker's SDK, `PSU_MAX_CURRENT=5000` in the EEPROM, and the CPU governor.

| Under `/opt/kestrel` | Contents |
|---|---|
| `launcher.py` | What systemd starts. It runs the daemon from the release in use and replaces a release that fails. |
| `state.json` | The release in use, the one before it, and a trial if one is under way |
| `releases/<version>/` | Each installed release: the one in use and the one before it are kept |
| `config/`, `captures/` | The unit's settings, calibration and recordings. No update touches them. |

```
python3 /opt/kestrel/launcher.py status            # what is installed and in use
python3 /opt/kestrel/launcher.py install <bundle>  # install a bundle by hand, then restart the service
python3 /opt/kestrel/launcher.py rollback          # go back to the release before
journalctl -u kestrel-capture -f                   # the daemon's log
```

## Updating

Both are buttons in the Software tile of the Setup page's health panel. Neither happens by itself.

- **The capture unit:** the tile shows the unit's release and the PC's. When they differ, the button sends the bundle that came with the PC app. The unit installs it beside the release it is running and restarts. If the new release has not reached the PC within two minutes, the unit goes back to the old one by itself and the tile says why. Leave the PC app running until it is done. No shots are taken for about half a minute.
- **The PC app:** "Look for a newer release" asks GitHub. If there is one, the app downloads the installer, checks it against the hash GitHub gives, runs it and closes; the installer starts the app again. Then update the unit.

## What has and has not been tried

Tried: the automated tests in `tests/test_updates.py`, which include a real update and a failed one that is taken back; the built `kestrel.exe` measuring simulated shots; and on a real Pi 5 with no cameras or control board (2026-12-20, Python 3.13): `provision.sh --boot-settings`, the service, an update from the Setup page, and one that could not reach the PC and was taken back (project notes 10.16).

Not yet: the camera SDK beside the bundle's NumPy, the cameras and the board; a Pi with Python 3.11; **the installer, which has not been compiled or run**, and with it starting at sign-in and the app replacing itself; the release workflow.

### A Pi with no cameras yet

Its service can run on a recorded shot, played again and again: one every 5 s or so, sent to the PC like a real one. Copy a recording folder (from `kestrel-capture --record` on the simulated rig) to `/opt/kestrel/captures/`, then in `/opt/kestrel/config/capture.toml` set `backend = "replay"` and, under `[replay]`, `recording = "captures/<folder>"`, `loop = true` and `lead_s = 5.0`. Restart with `sudo systemctl restart kestrel-capture`. Put `backend = "galaxy"` back once the cameras are in: until then the kestrel app on the PC passes these shots to the golf simulator.

### When the PC does not connect to the unit

The Setup page's health panel says why, and so does the app's log:

- *cannot reach it*: the name does not resolve or nothing answers. Try the unit's address instead of its name, and check on the unit that the service is running (`systemctl status kestrel-capture`). From the PC, `Test-NetConnection <unit> -Port 5378` in PowerShell tells whether the port can be reached.
- *pairing refused*: the key in `[unit] key` is not the unit's. The unit's is under `[link]` in `/opt/kestrel/config/capture.toml`; the unit's log says so too (`journalctl -u kestrel-capture`).
- *not a kestrel capture unit*, or *software from before 2026-12-20*: something else answers on that port, or the unit's release predates pairing and must be installed again by hand with `provision.sh`.
