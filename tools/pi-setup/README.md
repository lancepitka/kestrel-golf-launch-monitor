# Pi setup for the link to the control board

The Raspberry Pi 5's end of the link to kestrel's STM32G431 control board:

- **`setup.sh`** sets up the boot settings, packages and groups.
- **`kestrel-mcu`** resets the board, starts its bootloader, flashes it, watches the link and tests the UART.

Both work with no board connected, except `flash` and `monitor`, which need one to be useful.

This is separate from `packaging/pi/provision.sh`, which installs the capture software. The two share `dtparam=uart0=on`, `usb_max_current_enable=1` and `usbcore.usbfs_memory_mb=1000`, and each adds only what is missing.

## Safety

- **Never plug a USB-C supply into the Pi while the ribbon is connected.** The board feeds the Pi through header pins 2 and 4, and two supplies must not meet.
- **Check the ribbon's pin-1 stripe on the Pi's header every time.** The header has no shroud, so the ribbon goes on either way round, or one row off.

## Wiring

A 16-pin ribbon on the Pi's 40-pin header, pins 1 to 16. All signals are 3.3 V logic. The UART, BOOT0 and event lines have 1k in series on the board.

| Pi pin | Pi signal | Direction | Board end | Notes |
|---|---|---|---|---|
| 1 | 3.3 V out | not connected | | Two regulators must not share a rail |
| 2, 4 | 5 V in | board → Pi | +5V | The Pi's supply |
| 6, 9, 14 | GND | | GND | |
| 8 | GPIO14, TXD0 | Pi → board | PA3, USART2 RX | 1k series |
| 10 | GPIO15, RXD0 | board → Pi | PA2, USART2 TX | 1k series |
| 11 | GPIO17 | Pi → board | Gate of Q2 (AO3400A), whose drain is NRST | 100 Ω series (R12), 10k gate pull-down (R16), 10k pull-up on NRST (R11). GPIO17 **high** = reset |
| 13 | GPIO27 | Pi → board | BOOT0 (PB8) | 1k series; 10k pull-down on the board. High during a reset starts ST's bootloader |
| 15 | GPIO22 | board → Pi | PB14 | 1k series. Events from the firmware ("armed", "shot") as rising edges |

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
```

Options: `--port` (default `/dev/ttyAMA0`), and `--baud` for `monitor` and `loopback` (default 921 600).

- **Finding the lines:** they are found by name (`GPIO17`, `GPIO27`, `GPIO22`) on whichever GPIO chip has them. On a Pi 5 that is the RP1's `gpiochip0`; `/dev/gpiochip4` is a link to the same chip.
- **Lines keep their state:** a line stays as `kestrel-mcu` left it after the program ends. That is what keeps BOOT0 high between `bootloader` and `run`. libgpiod does not promise this, but it was checked on a Pi 5 on 2026-12-21.
- **A busy port:** `flash`, `monitor` and `loopback` refuse to start if another process has the UART open. If the capture service has it, stop the service first with `sudo systemctl stop kestrel-capture`.

### Reflashing the STM32

```
sudo systemctl stop kestrel-capture     # if it is running: it uses the same UART
kestrel-mcu flash kestrel-firmware.bin
sudo systemctl start kestrel-capture
```

If `stm32flash` fails, the board is left in its bootloader. That's safe: the bootloader drives none of the strobe, laser or camera lines. Run the same `flash` again. The ROM bootloader cannot be erased, so a failed or interrupted flash can always be redone this way, provided the firmware never changes the boot option bytes (nSWBOOT0, BOOT_LOCK).

To flash by hand:

```
kestrel-mcu bootloader
stm32flash -b 115200 -w FILE -v -g 0x08000000 /dev/ttyAMA0
kestrel-mcu run
```

### Testing the UART with no board

With the board's ribbon **unplugged**, put a jumper from pin 8 (TXD) to pin 10 (RXD), then:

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
- the loopback test's verdicts.

## Not yet checked

- Everything with a board connected: the reset pulse, the bootloader starting, `flash`, `monitor` seeing real bytes and events.
- The Pi's bootloader log is off (`BOOT_UART=0`), so whether it would have reached GPIO14 no longer matters.
- The loopback test, until the jumper is fitted.
