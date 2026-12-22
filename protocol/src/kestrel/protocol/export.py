"""Regenerate the checked-in schema files and controller golden vectors.

    uv run python -m kestrel.protocol.export

The files live in protocol/schemas/ and protocol/vectors/. A test fails if they are
out of date, so a change to a wire format always shows up as a diff in review.
"""

import dataclasses
import enum
import json
from pathlib import Path

import msgspec

from . import calibfile, controller, messages, result

PROTOCOL_DIR = Path(__file__).resolve().parents[3]
SCHEMA_DIR = PROTOCOL_DIR / "schemas"
VECTOR_DIR = PROTOCOL_DIR / "vectors"


def _schema(types: list[type], title: str) -> str:
    schemas, components = msgspec.json.schema_components(types, ref_template="#/$defs/{name}")
    doc = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": title,
        "anyOf": schemas,
        "$defs": components,
    }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def schema_files() -> dict[str, str]:
    major = messages.PROTOCOL_VERSION[0]
    return {
        f"pi-pc-v{major}.schema.json": _schema(
            [
                messages.Hello,
                messages.Status,
                messages.Shot,
                messages.Replay,
                messages.Still,
                messages.Setup,
                messages.InstallCalibration,
                messages.UpdateBegin,
                messages.UpdateChunk,
                messages.UpdateCommit,
                messages.SetMode,
                messages.Config,
            ],
            "kestrel Pi <-> PC message headers",
        ),
        f"calibration-v{calibfile.SCHEMA_VERSION}.schema.json": _schema(
            [calibfile.Calibration], "kestrel calibration file"
        ),
        "shot-result.schema.json": _schema([result.ShotResult], "kestrel shot result"),
    }


def _example_messages() -> list[tuple[str, controller.Message]]:
    c = controller
    return [
        ("ping", c.Ping()),
        ("get_status", c.GetStatus()),
        (
            "set_timing_double",
            c.SetTiming(
                period_us=2050, flash1_us=20, flash2_us=1220, width_us=20, mode=c.Mode.DOUBLE
            ),
        ),
        (
            "set_timing_single",
            c.SetTiming(period_us=2050, flash1_us=20, flash2_us=0, width_us=20, mode=c.Mode.SINGLE),
        ),
        ("arm", c.Arm()),
        ("start", c.Start()),
        ("stop", c.Stop()),
        ("clear_fault", c.ClearFault()),
        ("pong", c.Pong(protocol_version=c.PROTOCOL_VERSION, fw_major=0, fw_minor=1, fw_patch=0)),
        (
            "status_running",
            c.Status(
                state=c.State.RUNNING,
                vin_mv=24050,
                v5_mv=5098,
                power_good=1,
                fault_flags=c.Fault.NONE,
                temperature_dc=312,
                frame_counter=123456,
            ),
        ),
        (
            "status_fault_cold",
            c.Status(
                state=c.State.FAULT,
                vin_mv=17900,
                v5_mv=0,
                power_good=0,
                fault_flags=c.Fault.STROBE_OVERCURRENT | c.Fault.CLEAR_LOCKED,
                temperature_dc=-55,
                frame_counter=0,
            ),
        ),
        ("ack_ok", c.Ack(cmd=c.SetTiming.TYPE, result=c.Result.OK)),
        ("ack_invalid", c.Ack(cmd=c.SetTiming.TYPE, result=c.Result.INVALID)),
        ("telemetry_empty", c.Telemetry(records=())),
        (
            "telemetry_two",
            c.Telemetry(
                records=(
                    c.TelemetryRecord(
                        frame_counter=0,
                        cam1_delay_ticks=2185,
                        cam2_delay_ticks=2702,
                        flash1_adc=323,
                        flash2_adc=319,
                    ),
                    c.TelemetryRecord(
                        frame_counter=256,
                        cam1_delay_ticks=2300,
                        cam2_delay_ticks=c.DELAY_MISSING,
                        flash1_adc=270,
                        flash2_adc=c.ADC_NONE,
                    ),
                )
            ),
        ),
        ("get_config", c.GetConfig(key=c.ConfigKey.TRIP_DAC)),
        ("set_config", c.SetConfig(key=c.ConfigKey.NOMINAL_ADC, value=323)),
        ("config", c.Config(key=c.ConfigKey.FAULT_MS, value=0x01020304)),
        (
            "strobe_summary",
            c.StrobeSummary(
                frame_counter=4878,
                flash1_count=488,
                flash1_mean=323,
                flash1_min=318,
                flash1_max=329,
                flash2_count=0,
                flash2_mean=c.ADC_NONE,
                flash2_min=c.ADC_NONE,
                flash2_max=c.ADC_NONE,
            ),
        ),
        (
            "fault_event",
            c.FaultEvent(
                state=c.State.FAULT,
                fault_flags=c.Fault.STROBE_STUCK_ON | c.Fault.HEALTH_HIGH,
                frame_counter=70000,
                uptime_ms=3_600_000,
            ),
        ),
    ]


def _fields(msg: controller.Message) -> dict:
    def plain(value):
        if isinstance(value, enum.Enum):
            return int(value)
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()}
        return value

    return plain(dataclasses.asdict(msg))


def vector_files() -> dict[str, str]:
    vectors = [
        {
            "name": name,
            "message": type(msg).__name__,
            "type": f"0x{msg.TYPE:02X}",
            "fields": _fields(msg),
            "raw_hex": controller.encode_raw(msg).hex(),
            "wire_hex": controller.encode(msg).hex(),
        }
        for name, msg in _example_messages()
    ]
    doc = {
        "protocol_version": controller.PROTOCOL_VERSION,
        "description": (
            "raw_hex is type | payload | CRC-16/CCITT-FALSE (little-endian). "
            "wire_hex is COBS(raw) followed by the 0x00 delimiter."
        ),
        "vectors": vectors,
        "config": [
            {
                "key": int(key),
                "name": key.name,
                "default": lim.default,
                "minimum": lim.minimum,
                "maximum": lim.maximum,
                "writable": lim.writable,
            }
            for key, lim in controller.CONFIG.items()
        ],
        "fault_flags": {f.name: int(f) for f in controller.Fault if f.value},
    }
    return {
        f"controller-v{controller.PROTOCOL_VERSION}.json": json.dumps(doc, indent=2) + "\n",
    }


def generated_files() -> dict[Path, str]:
    files = {SCHEMA_DIR / name: text for name, text in schema_files().items()}
    files.update({VECTOR_DIR / name: text for name, text in vector_files().items()})
    return files


def main() -> None:
    for path, text in generated_files().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        changed = not path.exists() or path.read_text(encoding="utf-8") != text
        path.write_text(text, encoding="utf-8", newline="\n")
        print(f"{'wrote' if changed else 'unchanged'}  {path.relative_to(PROTOCOL_DIR)}")


if __name__ == "__main__":
    main()
