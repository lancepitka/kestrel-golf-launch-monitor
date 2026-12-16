#!/bin/bash
# Set a Raspberry Pi 5 up as a kestrel capture unit, once (docs/project-notes.md 10.16).
#
# Copy the release bundle to the Pi, then:
#
#   mkdir kestrel-setup
#   tar -xzf kestrel-pi-<version>.tar.gz -C kestrel-setup launcher.py pi
#   sudo kestrel-setup/pi/provision.sh kestrel-pi-<version>.tar.gz --pc <the PC's address>
#
# It installs the release under /opt/kestrel, puts the PC's address in the settings and
# installs the systemd service. After this the PC app keeps the software up to date.
#
# With --boot-settings it also makes the changes to the boot files that the notes
# (10.7) call for. Without it, it only says which are missing.
#
# Not here, because they cannot be given away or are safer done by hand:
#   - the camera maker's SDK (Galaxy SDK for ARM64 Linux, with its Python package gxipy),
#     from VA Imaging's customer downloads page
#   - the USB current limit in the EEPROM: PSU_MAX_CURRENT=5000, set with
#     `sudo rpi-eeprom-config --edit`
#
# NOT YET RUN ON A PI. The steps under /opt/kestrel are tested in a container; the
# systemd and boot-file steps are written from the documentation.

set -euo pipefail

HOME_DIR="${KESTREL_HOME:-/opt/kestrel}"
BOOT_DIR="${KESTREL_BOOT_DIR:-/boot/firmware}"
SYSTEMD_DIR="${KESTREL_SYSTEMD_DIR:-/etc/systemd/system}"
RUN_AS="${SUDO_USER:-$(id -un)}"
PC=""
BUNDLE=""
BOOT_SETTINGS=0
START=1

usage() {
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
    echo
    echo "Options: --pc ADDRESS   --user NAME   --boot-settings   --no-start"
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --pc) PC="$2"; shift 2 ;;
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
if [ -n "$PC" ] && ! [[ "$PC" =~ ^[A-Za-z0-9._:-]+$ ]]; then
    fail "'$PC' does not look like an address or a host name"
fi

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
BUNDLE_COPY="$(mktemp --suffix=.tar.gz)"
trap 'rm -f "$BUNDLE_COPY"' EXIT
cp "$BUNDLE" "$BUNDLE_COPY"
chmod 644 "$BUNDLE_COPY"
as_user python3 "$LAUNCHER" install "$BUNDLE_COPY" --home "$HOME_DIR"

CONFIG="$HOME_DIR/config/capture.toml"
if [ -n "$PC" ]; then
    # The first `host = ...` line is the one under [link].
    sed -i "0,/^host = .*/s//host = \"$PC\"/" "$CONFIG"
    say "the PC's address in $CONFIG is now $PC"
elif grep -q '^host = "127.0.0.1"' "$CONFIG"; then
    say "set the PC's address: edit 'host' under [link] in $CONFIG (or run this again with --pc)"
fi

for group in dialout plugdev; do
    if getent group "$group" >/dev/null; then usermod -aG "$group" "$RUN_AS"; fi
done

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
say "still to do by hand: PSU_MAX_CURRENT=5000 in the EEPROM, the CPU governor, and the camera SDK (see the top of this file)"
