#!/bin/bash
# Set up a Raspberry Pi 5's end of the link to the kestrel control board (README.md here).
#
#   sudo ./setup.sh                 boot settings, packages, groups and kestrel-mcu; shows
#                                   the EEPROM change without making it. Safe to run again.
#   sudo ./setup.sh --verify        after a restart: check that it all took effect
#   sudo ./setup.sh --write-eeprom  set PSU_MAX_CURRENT=5000 and BOOT_UART=0 in the EEPROM
#
# The first run keeps config.txt and cmdline.txt as *.before-pi-setup, and every run ends
# with a diff of each file against that copy. Nothing else on the system is changed.

set -euo pipefail

BOOT_DIR="${KESTREL_BOOT_DIR:-/boot/firmware}"
TOOL_DIR=/opt/kestrel-mcu
RUN_AS="${SUDO_USER:-$(id -un)}"
HERE="$(cd "$(dirname "$0")" && pwd)"
CONFIG="$BOOT_DIR/config.txt"
CMDLINE="$BOOT_DIR/cmdline.txt"
RP1_UART0="1f00030000.serial"  # the RP1 UART on GPIO14/15 (device tree alias uart0)
RP1_PWM0="1f00098000.pwm"      # the RP1 PWM on GPIO12/13 (the fan has another, 1f0009c000)
PWM_OVERLAY="dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4"

CONFIG_LINES=(
    "dtparam=uart0=on"         # UART0 on GPIO14/15 (pins 8, 10): /dev/ttyAMA0
    "usb_max_current_enable=1" # full USB current for the cameras with no USB-C supply
    "gpio=17=op,dl"            # the reset FET's gate: driven low from power-up, so the board runs
    "gpio=27=op,dl"            # BOOT0: driven low from power-up, so the firmware runs
    "gpio=22=ip,pd"            # the board's event line: an input, pulled down
    "gpio=12=op,dl"            # red LED strip: low from power-up until the PWM takes over
    "gpio=13=op,dl"            # green LED strip: the same
    "gpio=21=op,dl"            # the laser: off from power-up
    "$PWM_OVERLAY"             # hardware PWM on GPIO12/13 for the strips (never dtoverlay -r it)
)
CMDLINE_WORD="usbcore.usbfs_memory_mb=1000"
EEPROM_SETTINGS=(
    "PSU_MAX_CURRENT=5000"  # the supply on the header gives 5 A: full USB current
    "BOOT_UART=0"           # no bootloader log, so nothing but the application on the UART
)
PACKAGES=(stm32flash python3-venv python3-libgpiod gpiod python3-serial)

say() { echo "pi-setup: $*"; }
fail() { echo "pi-setup: $*" >&2; exit 1; }

MODE=setup
case "${1:-}" in
    "") ;;
    --verify) MODE=verify ;;
    --write-eeprom) MODE=eeprom ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) fail "unknown option $1 (see --help)" ;;
esac

[ "$(id -u)" -eq 0 ] || fail "run this with sudo"
grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null \
    || fail "this is not a Raspberry Pi 5 ($(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo unknown))"

# True if LINE is in force on a Pi 5: before any section, or under [all] or [pi5].
in_scope() {  # FILE LINE
    awk -v want="$2" 'BEGIN { s = 1 } /^\[.*\]/ { s = ($0 == "[all]" || $0 == "[pi5]") }
        s && $0 == want { found = 1 } END { exit !found }' "$1"
}

# What makes two config.txt lines the same setting: "gpio=17" for gpio=17=op,dl,
# "dtoverlay=pwm-2chan" for an overlay with its parameters.
setting_key() {  # LINE
    case "$1" in
        dtoverlay=*) echo "${1%%,*}" ;;
        *) echo "${1%=*}" ;;
    esac
}

# True if a line of the same setting as KEY is in force on a Pi 5; with "print", prints it.
# An overlay matches with or without parameters; another setting must be followed by "=".
in_scope_key() {  # FILE KEY [print]
    awk -v key="$2" -v show="${3:-}" "$KEY_MATCH"'
        BEGIN { s = 1 } /^\[.*\]/ { s = ($0 == "[all]" || $0 == "[pi5]") }
        s && same($0) { found = 1; if (show) print } END { exit !found }' "$1"
}
KEY_MATCH='function same(l,  rest) {
    if (index(l, key) != 1) return 0
    rest = substr(l, length(key) + 1)
    if (key ~ /^dtoverlay=/) return rest == "" || substr(rest, 1, 1) == ","
    return substr(rest, 1, 1) == "="
}'

# The device of the UART on GPIO14/15, found from the kernel rather than assumed.
uart_device() {
    local tty
    for tty in /sys/class/tty/ttyAMA*; do
        [ -e "$tty/device" ] || continue
        case "$(readlink -f "$tty/device")" in
            */"$RP1_UART0"/*) echo "/dev/$(basename "$tty")"; return 0 ;;
        esac
    done
    return 1
}

eeprom_missing() {  # the EEPROM settings not yet in force, one per line
    local current setting
    current="$(rpi-eeprom-config)"
    for setting in "${EEPROM_SETTINGS[@]}"; do
        grep -qxF "$setting" <<< "$current" || echo "$setting"
    done
}

eeprom_proposed() {  # the current EEPROM config with EEPROM_SETTINGS replacing their keys, under [all]
    rpi-eeprom-config | awk -v settings="${EEPROM_SETTINGS[*]}" '
        BEGIN { n = split(settings, want, " "); for (i = 1; i <= n; i++) { split(want[i], kv, "="); drop[kv[1]] = 1 } }
        /^\[.*\]/ { section = $0 }
        { split($0, kv, "="); if (kv[1] in drop) next; print }
        END { if (section != "" && section != "[all]") print "[all]"; for (i = 1; i <= n; i++) print want[i] }'
}

# --- write the EEPROM (only when asked) -------------------------------------------
if [ "$MODE" = eeprom ]; then
    install -d "$TOOL_DIR"
    [ -f "$TOOL_DIR/eeprom.before-pi-setup.conf" ] \
        || rpi-eeprom-config > "$TOOL_DIR/eeprom.before-pi-setup.conf"
    if [ -z "$(eeprom_missing)" ]; then
        say "the EEPROM already has ${EEPROM_SETTINGS[*]}"; exit 0
    fi
    proposed="$(mktemp)"
    trap 'rm -f "$proposed"' EXIT
    eeprom_proposed > "$proposed"
    say "writing this EEPROM config (the old one is in $TOOL_DIR/eeprom.before-pi-setup.conf):"
    diff -u "$TOOL_DIR/eeprom.before-pi-setup.conf" "$proposed" || true
    rpi-eeprom-config --apply "$proposed"
    say "restart the Pi for it to take effect, then: sudo $0 --verify"
    exit 0
fi

# --- verify, after a restart ---------------------------------------------------
if [ "$MODE" = verify ]; then
    bad=0
    pass() { echo "  PASS  $*"; }
    flunk() { echo "  FAIL  $*"; bad=1; }
    check() {  # DESCRIPTION COMMAND...
        local what="$1"; shift
        if "$@" >/dev/null 2>&1; then pass "$what"; else flunk "$what"; fi
    }
    echo "== boot settings"
    v="$(vcgencmd get_config usb_max_current_enable)"
    [ "$v" = "usb_max_current_enable=1" ] && pass "$v" || flunk "$v (want 1)"
    grep -qw -- "$CMDLINE_WORD" /proc/cmdline && pass "$CMDLINE_WORD in force" \
        || flunk "$CMDLINE_WORD is not in /proc/cmdline"
    v="$(vcgencmd get_throttled)"
    [ "$v" = "throttled=0x0" ] && pass "$v" || flunk "$v (want 0x0: under-voltage or heat)"

    echo "== the UART"
    if dev="$(uart_device)"; then
        pass "GPIO14/15 UART is $dev ($(dmesg | grep -o "$RP1_UART0: $(basename "$dev") at MMIO [^ ]*" | head -1))"
        pinctrl get 14,15 | grep -q "GPIO14 = TXD0" && pass "pinctrl: $(pinctrl get 14 | sed 's/ *\/\/.*//') TXD0, $(pinctrl get 15 | sed 's/ *\/\/.*//') RXD0" \
            || flunk "GPIO14/15 are not TXD0/RXD0: $(pinctrl get 14,15 | tr '\n' ' ')"
        name="$(basename "$dev")"
        if systemctl is-active --quiet "serial-getty@$name.service"; then flunk "a getty runs on $dev"; else pass "no getty on $dev"; fi
        grep -qE "console=$name(,| |$)" /proc/cmdline \
            && flunk "the kernel console is on $dev" || pass "no kernel console on $dev"
        users="$(fuser "$dev" 2>/dev/null | tr -s ' ' || true)"
        [ -z "${users// /}" ] && pass "nothing has $dev open" || flunk "$dev is open in process$users"
    else
        flunk "no ttyAMA device for $RP1_UART0: is dtparam=uart0=on in force?"
    fi
    console="$(grep -o 'console=ttyAMA[0-9]*' /proc/cmdline | head -1 || true)"
    pass "serial console: ${console:-none} (the Pi 5's debug connector is ttyAMA10), getty: $(systemctl list-units --no-legend 'serial-getty@*' | awk '{print $1}' | tr '\n' ' ')"

    echo "== the control lines"
    gpioinfo GPIO17 GPIO27 GPIO22 | sed 's/^/        gpioinfo: /'
    pins="$(pinctrl get 17,22,27)"
    echo "$pins" | sed 's/^/        pinctrl:  /'
    echo "$pins" | grep -qE '^17: op dl ' && pass "GPIO17 (reset FET gate): output, low" || flunk "GPIO17 (reset FET gate) is not an output driven low: the board may be held in reset"
    echo "$pins" | grep -qE '^27: op dl ' && pass "GPIO27 (BOOT0): output, low" || flunk "GPIO27 (BOOT0) is not an output driven low"
    echo "$pins" | grep -qE '^22: ip +pd ' && pass "GPIO22 (event): input, pull-down" || flunk "GPIO22 (event) is not an input with a pull-down"

    echo "== the laser and the LED strips"
    pins="$(pinctrl get 12,13,21)"
    echo "$pins" | sed 's/^/        pinctrl:  /'
    echo "$pins" | grep -qE '^21: op dl ' && pass "GPIO21 (laser): output, low" || flunk "GPIO21 (laser) is not an output driven low"
    echo "$pins" | grep -qE '^12: a0 .*PWM0_CHAN0' && pass "GPIO12 (red strip): PWM0 channel 0" || flunk "GPIO12 is not PWM0_CHAN0: is $PWM_OVERLAY in force?"
    echo "$pins" | grep -qE '^13: a0 .*PWM0_CHAN1' && pass "GPIO13 (green strip): PWM0 channel 1" || flunk "GPIO13 is not PWM0_CHAN1"
    chip=""
    for c in /sys/class/pwm/pwmchip*; do
        case "$(readlink -f "$c/device")" in */"$RP1_PWM0") chip="$c" ;; esac
    done
    [ -n "$chip" ] && pass "PWM for the strips: $chip ($RP1_PWM0)" || flunk "no PWM chip for $RP1_PWM0"

    echo "== software"
    check "packages: ${PACKAGES[*]}" dpkg-query -W "${PACKAGES[@]}"
    groups="$(id -nG "$RUN_AS")"
    [[ " $groups " == *" dialout "* && " $groups " == *" gpio "* ]] \
        && pass "$RUN_AS is in dialout and gpio" || flunk "$RUN_AS is not in both dialout and gpio: $groups"
    check "kestrel-mcu runs (gpiod $("$TOOL_DIR/venv/bin/python" -c 'import gpiod; print(gpiod.__version__)' 2>/dev/null))" \
        /usr/local/bin/kestrel-mcu --help
    missing="$(eeprom_missing | tr '\n' ' ')"
    [ -z "$missing" ] && pass "EEPROM: ${EEPROM_SETTINGS[*]}" || flunk "EEPROM: missing $missing(sudo $0 --write-eeprom)"
    echo
    echo "The UART itself: jumper pin 8 to pin 10 with the board unplugged, then run kestrel-mcu loopback."
    echo "With the board fitted: kestrel-mcu laser on|off, kestrel-mcu led red|green PERCENT."
    exit "$bad"
fi

# --- set up ----------------------------------------------------------------------
[ -f "$CONFIG" ] || fail "no $CONFIG"
[ -f "$CMDLINE" ] || fail "no $CMDLINE"
[ "$(wc -l < "$CMDLINE")" -le 1 ] || fail "$CMDLINE has more than one line: fix it by hand first"
for f in "$CONFIG" "$CMDLINE"; do
    [ -f "$f.before-pi-setup" ] || { cp -p "$f" "$f.before-pi-setup"; say "kept $f as $f.before-pi-setup"; }
done
changed=0

# config.txt, under [all]
for line in "${CONFIG_LINES[@]}"; do
    in_scope "$CONFIG" "$line" && continue
    key="$(setting_key "$line")"  # gpio=17, dtparam=uart0, dtoverlay=pwm-2chan
    # A line for the same setting with another value, in force on a Pi 5, is replaced where it is.
    if in_scope_key "$CONFIG" "$key"; then
        old="$(in_scope_key "$CONFIG" "$key" print)"
        tmp="$(mktemp)"
        awk -v key="$key" -v line="$line" "$KEY_MATCH"'
            BEGIN { s = 1 } /^\[.*\]/ { s = ($0 == "[all]" || $0 == "[pi5]") }
            s && same($0) { print line; next } { print }' "$CONFIG" > "$tmp"
        cat "$tmp" > "$CONFIG"; rm -f "$tmp"
        say "replaced '$old' with '$line' in $CONFIG"; changed=1
        continue
    fi
    [ -z "$(tail -c1 "$CONFIG")" ] || echo >> "$CONFIG"
    last_section="$(grep -E '^\[.*\]' "$CONFIG" | tail -1 || true)"
    if [ -n "$last_section" ] && [ "$last_section" != "[all]" ]; then echo "[all]" >> "$CONFIG"; fi
    printf '%s\n' "$line" >> "$CONFIG"
    say "added '$line' to $CONFIG"; changed=1
done

# cmdline.txt: one line of words
if ! grep -qw -- "$CMDLINE_WORD" "$CMDLINE"; then
    sed -i "1s/[[:space:]]*\$/ $CMDLINE_WORD/" "$CMDLINE"
    say "added '$CMDLINE_WORD' to $CMDLINE"; changed=1
fi

# No console or getty on the GPIO14/15 UART. On a Pi 5 the console (serial0 in
# cmdline.txt) is the debug connector, ttyAMA10, which is left alone.
uart="$(uart_device || echo /dev/ttyAMA0)"
name="$(basename "$uart")"
if grep -qE "(^| )console=$name(,[0-9]+)?( |$)" "$CMDLINE"; then
    sed -i -E "1s/(^| )console=$name(,[0-9]+)?( |$)/\1/" "$CMDLINE"
    say "took console=$name out of $CMDLINE"; changed=1
fi
if systemctl is-enabled --quiet "serial-getty@$name.service" 2>/dev/null \
    || systemctl is-active --quiet "serial-getty@$name.service"; then
    systemctl disable --now "serial-getty@$name.service"
    systemctl mask "serial-getty@$name.service"
    say "stopped and masked the login prompt on $uart"
fi
say "the GPIO14/15 UART: $uart; the serial console: $(grep -o 'console=ttyAMA[0-9]*' /proc/cmdline | head -1 || echo none)"

# Groups and packages
for group in dialout gpio; do
    if id -nG "$RUN_AS" | grep -qw "$group"; then continue; fi
    usermod -aG "$group" "$RUN_AS"; say "added $RUN_AS to $group (sign in again for it to count)"
done
missing=()
for p in "${PACKAGES[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "ok installed" || missing+=("$p")
done
if [ "${#missing[@]}" -gt 0 ]; then
    say "installing ${missing[*]}"
    export DEBIAN_FRONTEND=noninteractive
    apt-get install -y -q "${missing[@]}" || { apt-get update -q && apt-get install -y -q "${missing[@]}"; }
fi

# kestrel-mcu, in a venv that sees the system's gpiod and pyserial
install -d "$TOOL_DIR"
install -m 755 "$HERE/kestrel_mcu.py" "$TOOL_DIR/kestrel_mcu.py"
[ -x "$TOOL_DIR/venv/bin/python" ] || python3 -m venv --system-site-packages "$TOOL_DIR/venv"
"$TOOL_DIR/venv/bin/python" -c 'import gpiod, serial; assert gpiod.__version__.startswith("2.")' \
    || fail "the venv cannot import gpiod 2.x and pyserial"
cat > /usr/local/bin/kestrel-mcu <<EOF
#!/bin/sh
exec "$TOOL_DIR/venv/bin/python" "$TOOL_DIR/kestrel_mcu.py" "\$@"
EOF
chmod 755 /usr/local/bin/kestrel-mcu
say "installed kestrel-mcu ($TOOL_DIR)"

# The EEPROM: shown, never written here
echo
say "EEPROM, now:"
rpi-eeprom-config | sed 's/^/    /'
if [ -z "$(eeprom_missing)" ]; then
    say "${EEPROM_SETTINGS[*]} already set"
else
    say "EEPROM, proposed (sudo $0 --write-eeprom writes it):"
    eeprom_proposed | sed 's/^/    /'
fi

echo
for f in "$CONFIG" "$CMDLINE"; do
    say "diff of $f against $f.before-pi-setup:"
    diff -u "$f.before-pi-setup" "$f" && echo "    (no change)" || true
done
if [ "$changed" -eq 1 ]; then
    say "restart the Pi for the boot settings to take effect, then: sudo $0 --verify"
fi
