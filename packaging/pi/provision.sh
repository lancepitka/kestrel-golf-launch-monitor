#!/bin/bash
# Set a Raspberry Pi 5 up as a kestrel capture unit, once (docs/project-notes.md 10.16).
#
# Copy the release bundle to the Pi, then:
#
#   mkdir kestrel-setup
#   tar -xzf kestrel-pi-<version>.tar.gz -C kestrel-setup launcher.py pi
#   sudo kestrel-setup/pi/provision.sh kestrel-pi-<version>.tar.gz
#
# It installs the release under /opt/kestrel, gives the unit a pairing key and installs
# the systemd service. The unit listens and the PC app connects to it: put the unit's
# name and the key this shows in the app's settings ([unit] host and key). After this
# the PC app keeps the software up to date.
#
# With --boot-settings it also makes the changes to the boot files that the notes
# (10.7) call for. Without it, it only says which are missing.
#
# Not here, because they cannot be given away or are safer done by hand:
#   - the camera maker's SDK (Galaxy SDK for ARM64 Linux, with its Python package gxipy),
#     from VA Imaging's customer downloads page: pi/install-camera-sdk.sh installs it,
#     mended for the Pi 5
#   - the EEPROM (PSU_MAX_CURRENT=5000, BOOT_UART=0), the control board's GPIO lines
#     and kestrel-mcu: tools/pi-setup/setup.sh, from the repository
#
# Run on a Raspberry Pi 5 with Raspberry Pi OS on Debian 13 (Python 3.13) on 2026-12-20,
# with --boot-settings. Not yet on Bookworm (Python 3.11).

set -euo pipefail

HOME_DIR="${KESTREL_HOME:-/opt/kestrel}"
BOOT_DIR="${KESTREL_BOOT_DIR:-/boot/firmware}"
SYSTEMD_DIR="${KESTREL_SYSTEMD_DIR:-/etc/systemd/system}"
RUN_AS="${SUDO_USER:-$(id -un)}"
BUNDLE=""
BOOT_SETTINGS=0
START=1

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    echo
    echo "Options: --user NAME   --boot-settings   --no-start"
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --pc) echo "provision.sh: --pc is no longer needed: the PC connects to the unit" >&2; exit 2 ;;
        --user) RUN_AS="$2"; shift 2 ;;
        --boot-settings) BOOT_SETTINGS=1; shift ;;
        --no-start) START=0; shift ;;
        -h|--help) usage 0 ;;
        -*) echo "provision.sh: unknown option $1" >&2; usage 2 ;;
        *) BUNDLE="$1"; shift ;;
    esac
done

say() { echo "kestrel: $*"; }
fail() { echo "kestrel: $*" >&2; exit 1; }

[ -n "$BUNDLE" ] || usage 2
[ -f "$BUNDLE" ] || fail "no bundle at $BUNDLE"
[ "$(id -u)" -eq 0 ] || fail "run this with sudo"
id "$RUN_AS" >/dev/null 2>&1 || fail "there is no user $RUN_AS (see --user)"
[ "$RUN_AS" != root ] || fail "the daemon should not run as root: give --user NAME"

HERE="$(cd "$(dirname "$0")" && pwd)"
LAUNCHER="$HERE/../launcher.py"
[ -f "$LAUNCHER" ] || fail "launcher.py is not beside pi/: unpack it from the bundle as well"
[ "$(uname -m)" = aarch64 ] || fail "this is $(uname -m): the bundle is for a 64-bit Raspberry Pi OS"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
    || fail "Python 3.11 or later is needed; this is $(python3 --version 2>&1)"

as_user() {
    if command -v runuser >/dev/null 2>&1; then runuser -u "$RUN_AS" -- "$@"; else sudo -u "$RUN_AS" "$@"; fi
}

# --- the release -------------------------------------------------------------
install -d -o "$RUN_AS" -g "$(id -gn "$RUN_AS")" "$HOME_DIR"
CONFIG="$HOME_DIR/config/capture.toml"
if [ -f "$CONFIG" ] && ! grep -q '^listen = ' "$CONFIG"; then
    # Settings from before the PC connected to the unit (2026-12-20) no longer load.
    # The release's defaults replace them; the old file is kept beside them.
    mv "$CONFIG" "$CONFIG.before-pairing"
    say "settings from an older release kept as $CONFIG.before-pairing; the new release's defaults replace them"
fi
BUNDLE_COPY="$(mktemp --suffix=.tar.gz)"
trap 'rm -f "$BUNDLE_COPY"' EXIT
cp "$BUNDLE" "$BUNDLE_COPY"
chmod 644 "$BUNDLE_COPY"
as_user python3 "$LAUNCHER" install "$BUNDLE_COPY" --home "$HOME_DIR"

# The pairing key: the PC must prove that it holds it before the unit serves it.
# Made once; running this again keeps it, so the PC need not be told again.
if grep -q '^key = ""' "$CONFIG"; then
    KEY="$(python3 -c 'import secrets
a = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
print("-".join("".join(secrets.choice(a) for _ in range(4)) for _ in range(4)))')"
    sed -i "0,/^key = \"\"/s//key = \"$KEY\"/" "$CONFIG"
    say "made a pairing key for this unit"
fi
chown "$RUN_AS" "$CONFIG"
chmod 600 "$CONFIG"  # the key is in it
KEY="$(sed -n 's/^key = "\(.*\)"$/\1/p' "$CONFIG" | head -1)"

for group in dialout plugdev; do
    if getent group "$group" >/dev/null; then usermod -aG "$group" "$RUN_AS"; fi
done

# --- the cameras ---------------------------------------------------------------
# Without this only root can open them. 2ba2 is Daheng's USB vendor number.
UDEV_DIR="${KESTREL_UDEV_DIR:-/etc/udev/rules.d}"
if [ -d "$UDEV_DIR" ]; then
    echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2ba2", MODE="0660", GROUP="plugdev"' \
        > "$UDEV_DIR/99-kestrel-cameras.rules"
    if command -v udevadm >/dev/null 2>&1; then
        udevadm control --reload || true
        udevadm trigger --subsystem-match=usb --attr-match=idVendor=2ba2 || true
    fi
    say "the cameras can be opened by the plugdev group"
fi

# --- the service -------------------------------------------------------------
if [ -d "$SYSTEMD_DIR" ]; then
    sed -e "s#@USER@#$RUN_AS#g" -e "s#@HOME@#$HOME_DIR#g" "$HERE/kestrel-capture.service" \
        > "$SYSTEMD_DIR/kestrel-capture.service"
    say "service written to $SYSTEMD_DIR/kestrel-capture.service"
    if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
        systemctl daemon-reload
        systemctl enable kestrel-capture.service
        if [ "$START" -eq 1 ]; then
            systemctl restart kestrel-capture.service
            say "started. Its log: journalctl -u kestrel-capture -f"
        fi
    else
        say "systemd is not running here, so the service was not started"
    fi
else
    say "no $SYSTEMD_DIR: the service was not installed"
fi

# --- the boot settings (notes 10.7) --------------------------------------------
missing=0
changed=0
want_line() {  # FILE LINE WHY
    if [ ! -f "$1" ]; then say "no $1: cannot check '$2'"; missing=1; return; fi
    if grep -qxF "$2" "$1"; then return; fi
    if [ "$BOOT_SETTINGS" -eq 1 ]; then
        [ -f "$1.before-kestrel" ] || cp "$1" "$1.before-kestrel"
        # On a line of its own, and for every model: not inside a [cm5] or [pi4] section.
        [ -z "$(tail -c1 "$1")" ] || echo >> "$1"
        last_section="$(grep -E '^\[.*\]' "$1" | tail -1 || true)"
        if [ -n "$last_section" ] && [ "$last_section" != "[all]" ]; then echo "[all]" >> "$1"; fi
        printf '%s\n' "$2" >> "$1"
        changed=1
        say "added '$2' to $1 ($3)"
    else
        say "missing in $1: '$2' ($3)"; missing=1
    fi
}
want_word() {  # FILE WORD WHY: cmdline.txt is one line of words
    if [ ! -f "$1" ]; then say "no $1: cannot check '$2'"; missing=1; return; fi
    if grep -qw -- "$2" "$1"; then return; fi
    if [ "$BOOT_SETTINGS" -eq 1 ]; then
        [ -f "$1.before-kestrel" ] || cp "$1" "$1.before-kestrel"
        sed -i "1s/[[:space:]]*\$/ $2/" "$1"
        changed=1
        say "added '$2' to $1 ($3)"
    else
        say "missing in $1: '$2' ($3)"; missing=1
    fi
}
want_line "$BOOT_DIR/config.txt" "dtparam=uart0=on" "the UART to the control board, /dev/ttyAMA0"
want_line "$BOOT_DIR/config.txt" "usb_max_current_enable=1" "full current for the cameras"
want_word "$BOOT_DIR/cmdline.txt" "usbcore.usbfs_memory_mb=1000" "room for two cameras' USB buffers"
if [ "$missing" -eq 1 ] && [ "$BOOT_SETTINGS" -eq 0 ]; then
    say "run this again with --boot-settings to make those changes (the files are kept as *.before-kestrel)"
fi
if [ "$changed" -eq 1 ]; then
    say "restart the Pi for the boot settings to take effect"
fi
say "still to do: tools/pi-setup/setup.sh (the EEPROM and the control board's lines), the CPU governor, and the camera SDK (install-camera-sdk.sh, beside this script)"
echo
say "in the kestrel app on the PC, under [unit] in config/analysis.toml:"
say "    host = \"$(hostname).local\"    (or this unit's fixed address)"
say "    key = \"$KEY\""
