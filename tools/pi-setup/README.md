# Pi setup for the link to the control board

The Raspberry Pi 5's end of the link to kestrel's STM32G431 control board:

- **`setup.sh`** sets up the boot settings, packages and groups.
- **`kestrel-mcu`** resets the board, starts its bootloader, flashes it, watches the link and tests the UART. It also switches the laser and sets the red and green LED strips, which the Pi drives itself.

Both work with no board connected, except `flash` and `monitor`, which need one to be useful. `laser` and `led` run without a board but light nothing.

This is separate from `packaging/pi/provision.sh`, which installs the capture software. The two share `dtparam=uart0=on`, `usb_max_current_enable=1` and `usbcore.usbfs_memory_mb=1000`, and each adds only what is missing.

## Safety

- **Never plug a USB-C supply into the Pi while the board is fitted.** The board feeds the Pi through header pins 2 and 4, and two supplies must not meet.
- **Check that the board's socket sits on all 40 of the Pi's pins.** A socket pushed on one row off puts 5 V and the signals on the wrong pins.
- **The laser is Class 2:** `kestrel-mcu laser on` turns it on. Don't look into it.

## Wiring

The board plugs onto the Pi's 40-pin header with a 2 x 20 socket, J2 (changed 2026-12-22 from a 16-pin ribbon on pins 1 to 16). All signals are 3.3 V logic. The UART, BOOT0 and event lines have 1k in series on the board; each FET gate has 100 Ω in series and 10k to ground. Reference designators are the schematic's on 2026-12-22.

| Pi pin | Pi signal | Direction | Board end | Notes |
|---|---|---|---|---|
| 1, 17 | 3.3 V out | not connected | | Two regulators must not share a rail |
| 2, 4 | 5 V in | board → Pi | +5V | The Pi's supply |
| 6, 9, 14, 20, 25, 30, 34, 39 | GND | | GND | |
| 8 | GPIO14, TXD0 | Pi → board | PA3, USART2 RX | 1k series (R16) |
| 10 | GPIO15, RXD0 | board → Pi | PA2, USART2 TX | 1k series (R17) |
| 11 | GPIO17 | Pi → board | Gate of Q1 (AO3422), whose drain is NRST | 100 Ω (R18), 10k gate pull-down (R13), 10k pull-up on NRST (R2). GPIO17 **high** = reset |
| 13 | GPIO27 | Pi → board | BOOT0 (PB8) | 1k series (R20); 10k pull-down on the board (R1). High during a reset starts ST's bootloader |
| 15 | GPIO22 | board → Pi | PB14 | 1k series (R19). Events from the firmware ("armed", "shot") as rising edges |
| 32 | GPIO12, PWM0 channel 0 | Pi → board | Red strip: Q4 → J3 pin 2; red LED D2 through Q2 | 100 Ω to each gate (R23, R11), 10k pull-downs (R24, R12) |
| 33 | GPIO13, PWM0 channel 1 | Pi → board | Green strip: Q5 → J3 pin 3; green LED D5 through Q3 | 100 Ω to each gate (R26, R22), 10k pull-downs (R28, R21) |
| 40 | GPIO21 | Pi → board | Laser: Q6 → J4 pin 2 (pin 1 is +5V) | 100 Ω (R31), 10k pull-down (R32). High = laser on |

The other header pins are not connected. The strips' supply, J3 pin 1, is +24V through R29; R27 (+5V) and R25 (+3.3V) are unfitted alternatives. The strip and laser FETs are AO3422s (55 V), low-side switches.

The application link runs at 921 600 baud, 8N1. ST's bootloader uses the same two wires at 115 200 baud, 8E1.

Reset goes through an N-FET, so GPIO17 is **active high**: high turns Q2 on and holds NRST low, low lets the board run. The FET only ever pulls NRST down, so it never fights the STM32 pulling NRST low on its own resets (watchdog, brown-out). While the Pi is booting and GPIO17 is not yet driven, R16 keeps the FET off and the board runs.

## What `setup.sh` sets

Run it with sudo from a copy of this folder on the Pi:

```
sudo ./setup.sh             # safe to run again; ends with a diff of each boot file
sudo reboot
sudo ./setup.sh --verify    # PASS/FAIL for everything below
```

The first run keeps the original boot files as `config.txt.before-pi-setup` and `cmdline.txt.before-pi-setup` in `/boot/firmware`.

`/boot/firmware/config.txt`, under `[all]`:

| Line | What it does |
|---|---|
| `dtparam=uart0=on` | Turns on UART0 on GPIO14/15 (pins 8 and 10). Linux calls it `/dev/ttyAMA0` |
| `usb_max_current_enable=1` | Lets the USB ports supply their full 1.6 A with no USB-C supply to negotiate it. The cameras need it |
| `gpio=17=op,dl` | Reset FET's gate: driven low from power-up, so the board runs. If it were ever left high, the board would be held in reset |
| `gpio=27=op,dl` | BOOT0 line: driven low from power-up, so the board always starts its firmware when the Pi starts |
| `gpio=22=ip,pd` | Event line: an input, pulled down, so it reads low while the firmware is not running |
| `gpio=12=op,dl`, `gpio=13=op,dl` | Red and green strips: low from power-up. Once Linux starts, the overlay below hands the pins to the PWM, still low until `kestrel-mcu led` sets a brightness |
| `gpio=21=op,dl` | Laser: off from power-up |
| `dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4` | The RP1's hardware PWM on GPIO12 (channel 0) and GPIO13 (channel 1). It appears as `/sys/class/pwm/pwmchipN`, device `1f00098000.pwm`. N changes with how the overlay was loaded (0 when it comes from config.txt, 1 when it was loaded after the fan's chip), so the tool finds it by the device |

Load `pwm-2chan` only from config.txt. Removing it while the Pi runs (`sudo dtoverlay -r pwm-2chan`) crashed the kernel on a Pi 5 on 2026-12-22, and the Pi needed a restart. A `dtoverlay=pwm-2chan` line already in config.txt with other pins is replaced; other `dtoverlay` lines are left alone.

`/boot/firmware/cmdline.txt`, which must stay one line: `usbcore.usbfs_memory_mb=1000` gives the two cameras' USB transfers room (the default is 16 MB).

It also does the following:

- **Console:** makes sure no login prompt (getty) or kernel console uses the GPIO14/15 UART. On the Pi 5 the serial console is the separate 3-pin debug connector, `ttyAMA10`, and that is left alone.
- **Device name:** finds the GPIO14/15 UART from the kernel rather than assuming it. Use `/dev/ttyAMA0`, not `/dev/serial0`: on the Pi 5, `serial0` points to the debug connector.
- **Groups:** adds you to `dialout` (the UART) and `gpio`.
- **Packages:** installs `stm32flash`, `python3-venv`, `python3-libgpiod` (the gpiod v2 API), `gpiod` and `python3-serial`.
- **The tool:** installs `kestrel-mcu` in a venv at `/opt/kestrel-mcu`, with a command in `/usr/local/bin`. The venv uses the system's gpiod and pyserial.

### The EEPROM

Two settings in the bootloader EEPROM:

- `PSU_MAX_CURRENT=5000`: powered through the header, the Pi cannot ask its supply how much current it can give, so it assumes the least and limits USB. This tells it the supply gives 5 A.
- `BOOT_UART=0`: no bootloader log. On a Pi 5 that log is expected on the debug connector, not GPIO14, but nothing here uses it, and if it ever reached GPIO14 the STM32 would get text at every start. Put `BOOT_UART=1` back to watch a Pi that will not start, with a probe on the debug connector.

`setup.sh` only shows the current and the proposed EEPROM settings. Writing them is a separate step:

```
sudo ./setup.sh --write-eeprom   # keeps the old settings in /opt/kestrel-mcu/eeprom.before-pi-setup.conf
sudo reboot
```

## `kestrel-mcu`

```
kestrel-mcu reset            GPIO17 high for 10 ms (NRST low), then low again. BOOT0 as it is
kestrel-mcu bootloader       BOOT0 high, reset, wait 50 ms: ST's bootloader is on the UART.
                             BOOT0 stays high until the next run
kestrel-mcu run              BOOT0 low, reset: the firmware runs
kestrel-mcu flash FILE       bootloader, then stm32flash writes, verifies and starts FILE
                             (.bin or .hex), then run. Exit code nonzero on any failure
kestrel-mcu monitor          UART bytes as hex, and GPIO22 rising edges, with times
kestrel-mcu loopback         the UART test below
kestrel-mcu laser on|off     GPIO21 high or low. It stays so after the program ends. Stop the
                             capture service first: while it runs, it holds GPIO21 and the strips
kestrel-mcu led red|green PERCENT [--hz 1000]
                             the strip's brightness, 0 to 100 %, by hardware PWM at 1 kHz.
                             It keeps running after the program ends; 0 % leaves it off
```

Options: `--port` (default `/dev/ttyAMA0`), and `--baud` for `monitor` and `loopback` (default 921 600). `laser` and `led` need no sudo: the `gpio` group may use both, though a PWM channel's files reach the group a moment after it is first used, and `led` waits for that.

- **Finding the lines:** they are found by name (`GPIO17`, `GPIO27`, `GPIO22`, `GPIO21`) on whichever GPIO chip has them. On a Pi 5 that is the RP1's `gpiochip0`; `/dev/gpiochip4` is a link to the same chip.
- **Lines keep their state:** a line stays as `kestrel-mcu` left it after the program ends. That is what keeps BOOT0 high between `bootloader` and `run`. libgpiod does not promise this, but it was checked on a Pi 5 on 2026-12-21.
- **A busy port:** `flash`, `monitor` and `loopback` refuse to start if another process has the UART open. If the capture service has it, stop the service first with `sudo systemctl stop kestrel-capture`.

### Reflashing the STM32

```
sudo systemctl stop kestrel-capture     # if it is running: it uses the same UART
kestrel-mcu flash kestrel-firmware.bin
sudo systemctl start kestrel-capture
```

If `stm32flash` fails, the board is left in its bootloader. That's safe: the bootloader drives neither the strobe nor the camera lines, and R30 holds the strobe driver's input low while PB6 floats. The laser and the strips belong to the Pi, so a flash doesn't touch them. Run the same `flash` again. The ROM bootloader cannot be erased, so a failed or interrupted flash can always be redone this way, provided the firmware never changes the boot option bytes (nSWBOOT0, BOOT_LOCK).

To flash by hand:

```
kestrel-mcu bootloader
stm32flash -b 115200 -w FILE -v -g 0x08000000 /dev/ttyAMA0
kestrel-mcu run
```

### Testing the UART with no board

With the board **off the Pi**, put a jumper from pin 8 (TXD) to pin 10 (RXD), then:

```
kestrel-mcu loopback               # 64 KiB of random bytes at 921 600 baud
kestrel-mcu loopback --baud 115200
```

It passes if every byte comes back unchanged, and exits 1 otherwise.

## Tests

`test_kestrel_mcu.py` runs in the repository's test suite on any computer. It uses a stand-in for libgpiod and pyserial's `loop://` port, and checks the following:

- the order of the line changes for `reset`, `bootloader`, `run` and `flash`;
- that GPIO17 always ends low, so the board is not left in reset, even if `reset` is interrupted;
- that a failed flash leaves the board in its bootloader;
- the line lookup;
- the loopback test's verdicts;
- that `laser` drives GPIO21 only, and that `led` finds the RP1's PWM chip by its device, exports a channel when needed, and writes the period and duty in a safe order.

## Not yet checked

- Everything with a board connected: the reset pulse, the bootloader starting, `flash`, `monitor` seeing real bytes and events, and the laser and strips lighting.
- The Pi's bootloader log is off (`BOOT_UART=0`), so whether it would have reached GPIO14 no longer matters.

Checked on the Pi with no board:
- 2026-12-21: the loopback test passed with the jumper fitted.
- 2026-12-22: `setup.sh --verify` passed every check with the PWM overlay and the GPIO12, 13 and 21 lines. As the `lance` user, without sudo, `led red 25` read GPIO12 high in 103 of 400 samples, and `led green 75 --hz 2000` read GPIO13 high in 312 of 400. `laser on` and `laser off` set GPIO21 high and low.

## The camera SDK on a Pi 5

Tried on 2026-12-23 with the Galaxy SDK 2.4.2507 for ARM64 (from VA Imaging's customer downloads page) on Debian 13. Daheng's own installer works for the files, but it also allows every program real-time priority, enlarges the network buffers and adds a service, none of which kestrel needs. `packaging/pi/install-camera-sdk.sh` (also in the release bundle, as `pi/install-camera-sdk.sh`) installs only the parts that are needed, with the repair below:

```
sudo packaging/pi/install-camera-sdk.sh Galaxy_camera.run <the unpacked Python SDK>
sudo systemctl restart kestrel-capture
```

It takes the `.run` file or the `Galaxy_camera` folder unpacked from it. It needs doing once; new kestrel releases leave the SDK alone. Run on the Pi 5 from the unpacked folder on 2026-12-26; not yet from the `.run` file.

- **`realign_library.py`** is needed because the Pi 5's standard kernel uses 16 KB memory pages and that library is laid out for 4 KB: without it nothing in the SDK loads, and gxipy says only "Cannot find libgxiapi.so". The other way is Raspberry Pi's 4 KB kernel (`kernel=kernel8.img` in `config.txt`), not tried.
- The cameras can be opened without root once `packaging/pi/provision.sh` has written its udev rule.
- To unpack the installer without running it: `tail -n +$(awk '/^__ARCHIVE_FOLLOWS__/ {print NR+1; exit}' Galaxy_camera.run) Galaxy_camera.run | tar -xz`.
