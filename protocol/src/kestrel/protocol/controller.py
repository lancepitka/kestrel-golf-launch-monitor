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

PROTOCOL_VERSION = 1
MAX_PACKET = 255  # type + payload + CRC, before COBS
MAX_TELEMETRY_RECORDS = 24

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
    NONE = 0
    COMP_TRIP = 1  # strobe overcurrent comparator tripped the timer break
    UNDERVOLTAGE = 2
    EXPOSURE_MISSING = 4  # a camera's ExposureActive feedback did not arrive
    TIMING_REJECTED = 8  # the last SET_TIMING was over a safety limit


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
class Laser(_Fixed):
    TYPE: ClassVar[int] = 0x07
    FMT: ClassVar[str] = "B"
    on: int


@dataclass(frozen=True)
class ClearFault(_Fixed):
    TYPE: ClassVar[int] = 0x08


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
    FMT: ClassVar[str] = "BHHBHhIB"
    state: State
    vin_mv: int
    v5_mv: int
    power_good: int
    fault_flags: Fault
    temperature_dc: int  # tenths of a degree C
    frame_counter: int
    laser: int


@dataclass(frozen=True)
class Ack(_Fixed):
    """Reply to every command that has no reply of its own. `cmd` is the command's TYPE."""

    TYPE: ClassVar[int] = 0x83
    FMT: ClassVar[str] = "BB"
    cmd: int
    result: Result


@dataclass(frozen=True)
class TelemetryRecord:
    FMT: ClassVar[str] = "IHHH"
    frame_counter: int
    cam1_delay_ticks: int
    cam2_delay_ticks: int
    strobe_peak_adc: int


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


Message = (
    Ping
    | GetStatus
    | SetTiming
    | Arm
    | Start
    | Stop
    | Laser
    | ClearFault
    | Pong
    | Status
    | Ack
    | Telemetry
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
        Laser,
        ClearFault,
        Pong,
        Status,
        Ack,
        Telemetry,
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
