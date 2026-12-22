"""Pi <-> STM32 control link (project notes 10.5).

Wire format, one packet:

    COBS( type:u8 | payload | crc16:u16 LE ) | 0x00

The CRC is CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no final
XOR) over the type byte and payload. Multi-byte fields are little-endian. The
packet before COBS encoding is at most MAX_PACKET bytes.

The byte layouts here are the reference for the C firmware. The golden vectors in
protocol/vectors/ are generated from this module (see export.py) and the firmware
tests should decode and re-encode the same vectors.
"""

import dataclasses
import enum
import struct
from dataclasses import dataclass
from typing import ClassVar

# 2 (2026-12-22): LASER (0x07) and STATUS's laser byte removed; the Pi drives the
# laser itself. 0x07 stays unused, so an old message is refused, not misread.
# 3 (2026-12-22): strobe current sense. Telemetry carries both flashes' currents;
# GET_CONFIG/SET_CONFIG, STROBE_SUMMARY and FAULT_EVENT added; new fault flags.
PROTOCOL_VERSION = 3
MAX_PACKET = 255  # type + payload + CRC, before COBS
MAX_TELEMETRY_RECORDS = 20

# Strobe current: PB1 reads the 0.05 ohm shunt under the strobe FET, 12 bits on 3.3 V.
ADC_FULL_SCALE_V = 3.3
ADC_COUNTS = 4095
SHUNT_OHMS = 0.05
ADC_NONE = 0xFFFF  # no reading: that flash was not fired or not sampled

# Exposure-delay captures are TIM2 ticks at the 170 MHz timer clock.
EXPOSURE_TICK_HZ = 170_000_000
DELAY_MISSING = 0xFFFF  # no ExposureActive edge was captured for that frame


class PacketError(ValueError):
    """A packet could not be decoded (bad COBS, CRC, length or type)."""


# --------------------------------------------------------------------------- CRC and COBS


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE. crc16(b"123456789") == 0x29B1."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def cobs_encode(data: bytes) -> bytes:
    """COBS-encode `data`. The result contains no 0x00 bytes; the delimiter is not added."""
    out = bytearray()
    code_index = 0
    out.append(0)  # placeholder for the first code byte
    code = 1
    for byte in data:
        if byte == 0:
            out[code_index] = code
            code_index = len(out)
            out.append(0)
            code = 1
        else:
            out.append(byte)
            code += 1
            if code == 0xFF:
                out[code_index] = code
                code_index = len(out)
                out.append(0)
                code = 1
    out[code_index] = code
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    """Decode a COBS block (without the trailing 0x00 delimiter)."""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        code = data[i]
        if code == 0:
            raise PacketError("zero byte inside COBS block")
        end = i + code
        if end > n:
            raise PacketError("COBS block is truncated")
        out += data[i + 1 : end]
        i = end
        if code != 0xFF and i < n:
            out.append(0)
    return bytes(out)


# --------------------------------------------------------------------------- enums


class Mode(enum.IntEnum):
    OFF = 0  # camera triggers only, no strobe
    SINGLE = 1  # one flash per frame
    DOUBLE = 2  # two flashes per frame


class State(enum.IntEnum):
    IDLE = 0
    ARMED = 1
    RUNNING = 2
    FAULT = 3


class Result(enum.IntEnum):
    OK = 0
    INVALID = 1  # parameter out of range or over a safety limit
    BAD_STATE = 2  # command not allowed in the current state
    UNKNOWN = 3  # unknown command type
    FAULT = 4  # refused because a fault is latched


class Fault(enum.IntFlag):
    """STATUS's fault_flags. LATCHING ones put the board in FAULT; the rest are warnings
    that stay set until CLEAR_FAULT."""

    NONE = 0
    STROBE_OVERCURRENT = 0x0001  # COMP1 tripped TIM8's break: the strobe is off (latches)
    UNDERVOLTAGE = 0x0002  # not on this board: no voltage sense
    EXPOSURE_MISSING = 0x0004  # a camera's ExposureActive feedback did not arrive
    TIMING_REJECTED = 0x0008  # the last SET_TIMING was over a safety limit
    STROBE_STUCK_ON = 0x0010  # current while the strobe should be dark (latches)
    SELFTEST_FAIL = 0x0020  # the trip chain did not trip on a test flash (latches)
    SELFTEST_NO_LOAD = 0x0040  # the test flash drew no current: no LEDs connected?
    HEALTH_LOW = 0x0080  # a flash's current under the low limit for several frames
    HEALTH_HIGH = 0x0100  # a flash's current over the high limit for several frames
    CLEAR_LOCKED = 0x0200  # tripped again soon after a clear: clears refused until reset


LATCHING = Fault.STROBE_OVERCURRENT | Fault.STROBE_STUCK_ON | Fault.SELFTEST_FAIL


class ConfigKey(enum.IntEnum):
    """GET_CONFIG / SET_CONFIG keys. Values are u32; see CONFIG for defaults and limits."""

    TRIP_DAC = 1  # overcurrent trip, DAC3 counts on 3.3 V (465 = 0.375 V = 7.5 A)
    NOMINAL_ADC = 2  # expected flash current in ADC counts; 0 = learn it at power-up
    HEALTH_LOW_PCT = 3
    HEALTH_HIGH_PCT = 4
    HEALTH_FRAMES = 5  # frames in a row outside the limits before a warning
    BASELINE_FRAMES = 6  # frames averaged after power-up for the learnt baseline
    STUCK_ADC = 7  # current that counts as "on" in a dark-time reading (31 = 0.5 A)
    STUCK_SAMPLES = 8  # dark-time readings in a row (10 ms apart) that latch STUCK_ON
    RETRIP_WINDOW_S = 9  # a trip this soon after a clear locks out further clears
    SELFTEST_ENABLE = 10  # 1: test the trip chain before the first flash
    SELFTEST_DAC = 11  # the trip level for the test flash (62 = 1.0 A)
    NO_LOAD_ADC = 12  # a test flash under this reads as "no LEDs connected"
    BASELINE1_ADC = 13  # read only: the baseline in use for flash 1 (0 = not learnt yet)
    BASELINE2_ADC = 14  # read only: the same for flash 2
    FAULT_FRAME = 15  # read only: the frame counter when the last fault latched
    FAULT_MS = 16  # read only: milliseconds since power-up when it latched


@dataclass(frozen=True)
class ConfigLimits:
    default: int
    minimum: int
    maximum: int
    writable: bool = True


# The firmware's table must match (firmware/tests checks it against the vectors).
CONFIG: dict[ConfigKey, ConfigLimits] = {
    ConfigKey.TRIP_DAC: ConfigLimits(465, 31, 620),  # 0.5 A to 10 A
    ConfigKey.NOMINAL_ADC: ConfigLimits(0, 0, 4095),
    ConfigKey.HEALTH_LOW_PCT: ConfigLimits(85, 10, 100),
    ConfigKey.HEALTH_HIGH_PCT: ConfigLimits(115, 100, 400),
    ConfigKey.HEALTH_FRAMES: ConfigLimits(10, 1, 10000),
    ConfigKey.BASELINE_FRAMES: ConfigLimits(200, 10, 100000),
    ConfigKey.STUCK_ADC: ConfigLimits(31, 5, 620),
    ConfigKey.STUCK_SAMPLES: ConfigLimits(3, 2, 100),
    ConfigKey.RETRIP_WINDOW_S: ConfigLimits(10, 0, 3600),
    ConfigKey.SELFTEST_ENABLE: ConfigLimits(1, 0, 1),
    ConfigKey.SELFTEST_DAC: ConfigLimits(62, 16, 465),
    ConfigKey.NO_LOAD_ADC: ConfigLimits(16, 1, 620),
    ConfigKey.BASELINE1_ADC: ConfigLimits(0, 0, 0xFFFFFFFF, writable=False),
    ConfigKey.BASELINE2_ADC: ConfigLimits(0, 0, 0xFFFFFFFF, writable=False),
    ConfigKey.FAULT_FRAME: ConfigLimits(0, 0, 0xFFFFFFFF, writable=False),
    ConfigKey.FAULT_MS: ConfigLimits(0, 0, 0xFFFFFFFF, writable=False),
}


def adc_to_amps(counts: int) -> float | None:
    """A strobe current reading in amps (None for ADC_NONE)."""
    if counts == ADC_NONE:
        return None
    return counts * ADC_FULL_SCALE_V / ADC_COUNTS / SHUNT_OHMS


def amps_to_adc(amps: float) -> int:
    return min(ADC_COUNTS, max(0, round(amps * SHUNT_OHMS * ADC_COUNTS / ADC_FULL_SCALE_V)))


# --------------------------------------------------------------------------- messages


@dataclass(frozen=True)
class _Fixed:
    """A message with a fixed struct layout. Fields are packed in dataclass order."""

    TYPE: ClassVar[int]
    FMT: ClassVar[str] = ""

    def payload(self) -> bytes:
        return struct.pack("<" + self.FMT, *(int(v) for v in dataclasses.astuple(self)))

    @classmethod
    def from_payload(cls, data: bytes):
        fmt = "<" + cls.FMT
        if len(data) != struct.calcsize(fmt):
            raise PacketError(
                f"{cls.__name__}: payload is {len(data)} bytes, expected {struct.calcsize(fmt)}"
            )
        values = struct.unpack(fmt, data)
        fields = dataclasses.fields(cls)
        try:
            converted = [
                f.type(v) if isinstance(f.type, type) and issubclass(f.type, enum.Enum) else v
                for f, v in zip(fields, values, strict=True)
            ]
        except ValueError as exc:
            raise PacketError(f"{cls.__name__}: {exc}") from exc
        return cls(*converted)


# Host -> device


@dataclass(frozen=True)
class Ping(_Fixed):
    TYPE: ClassVar[int] = 0x01


@dataclass(frozen=True)
class GetStatus(_Fixed):
    TYPE: ClassVar[int] = 0x02


@dataclass(frozen=True)
class SetTiming(_Fixed):
    """Flash offsets are from the camera trigger edge. flash2_us is ignored unless DOUBLE."""

    TYPE: ClassVar[int] = 0x03
    FMT: ClassVar[str] = "IHHHB"
    period_us: int
    flash1_us: int
    flash2_us: int
    width_us: int
    mode: Mode


@dataclass(frozen=True)
class Arm(_Fixed):
    """Load the timing, reset the frame counter to 0, outputs idle."""

    TYPE: ClassVar[int] = 0x04


@dataclass(frozen=True)
class Start(_Fixed):
    """Start the trigger train. The first trigger is frame 0."""

    TYPE: ClassVar[int] = 0x05


@dataclass(frozen=True)
class Stop(_Fixed):
    TYPE: ClassVar[int] = 0x06


@dataclass(frozen=True)
class ClearFault(_Fixed):
    """Back to IDLE with the triggers stopped. Refused (Ack FAULT) while the cause is
    still there: COMP1 high, current in the dark, or CLEAR_LOCKED."""

    TYPE: ClassVar[int] = 0x08


@dataclass(frozen=True)
class GetConfig(_Fixed):
    """Reply: CONFIG, or Ack INVALID for an unknown key."""

    TYPE: ClassVar[int] = 0x09
    FMT: ClassVar[str] = "B"
    key: int


@dataclass(frozen=True)
class SetConfig(_Fixed):
    """Ack OK; INVALID for an unknown or read-only key or a value outside CONFIG's
    limits; BAD_STATE unless IDLE."""

    TYPE: ClassVar[int] = 0x0A
    FMT: ClassVar[str] = "BI"
    key: int
    value: int


# Device -> host


@dataclass(frozen=True)
class Pong(_Fixed):
    TYPE: ClassVar[int] = 0x81
    FMT: ClassVar[str] = "BBBB"
    protocol_version: int
    fw_major: int
    fw_minor: int
    fw_patch: int


@dataclass(frozen=True)
class Status(_Fixed):
    TYPE: ClassVar[int] = 0x82
    FMT: ClassVar[str] = "BHHBHhI"
    state: State
    vin_mv: int
    v5_mv: int
    power_good: int
    fault_flags: Fault
    temperature_dc: int  # tenths of a degree C
    frame_counter: int


@dataclass(frozen=True)
class Ack(_Fixed):
    """Reply to every command that has no reply of its own. `cmd` is the command's TYPE."""

    TYPE: ClassVar[int] = 0x83
    FMT: ClassVar[str] = "BB"
    cmd: int
    result: Result


@dataclass(frozen=True)
class TelemetryRecord:
    """One frame. flashN_adc: the strobe current mid-flash (ADC counts, adc_to_amps),
    ADC_NONE if that flash was not fired."""

    FMT: ClassVar[str] = "IHHHH"
    frame_counter: int
    cam1_delay_ticks: int
    cam2_delay_ticks: int
    flash1_adc: int
    flash2_adc: int

    def strobe_adc(self) -> int:
        """The frame's highest flash reading, 0 if neither flash was read."""
        return max((v for v in (self.flash1_adc, self.flash2_adc) if v != ADC_NONE), default=0)


@dataclass(frozen=True)
class Telemetry:
    """Per-frame records, batched. Payload: count:u8, then `count` records."""

    TYPE: ClassVar[int] = 0x84
    records: tuple[TelemetryRecord, ...]

    def payload(self) -> bytes:
        if len(self.records) > MAX_TELEMETRY_RECORDS:
            raise PacketError(f"at most {MAX_TELEMETRY_RECORDS} telemetry records per packet")
        out = bytearray([len(self.records)])
        for rec in self.records:
            out += struct.pack("<" + TelemetryRecord.FMT, *dataclasses.astuple(rec))
        return bytes(out)

    @classmethod
    def from_payload(cls, data: bytes):
        size = struct.calcsize("<" + TelemetryRecord.FMT)
        if not data or len(data) != 1 + data[0] * size:
            raise PacketError("Telemetry: payload length does not match its record count")
        records = tuple(
            TelemetryRecord(*struct.unpack_from("<" + TelemetryRecord.FMT, data, 1 + i * size))
            for i in range(data[0])
        )
        return cls(records)


@dataclass(frozen=True)
class Config(_Fixed):
    """Reply to GET_CONFIG."""

    TYPE: ClassVar[int] = 0x85
    FMT: ClassVar[str] = "BI"
    key: int
    value: int


@dataclass(frozen=True)
class StrobeSummary(_Fixed):
    """Sent on its own once a second while RUNNING: each flash's current over that
    second, in ADC counts. A flash with count 0 has mean, min and max ADC_NONE."""

    TYPE: ClassVar[int] = 0x86
    FMT: ClassVar[str] = "IHHHHHHHH"
    frame_counter: int  # the last frame counted
    flash1_count: int
    flash1_mean: int
    flash1_min: int
    flash1_max: int
    flash2_count: int
    flash2_mean: int
    flash2_min: int
    flash2_max: int


@dataclass(frozen=True)
class FaultEvent(_Fixed):
    """Sent on its own when a fault latches (the event line to the Pi pulses too)."""

    TYPE: ClassVar[int] = 0x87
    FMT: ClassVar[str] = "BHII"
    state: State
    fault_flags: Fault
    frame_counter: int
    uptime_ms: int


# Device -> host messages that are not replies to a command.
UNSOLICITED = (Telemetry, StrobeSummary, FaultEvent)

Message = (
    Ping
    | GetStatus
    | SetTiming
    | Arm
    | Start
    | Stop
    | ClearFault
    | GetConfig
    | SetConfig
    | Pong
    | Status
    | Ack
    | Telemetry
    | Config
    | StrobeSummary
    | FaultEvent
)

MESSAGE_TYPES: dict[int, type] = {
    cls.TYPE: cls
    for cls in (
        Ping,
        GetStatus,
        SetTiming,
        Arm,
        Start,
        Stop,
        ClearFault,
        GetConfig,
        SetConfig,
        Pong,
        Status,
        Ack,
        Telemetry,
        Config,
        StrobeSummary,
        FaultEvent,
    )
}


def ticks_to_us(ticks: int) -> float | None:
    """Convert an exposure-delay capture to microseconds (None if the edge was missing)."""
    if ticks == DELAY_MISSING:
        return None
    return ticks * 1e6 / EXPOSURE_TICK_HZ


def us_to_ticks(delay_us: float | None) -> int:
    if delay_us is None:
        return DELAY_MISSING
    return min(DELAY_MISSING - 1, round(delay_us * EXPOSURE_TICK_HZ / 1e6))


# --------------------------------------------------------------------------- packets


def encode_raw(msg: Message) -> bytes:
    """The packet before COBS: type, payload, CRC."""
    body = bytes([msg.TYPE]) + msg.payload()
    raw = body + struct.pack("<H", crc16(body))
    if len(raw) > MAX_PACKET:
        raise PacketError(f"packet is {len(raw)} bytes, limit is {MAX_PACKET}")
    return raw


def encode(msg: Message) -> bytes:
    """Bytes to put on the wire for one message, including the 0x00 delimiter."""
    return cobs_encode(encode_raw(msg)) + b"\x00"


def decode_raw(raw: bytes) -> Message:
    if len(raw) < 3:
        raise PacketError("packet is shorter than type + CRC")
    if len(raw) > MAX_PACKET:
        raise PacketError("packet is too long")
    body, (crc,) = raw[:-2], struct.unpack("<H", raw[-2:])
    if crc16(body) != crc:
        raise PacketError("CRC mismatch")
    cls = MESSAGE_TYPES.get(body[0])
    if cls is None:
        raise PacketError(f"unknown message type 0x{body[0]:02X}")
    return cls.from_payload(body[1:])


class PacketDecoder:
    """Turns a byte stream into messages. Bad packets are counted and skipped."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.errors = 0
        self.last_error: str | None = None

    def feed(self, data: bytes) -> list[Message]:
        messages: list[Message] = []
        self._buf += data
        while True:
            end = self._buf.find(0)
            if end < 0:
                break
            block = bytes(self._buf[:end])
            del self._buf[: end + 1]
            if not block:
                continue  # consecutive delimiters are harmless
            try:
                messages.append(decode_raw(cobs_decode(block)))
            except PacketError as exc:
                self.errors += 1
                self.last_error = str(exc)
        # A delimiter must arrive within one maximum-size packet; drop runaway garbage.
        if len(self._buf) > MAX_PACKET + MAX_PACKET // 254 + 2:
            self._buf.clear()
            self.errors += 1
            self.last_error = "no delimiter within the maximum packet length"
        return messages
