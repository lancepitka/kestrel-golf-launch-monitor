#!/bin/bash
# Install the parts of Daheng's Galaxy SDK that kestrel needs, mended for a Raspberry Pi 5.
#
#   sudo ./install-camera-sdk.sh <SDK> <PYTHON SDK>
#
#   <SDK>         Galaxy_camera.run for ARM64 Linux, or the Galaxy_camera folder from it
#   <PYTHON SDK>  the unpacked Python SDK, or any folder with gxipy somewhere in it
#
# Both come from VA Imaging's customer downloads page. They cannot be given away with
# kestrel, which is why this is a step of its own. It needs doing once: releases sent
# from the PC leave it alone. Safe to run again.
#
# The Pi 5's kernel uses 16 KB memory pages and liblog4cplus_gx.so in SDK 2.4.2507 is
# laid out for 4 KB, so nothing in the SDK loads as it comes. realign_library.py, beside
# this script, makes the copy that is installed. The SDK's own installer is not run: it
# also changes system limits and adds a service that kestrel does not need.

set -euo pipefail

say() { echo "kestrel: $*"; }
fail() { echo "kestrel: $*" >&2; exit 1; }

[ $# -eq 2 ] || { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
SDK="$1"
PYTHON_SDK="$2"
ROOT="${KESTREL_SDK_ROOT:-}"  # for trying it out: install under this folder instead
HERE="$(cd "$(dirname "$0")" && pwd)"
REALIGN="$HERE/realign_library.py"
[ -f "$REALIGN" ] || REALIGN="$HERE/../../tools/pi-setup/realign_library.py"
[ -f "$REALIGN" ] || fail "realign_library.py is not beside this script"
[ -n "$ROOT" ] || [ "$(id -u)" -eq 0 ] || fail "run this with sudo"
[ -e "$SDK" ] || fail "there is nothing at $SDK"
[ -d "$PYTHON_SDK" ] || fail "there is no folder $PYTHON_SDK"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [ -f "$SDK" ]; then
    say "unpacking $SDK (its installer is not run)"
    start="$(awk '/^__ARCHIVE_FOLLOWS__/ {print NR + 1; exit}' "$SDK")"
    [ -n "$start" ] || fail "$SDK is not the SDK's .run file"
    tail -n +"$start" "$SDK" | tar -xz -C "$WORK"
    SDK="$WORK"
fi
one() {  # the first match, or nothing. No pipe to head: with pipefail it can fail the script
    find "$1" -path "$2" -print -quit
}
API="$(one "$SDK" '*/lib/armv8/libgxiapi.so')"
[ -n "$API" ] || fail "no lib/armv8/libgxiapi.so in the SDK: is it the one for ARM64 Linux?"
LIB="$(dirname "$API")"
CONFIG="$(one "$SDK" '*/config/log4cplus.properties')"
GXIPY="$(one "$PYTHON_SDK" '*/gxipy/gxiapi.py')"
[ -n "$GXIPY" ] || fail "no gxipy package in $PYTHON_SDK"
GXIPY="$(dirname "$GXIPY")"
for name in liblog4cplus_gx.so GxU3VTL.cti; do
    [ -f "$LIB/$name" ] || fail "$name is missing from the SDK"
done

python3 "$REALIGN" "$LIB/liblog4cplus_gx.so" "$WORK/liblog4cplus_gx.so"
install -d "$ROOT/usr/lib"
install -m 755 "$LIB/libgxiapi.so" "$LIB/GxU3VTL.cti" "$WORK/liblog4cplus_gx.so" "$ROOT/usr/lib/"
if [ -n "$CONFIG" ]; then
    install -D -m 644 "$CONFIG" "$ROOT/etc/Galaxy/cfg/log4cplus.properties"
fi
if [ -z "$ROOT" ]; then
    install -d -m 775 -g plugdev /var/log/Galaxy
fi
PACKAGES="$ROOT$(python3 -c 'import site; print(site.getsitepackages()[0])')"
install -d "$PACKAGES"
rm -rf "$PACKAGES/gxipy"
cp -r "$GXIPY" "$PACKAGES/gxipy"
chmod -R u=rwX,go=rX "$PACKAGES/gxipy"
say "installed the SDK's libraries in $ROOT/usr/lib and gxipy in $PACKAGES"

if [ -z "$ROOT" ]; then
    python3 -c 'import ctypes; ctypes.CDLL("/usr/lib/libgxiapi.so")' \
        || fail "the SDK's library does not load on this computer"
    say "the SDK's library loads. Restart the service to use it: sudo systemctl restart kestrel-capture"
fi
