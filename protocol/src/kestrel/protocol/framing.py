"""Pi <-> PC wire framing.

One frame:

    total_length  : u32 LE   bytes that follow this field
    header_length : u32 LE
    header        : UTF-8 JSON, one message from messages.py
    payload       : raw bytes (image patches), may be empty

A `.kshot` file is exactly one SHOT frame.
"""

import asyncio
import struct

import msgspec

from . import messages
from .messages import PROTOCOL_VERSION, Message

MAX_FRAME = 64 * 1024 * 1024
_PREFIX = struct.Struct("<I")
_decoder = msgspec.json.Decoder(Message)


class FramingError(ValueError):
    """The bytes are not a well-formed frame."""


class ProtocolVersionError(FramingError):
    """The peer speaks a major protocol version this build does not know."""


class _Envelope(msgspec.Struct):
    type: str
    version: tuple[int, int]


def encode_frame(message: Message, payload: bytes | memoryview = b"") -> bytes:
    header = msgspec.json.encode(message)
    total = _PREFIX.size + len(header) + len(payload)
    if total > MAX_FRAME:
        raise FramingError(f"frame of {total} bytes is over the {MAX_FRAME} byte limit")
    return b"".join((_PREFIX.pack(total), _PREFIX.pack(len(header)), header, payload))


def decode_body(body: bytes | memoryview) -> tuple[Message, memoryview]:
    """Decode a frame without its total_length prefix. Returns (message, payload)."""
    view = memoryview(body)
    if len(view) < _PREFIX.size:
        raise FramingError("frame is shorter than its header length field")
    (header_len,) = _PREFIX.unpack_from(view)
    if _PREFIX.size + header_len > len(view):
        raise FramingError("header length runs past the end of the frame")
    header = view[_PREFIX.size : _PREFIX.size + header_len]
    try:
        envelope = msgspec.json.decode(header, type=_Envelope)
    except msgspec.MsgspecError as exc:
        raise FramingError(f"bad header: {exc}") from exc
    if envelope.version[0] != PROTOCOL_VERSION[0]:
        raise ProtocolVersionError(
            f"message '{envelope.type}' has protocol version {envelope.version}, "
            f"this build speaks {PROTOCOL_VERSION}"
        )
    try:
        message = _decoder.decode(header)
    except msgspec.MsgspecError as exc:
        raise FramingError(f"bad '{envelope.type}' message: {exc}") from exc
    return message, view[_PREFIX.size + header_len :]


def decode_frame(data: bytes | memoryview) -> tuple[Message, memoryview]:
    """Decode exactly one complete frame, including its total_length prefix."""
    view = memoryview(data)
    if len(view) < _PREFIX.size:
        raise FramingError("frame is shorter than its length prefix")
    (total,) = _PREFIX.unpack_from(view)
    if total != len(view) - _PREFIX.size:
        raise FramingError(
            f"length prefix says {total} bytes, but {len(view) - _PREFIX.size} follow"
        )
    return decode_body(view[_PREFIX.size :])


async def read_frame(reader: asyncio.StreamReader) -> tuple[Message, memoryview]:
    """Read one frame from a stream. Raises asyncio.IncompleteReadError at end of stream."""
    (total,) = _PREFIX.unpack(await reader.readexactly(_PREFIX.size))
    if total > MAX_FRAME:
        raise FramingError(f"peer announced a {total} byte frame, limit is {MAX_FRAME}")
    return decode_body(await reader.readexactly(total))


def write_frame(
    writer: asyncio.StreamWriter, message: Message, payload: bytes | memoryview = b""
) -> None:
    """Queue one frame on a stream. Await writer.drain() afterwards."""
    writer.write(encode_frame(message, payload))


__all__ = [
    "MAX_FRAME",
    "FramingError",
    "ProtocolVersionError",
    "decode_body",
    "decode_frame",
    "encode_frame",
    "messages",
    "read_frame",
    "write_frame",
]
