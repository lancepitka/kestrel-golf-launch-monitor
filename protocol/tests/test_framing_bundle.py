import asyncio
import struct

import msgspec
import numpy as np
import pytest

from kestrel.protocol import framing, messages
from kestrel.protocol.bundle import BundleBuilder, BundleError, ShotBundle
from kestrel.protocol.messages import CROP_BALL, CROP_CLUB, MODE_DOUBLE, Timing

TIMING = Timing(
    period_us=2050.0, exposure_us=1300.0, flash_offsets_us=(20.0, 1220.0), flash_width_us=20.0
)


def make_bundle(seed: int = 0) -> tuple[ShotBundle, list[np.ndarray]]:
    rng = np.random.default_rng(seed)
    builder = BundleBuilder(
        shot_id="test-1",
        mode=MODE_DOUBLE,
        timing=TIMING,
        serials=("CAM-A", "CAM-B"),
        calibration_id="cal-1",
        meta={"truth": {"speed_mps": 70.0}},
    )
    patches = []
    for camera in (0, 1):
        for index in range(3):
            frame = builder.add_frame(
                camera,
                frame_index=100 + index,
                frame_id=5000 + index,
                timestamp_ns=1_000_000 * index,
                exposure_delay_us=12.9,
            )
            ball = rng.integers(0, 256, (128, 128), dtype=np.uint8)
            club = rng.integers(0, 256, (64, 96), dtype=np.uint8)
            builder.add_crop(frame, CROP_BALL, 400 + index * 240, 300, ball)
            builder.add_crop(frame, CROP_CLUB, 200, 280, club)
            patches += [ball, club]
    return builder.build(), patches


def test_message_round_trip_for_every_type():
    samples = [
        messages.Hello(software_version="0.1.0", camera_serials=["A", "B"], calibration_id="c"),
        messages.Status(ready=True, ball_detected=False, fps=487.8, dropped_frames=2),
        messages.Replay(shot_id="s", camera=0, width=360, height=120, n_frames=2, fps=488.0),
        messages.SetMode(club="DR", mode=""),
        messages.Config(values={"impact": {"pre_ms": 30}}),
    ]
    for message in samples:
        decoded, payload = framing.decode_frame(framing.encode_frame(message, b"\x01\x02"))
        assert decoded == message
        assert bytes(payload) == b"\x01\x02"


def test_bundle_round_trip_keeps_every_patch(tmp_path):
    bundle, patches = make_bundle()
    path = bundle.save(tmp_path / "nested" / "shot.kshot")
    loaded = ShotBundle.load(path)

    assert loaded.shot == bundle.shot
    assert loaded.shot.meta["truth"]["speed_mps"] == 70.0
    assert path.read_bytes() == bundle.to_bytes()  # the file is the wire frame

    crops = [c for cam in loaded.shot.cameras for f in cam.frames for c in f.crops]
    assert len(crops) == len(patches) == 12
    for crop, original in zip(crops, patches, strict=True):
        assert np.array_equal(loaded.patch(crop), original)
    assert crops[0].kind == CROP_BALL and (crops[0].x, crops[0].y) == (400, 300)
    assert crops[1].kind == CROP_CLUB and (crops[1].w, crops[1].h) == (96, 64)


def test_other_major_version_is_rejected():
    hello = messages.Hello(software_version="9", camera_serials=[], version=(2, 0))
    with pytest.raises(framing.ProtocolVersionError):
        framing.decode_frame(framing.encode_frame(hello))


def test_newer_minor_version_with_extra_fields_is_accepted():
    header = msgspec.json.encode(
        {"type": "status", "version": [1, 7], "ready": True, "ball_detected": True, "new_field": 1}
    )
    body = struct.pack("<I", len(header)) + header
    message, _ = framing.decode_frame(struct.pack("<I", len(body)) + body)
    assert isinstance(message, messages.Status) and message.ready


@pytest.mark.parametrize("cut", [0, 3, 6, 20])
def test_truncated_frames_are_errors(cut):
    data = framing.encode_frame(messages.SetMode(club="PT"))
    with pytest.raises(framing.FramingError):
        framing.decode_frame(data[:cut])


def test_unknown_message_type_is_an_error():
    header = b'{"type":"nonsense","version":[1,0]}'
    body = struct.pack("<I", len(header)) + header
    with pytest.raises(framing.FramingError):
        framing.decode_frame(struct.pack("<I", len(body)) + body)


def test_a_reduced_crop_says_by_how_much():
    builder = BundleBuilder(shot_id="t", mode=MODE_DOUBLE, timing=TIMING, serials=("A", "B"))
    frame = builder.add_frame(0, frame_index=1, frame_id=1, timestamp_ns=1)
    builder.add_frame(1, frame_index=1, frame_id=1, timestamp_ns=1)
    small = np.arange(12, dtype=np.uint8).reshape(3, 4)
    builder.add_crop(frame, CROP_CLUB, 200, 300, small, scale=2)
    builder.add_crop(frame, CROP_BALL, 0, 0, small)
    bundle = ShotBundle.from_bytes(builder.build().to_bytes())
    club, ball = bundle.shot.cameras[0].frames[0].crops
    # Four by three of its own pixels, covering eight by six of the sensor's from (200, 300).
    assert (club.x, club.y, club.w, club.h, club.scale) == (200, 300, 4, 3, 2)
    assert ball.scale == 1
    assert np.array_equal(bundle.patch(club), small)

    bundle.shot.cameras[0].frames[0].crops[0] = msgspec.structs.replace(club, scale=0)
    with pytest.raises(BundleError):
        bundle.validate()


def test_crop_outside_the_payload_is_rejected():
    bundle, _ = make_bundle()
    with pytest.raises(BundleError):
        ShotBundle.from_message(bundle.shot, bytes(bundle.payload)[:-1])
    with pytest.raises(BundleError):
        ShotBundle.from_message(messages.SetMode(), b"")


def test_frames_over_a_stream():
    bundle, _ = make_bundle()

    async def scenario():
        received = []

        async def handle(reader, writer):
            try:
                while True:
                    received.append(await framing.read_frame(reader))
            except asyncio.IncompleteReadError:
                pass
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        framing.write_frame(writer, messages.Status(ready=True, ball_detected=True))
        framing.write_frame(writer, bundle.shot, bundle.payload)
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        for _ in range(200):
            if len(received) == 2:
                break
            await asyncio.sleep(0.01)
        server.close()
        await server.wait_closed()
        return received

    received = asyncio.run(scenario())
    assert isinstance(received[0][0], messages.Status)
    again = ShotBundle.from_message(*received[1])
    assert again.shot == bundle.shot and bytes(again.payload) == bytes(bundle.payload)
