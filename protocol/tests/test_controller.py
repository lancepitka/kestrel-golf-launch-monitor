import json
from pathlib import Path

import pytest

from kestrel.protocol import controller as c
from kestrel.protocol import export

VECTORS = Path(__file__).resolve().parents[1] / "vectors" / f"controller-v{c.PROTOCOL_VERSION}.json"


def test_crc16_check_value():
    # Published check value for CRC-16/CCITT-FALSE.
    assert c.crc16(b"123456789") == 0x29B1
    assert c.crc16(b"") == 0xFFFF


@pytest.mark.parametrize(
    ("plain", "encoded"),
    [
        # Examples from the COBS paper / Wikipedia table.
        ("00", "0101"),
        ("0000", "010101"),
        ("001100", "01021101"),
        ("11220033", "0311220233"),
        ("11223344", "0511223344"),
        ("11000000", "0211010101"),
    ],
)
def test_cobs_known_examples(plain, encoded):
    assert c.cobs_encode(bytes.fromhex(plain)).hex() == encoded
    assert c.cobs_decode(bytes.fromhex(encoded)).hex() == plain


@pytest.mark.parametrize("length", [0, 1, 253, 254, 255, 256, 600])
def test_cobs_round_trip_lengths(length):
    for data in (
        bytes(length),
        bytes([1 + (i % 255) for i in range(length)]),
        bytes(range(256)) * 3,
    ):
        data = data[:length]
        encoded = c.cobs_encode(data)
        assert 0 not in encoded
        assert c.cobs_decode(encoded) == data


def test_cobs_decode_rejects_bad_blocks():
    with pytest.raises(c.PacketError):
        c.cobs_decode(bytes.fromhex("0511"))  # code runs past the end
    with pytest.raises(c.PacketError):
        c.cobs_decode(bytes.fromhex("020100"))  # zero inside the block


def test_every_message_round_trips():
    for _, msg in export._example_messages():
        (decoded,) = c.PacketDecoder().feed(c.encode(msg))
        assert decoded == msg
        assert type(decoded) is type(msg)


def test_golden_vectors_match_the_codec():
    """The checked-in vectors are what the firmware is tested against."""
    doc = json.loads(VECTORS.read_text(encoding="utf-8"))
    examples = dict(export._example_messages())
    assert [v["name"] for v in doc["vectors"]] == list(examples)
    for vector in doc["vectors"]:
        msg = examples[vector["name"]]
        assert c.encode_raw(msg).hex() == vector["raw_hex"]
        assert c.encode(msg).hex() == vector["wire_hex"]
        assert c.PacketDecoder().feed(bytes.fromhex(vector["wire_hex"])) == [msg]


def test_decoder_handles_split_and_joined_packets():
    stream = c.encode(c.Ping()) + c.encode(c.Laser(on=1)) + c.encode(c.Stop())
    decoder = c.PacketDecoder()
    out = []
    for i in range(len(stream)):
        out += decoder.feed(stream[i : i + 1])
    assert out == [c.Ping(), c.Laser(on=1), c.Stop()]
    assert decoder.errors == 0


def test_decoder_skips_corrupt_packets_and_recovers():
    good = c.encode(c.Ack(cmd=c.Start.TYPE, result=c.Result.OK))
    corrupt = bytearray(good)
    corrupt[2] ^= 0x40  # flip a bit without creating a zero
    assert 0 not in corrupt[:-1]
    decoder = c.PacketDecoder()
    out = decoder.feed(b"\xff\xfe\x00" + bytes(corrupt) + good)
    assert out == [c.Ack(cmd=c.Start.TYPE, result=c.Result.OK)]
    assert decoder.errors == 2


def test_decoder_rejects_unknown_type_and_bad_length():
    for body in (bytes([0x7F]), bytes([c.SetTiming.TYPE, 1, 2, 3])):
        raw = body + c.crc16(body).to_bytes(2, "little")
        decoder = c.PacketDecoder()
        assert decoder.feed(c.cobs_encode(raw) + b"\x00") == []
        assert decoder.errors == 1


def test_decoder_drops_runaway_garbage():
    decoder = c.PacketDecoder()
    assert decoder.feed(b"\x55" * 2000) == []
    assert decoder.errors == 1
    assert decoder.feed(c.encode(c.Ping())) == [c.Ping()]


def test_unknown_enum_value_is_a_packet_error():
    body = bytes([c.Ack.TYPE, c.Start.TYPE, 99])
    with pytest.raises(c.PacketError):
        c.decode_raw(body + c.crc16(body).to_bytes(2, "little"))


def test_telemetry_record_limit():
    rec = c.TelemetryRecord(1, 2, 3, 4)
    c.encode(c.Telemetry(records=(rec,) * c.MAX_TELEMETRY_RECORDS))
    with pytest.raises(c.PacketError):
        c.encode(c.Telemetry(records=(rec,) * (c.MAX_TELEMETRY_RECORDS + 1)))


def test_exposure_delay_tick_conversion():
    assert c.ticks_to_us(c.DELAY_MISSING) is None
    assert c.us_to_ticks(None) == c.DELAY_MISSING
    assert c.ticks_to_us(c.us_to_ticks(12.85)) == pytest.approx(12.85, abs=0.01)
