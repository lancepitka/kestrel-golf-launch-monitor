# protocol

Message formats shared by every kestrel component. The Python package `kestrel.protocol` is the reference implementation; the files in `schemas/` and `vectors/` are generated from it and checked in.

Change a format, then regenerate:

```
uv run python -m kestrel.protocol.export
```

A test fails if the generated files are out of date, so a wire-format change always shows up as a diff.

## Pi ↔ PC (TCP, the PC connects to the Pi)

The Pi listens (port 5378) and the PC connects. Before any frame, both prove that they hold the unit's pairing key, without sending it (`src/kestrel/protocol/pairing.py`):

| Step | Bytes |
|---|---|
| Pi → PC | `kestrel\x01` (8; the last byte is this exchange's version), then the Pi's nonce (32) |
| PC → Pi | the PC's nonce (32), then HMAC-SHA256(key, `pc` + Pi's nonce + PC's nonce) (32) |
| Pi → PC | HMAC-SHA256(key, `unit` + Pi's nonce + PC's nonce) (32) |

The key is the one `provision.sh` showed, upper-cased, without spaces or dashes, as UTF-8. A Pi that is not convinced closes the connection without answering. Then the Pi sends `hello`, the PC answers with its own, and frames flow both ways.

One frame:

| Field | Type | Notes |
|---|---|---|
| total length | u32 LE | bytes that follow this field |
| header length | u32 LE | |
| header | UTF-8 JSON | one message, with `type` and `version` `[major, minor]` |
| payload | raw bytes | image patches, Mono8; may be empty |

- Message types: `hello`, `status`, `shot`, `replay`, `still` (Pi → PC); `set_mode`, `config`, `setup`, `install_calibration`, `update_begin`, `update_chunk`, `update_commit` (PC → Pi). Fields are defined in `src/kestrel/protocol/messages.py` and `schemas/pi-pc-v1.schema.json`.
- `replay` is the impact clip for the replay page: its header says which shot and camera, the size and number of frames, the clip's frame rate, where it lies on the sensor and by how much it is reduced, and which frame is impact; the payload is `n_frames * width * height` bytes of Mono8. It follows the `shot` it belongs to. (The place and timing fields came with version 1.1.)
- Setup mode (version 1.3): `setup` turns it on and off on the Pi; while it is on the Pi sends `still`, one full-sensor frame per camera (raw Mono8, each camera's serial, size and place in the payload; length 0 for a camera that delivered nothing). `install_calibration` carries a calibration file's text in its header. `status` says which state the daemon is in (`capture`, `setup`, `uncalibrated`), which calibration it uses, the last setup error and a free-form health report. The PC sends these only to a daemon whose `hello` gave version 1.3 or later.
- Software update (version 1.4): `update_begin` announces a release bundle for the capture unit (its release, size, SHA-256 and a token for this attempt), `update_chunk` carries its bytes from `offset` in the payload, in order, and `update_commit` asks the unit to check it, install it and restart. The unit reports in `status.update`: whether it can be updated this way, the release it runs, how far the bundle has got, and why the last update failed. Sent only to a daemon that said 1.4 or later.
- A receiver rejects a major version it doesn't know. Within a major version, unknown fields are ignored, so a minor version may add fields.
- In a `shot`, each crop gives `x`, `y`, `w`, `h` in **full-sensor pixel coordinates** and the `offset` and `length` of its pixels in the payload. A crop's `kind` is `ball`, `club`, `club_background` or `background`. There is one `background` crop per camera: the region the ball crops cover, as it looked just before the shot (the average of a few frames). The analysis subtracts it, so it must cover every ball crop of that camera.
- `club` crops show the ground the club head comes through in the last frames before impact, and `club_background` the same ground before the swing: one per camera, carried on the bundle's first frame though it was taken earlier. Both are reduced. A crop's `scale` is the number of sensor pixels per crop pixel each way, so the crop covers `w * scale` by `h * scale` sensor pixels from (`x`, `y`), and each of its pixels is the mean of a block. (Version 1.2. A crop without `scale` is at full size.)
- A `.kshot` file is exactly one `shot` frame. `kestrel.protocol.bundle.ShotBundle` loads and saves them.

## Pi ↔ STM32 (UART)

One packet:

```
COBS( type:u8 | payload | crc16:u16 LE ) | 0x00
```

- CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no final XOR) over type and payload. Check value: CRC of ASCII `123456789` is `0x29B1`.
- Multi-byte fields are little-endian. A packet is at most 255 bytes before COBS.
- Every command gets a reply: `PONG` for `PING`, `STATUS` for `GET_STATUS`, `CONFIG` for `GET_CONFIG`, `ACK` for the rest. `TELEMETRY`, `STROBE_SUMMARY` and `FAULT_EVENT` are sent on their own and are never a reply.
- `PONG` carries the protocol version, which is 3. Version 2 (2026-12-22) took out `LASER` and STATUS's `laser` byte, because the Pi drives the laser and the LED strips itself. Version 3 (2026-12-22) added the strobe current sense: both flashes' currents in each telemetry record, the config messages, the summary and the fault event, and new fault flags. The capture daemon refuses a board that speaks another version.

| Type | Name | Direction | Payload |
|---|---|---|---|
| 0x01 | PING | Pi → STM32 | none |
| 0x02 | GET_STATUS | Pi → STM32 | none |
| 0x03 | SET_TIMING | Pi → STM32 | period_us u32, flash1_us u16, flash2_us u16, width_us u16, mode u8 |
| 0x04 | ARM | Pi → STM32 | none. Loads the timing and resets the frame counter to 0 |
| 0x05 | START | Pi → STM32 | none. First trigger is frame 0 |
| 0x06 | STOP | Pi → STM32 | none |
| 0x07 | (unused) | | Was LASER until protocol 2 (2026-12-22): the Pi drives the laser itself |
| 0x08 | CLEAR_FAULT | Pi → STM32 | none. Refused (ACK fault) while the cause is still there: COMP1 high, current with the strobe dark, or clear locked |
| 0x09 | GET_CONFIG | Pi → STM32 | key u8. Reply CONFIG, or ACK invalid for an unknown key. Allowed in any state |
| 0x0A | SET_CONFIG | Pi → STM32 | key u8, value u32. ACK invalid for an unknown or read-only key or a value outside its limits; bad state unless idle |
| 0x81 | PONG | STM32 → Pi | protocol_version u8, fw_major u8, fw_minor u8, fw_patch u8 |
| 0x82 | STATUS | STM32 → Pi | state u8, vin_mv u16, v5_mv u16, power_good u8, fault_flags u16, temperature_dc i16, frame_counter u32 |
| 0x83 | ACK | STM32 → Pi | cmd u8, result u8 |
| 0x84 | TELEMETRY | STM32 → Pi | count u8, then count × {frame_counter u32, cam1_delay_ticks u16, cam2_delay_ticks u16, flash1_adc u16, flash2_adc u16}; at most 20 records. Sent on its own |
| 0x85 | CONFIG | STM32 → Pi | key u8, value u32 |
| 0x86 | STROBE_SUMMARY | STM32 → Pi | frame_counter u32, then for flash 1 and flash 2: count u16, mean u16, min u16, max u16. Sent on its own once a second while running |
| 0x87 | FAULT_EVENT | STM32 → Pi | state u8, fault_flags u16, frame_counter u32, uptime_ms u32. Sent on its own when a fault or warning appears; the event line (Pi GPIO22) pulses with it |

| Enum | Values |
|---|---|
| mode | 0 off (triggers only), 1 single flash, 2 double flash |
| state | 0 idle, 1 armed, 2 running, 3 fault |
| result | 0 ok, 1 invalid (out of range or over a safety limit), 2 bad state, 3 unknown command, 4 fault latched |
| fault_flags (bits) | Latching (state fault): 0x0001 strobe overcurrent (COMP1 tripped TIM8's break), 0x0010 strobe stuck on (current while it should be dark), 0x0020 self-test failed (the trip chain did not trip). Warnings, kept until CLEAR_FAULT: 0x0002 undervoltage (not on this board), 0x0004 exposure feedback missing, 0x0008 timing rejected, 0x0040 self-test drew no current (no LEDs?), 0x0080 flash current low, 0x0100 flash current high, 0x0200 clear locked (tripped again within the re-trip window: clears refused until a reset) |
| config keys | 1 trip level (DAC counts, 465 = 7.5 A, 31 to 620), 2 nominal flash current (ADC counts, 0 = learn it), 3 and 4 health low and high (% of baseline, 85 and 115), 5 frames in a row before a health warning (10), 6 frames averaged for the baseline (200), 7 and 8 stuck-on level (31 = 0.5 A) and readings in a row (3), 9 re-trip window (10 s), 10 self-test on (1), 11 self-test trip level (62 = 1 A), 12 no-load level (16). Read only: 13 and 14 the baselines in use, 15 and 16 the frame and uptime when the last fault latched. Defaults and limits: `CONFIG` in `controller.py` |

- Flash offsets in SET_TIMING are measured from the camera trigger edge.
- Exposure delays are TIM2 ticks at 170 MHz; `0xFFFF` means no ExposureActive edge was captured for that frame.
- `temperature_dc` is in tenths of a degree C, from the MCU's own sensor.
- Strobe currents are ADC counts of the 0.05 Ω shunt on 3.3 V and 12 bits: amps = counts × 0.016117 (`adc_to_amps`). `0xFFFF` means that flash was not fired or not read.
- Protocol 3 (2026-12-22) added the strobe current sense. The Pi checks PONG's version and refuses a board that speaks another.

`vectors/controller-v3.json` holds one example of each message as `raw_hex` (before COBS) and `wire_hex` (as sent), with the config table and fault flags. The firmware's host tests (`firmware/tests`) decode and re-encode every one and check the table against the firmware's.

## Not a wire format

Two small helpers shared by the other packages:

- `workers.py`: a worker process that starts with `quiet_worker()` ends when the program that started it does, however that program was stopped, and leaves a Ctrl+C in the terminal to that program. `stop_now()` shuts a pool down without waiting for the jobs in hand. Used by the analysis service's workers and the simulator's render process.
- `servers.py`: `close_server()` stops an asyncio TCP server and its connections, including one that arrived just before the stop. Used by the analysis service, its web pages and the stand-in simulators.

## Other schemas

| File | What it describes |
|---|---|
| `schemas/calibration-v1.schema.json` | Calibration file (`calibfile.py`) |
| `schemas/shot-result.schema.json` | Solved shot (`result.py`), which also defines the sign conventions for launch direction and spin |
