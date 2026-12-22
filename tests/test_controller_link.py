"""The capture daemon's control-board client against the simulated board, byte for byte."""

import struct
import time
from types import SimpleNamespace

import pytest

from kestrel.capture.controller import (
    CommandRejected,
    ControllerClient,
    ControllerTimeout,
    SerialLink,
    wire_mode,
)
from kestrel.protocol import controller as wire
from kestrel.protocol.messages import Timing
from kestrel.sim.controller import SimController, SimSerial, serve_tcp, timing_allowed
from kestrel.sim.world import ManualClock, SimWorld

PERIOD_NS = 2_050_000


def wait_for(condition, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.002)
    return condition()


@pytest.fixture
def rig(sim):
    world = SimWorld(sim, ManualClock())
    board = SimController(world)
    link = SimSerial(board)
    records: list = []
    events: list = []
    client = ControllerClient(
        link, timeout_s=2.0, on_telemetry=records.extend, on_event=events.append
    )
    yield SimpleNamespace(
        world=world,
        board=board,
        client=client,
        records=records,
        events=events,
        double=sim.cfg.timing.timing("double"),
        single=sim.cfg.timing.timing("single"),
    )
    client.close()
    link.close()


def start(rig, mode: str = "double") -> None:
    rig.client.set_timing(rig.double if mode == "double" else rig.single, mode)
    rig.client.arm()
    rig.client.start_triggers()


def test_ping_and_status_of_an_idle_board(rig):
    pong = rig.client.ping()
    assert pong.protocol_version == wire.PROTOCOL_VERSION
    status = rig.client.status()
    assert status.state is wire.State.IDLE and status.fault_flags == wire.Fault.NONE
    assert 23_900 <= status.vin_mv <= 24_100 and 4_950 <= status.v5_mv <= 5_050
    assert status.power_good == 1 and status.frame_counter == 0


def test_the_trigger_train_starts_stopped_armed_and_counts_from_zero(rig):
    start(rig)
    run = rig.world.run
    assert run.running and run.period_ns == PERIOD_NS
    assert run.timing.flash_offsets_us == (20.0, 1220.0) and run.timing.flash_width_us == 20.0
    assert rig.client.status().state is wire.State.RUNNING
    assert rig.client.status().frame_counter == 0  # the first trigger is one period away

    rig.world.clock.advance(20 * PERIOD_NS)
    assert rig.client.status().frame_counter == 20

    rig.client.stop_triggers()
    assert not rig.world.run.running
    assert rig.client.status().state is wire.State.IDLE
    rig.world.clock.advance(5 * PERIOD_NS)
    assert rig.client.status().frame_counter == 20  # no triggers while stopped

    start(rig, "single")
    assert rig.world.run.id == run.id + 1
    assert rig.world.run.timing.flash_offsets_us == (20.0,)
    assert rig.client.status().frame_counter == 0


def test_commands_out_of_order_are_refused(rig):
    with pytest.raises(CommandRejected) as refused:
        rig.client.start_triggers()  # not armed
    assert refused.value.result is wire.Result.BAD_STATE

    rig.client.arm()
    with pytest.raises(CommandRejected):
        rig.client.arm()
    with pytest.raises(CommandRejected) as refused:
        rig.client.set_timing(rig.double, "double")  # timing is fixed once armed
    assert refused.value.result is wire.Result.BAD_STATE
    rig.client.start_triggers()
    with pytest.raises(CommandRejected):
        rig.client.set_timing(rig.double, "double")
    rig.client.stop_triggers()
    rig.client.stop_triggers()  # stopping twice is harmless


def timing(**changes) -> Timing:
    values = dict(
        period_us=2050.0, exposure_us=1300.0, flash_offsets_us=(20.0, 1220.0), flash_width_us=20.0
    )
    values.update(changes)
    return Timing(**values)


@pytest.mark.parametrize(
    "bad",
    [
        timing(flash_width_us=51.0),  # over the 50 us limit
        timing(flash_width_us=0.0),
        timing(period_us=2049.0),  # faster than the camera can read out
        timing(flash_offsets_us=(20.0, 30.0)),  # second flash before the first has ended
        timing(flash_offsets_us=(20.0, 2020.0)),  # runs into the next frame
        timing(flash_offsets_us=(20.0, 1290.0)),  # ends after the 1300 us exposure
        timing(flash_offsets_us=(10.0, 1220.0)),  # before the exposure has started
    ],
)
def test_the_board_refuses_timing_over_its_safety_limits(rig, bad):
    with pytest.raises(CommandRejected) as refused:
        rig.client.set_timing(bad, "double")
    assert refused.value.result is wire.Result.INVALID
    status = rig.client.status()
    assert status.fault_flags & wire.Fault.TIMING_REJECTED
    assert status.state is wire.State.IDLE  # reported, but not a latched fault

    # The last good timing still stands: arming and starting uses it, not the bad one.
    rig.client.set_timing(rig.single, "single")
    with pytest.raises(CommandRejected):
        rig.client.set_timing(bad, "double")
    rig.client.arm()
    rig.client.start_triggers()
    assert rig.world.run.timing.flash_offsets_us == (20.0,)


def test_safety_limits_at_their_edges():
    def request(**changes):
        values = dict(
            period_us=2050, flash1_us=20, flash2_us=1220, width_us=20, mode=wire.Mode.DOUBLE
        )
        values.update(changes)
        return wire.SetTiming(**values)

    # The same edges as the firmware's host tests (firmware/tests/test_firmware.c).
    assert timing_allowed(request())
    assert timing_allowed(request(width_us=50)) and not timing_allowed(request(width_us=51))
    assert timing_allowed(request(period_us=2050)) and not timing_allowed(request(period_us=2049))
    assert timing_allowed(request(period_us=65535, mode=wire.Mode.SINGLE))
    assert not timing_allowed(request(period_us=65536, mode=wire.Mode.SINGLE))
    assert timing_allowed(request(flash2_us=1280)) and not timing_allowed(request(flash2_us=1281))
    assert timing_allowed(request(flash2_us=61)) and not timing_allowed(request(flash2_us=60))
    assert not timing_allowed(request(flash1_us=19))
    # The setup page's slow single flash, and putting's single flash.
    assert timing_allowed(request(period_us=20000, mode=wire.Mode.SINGLE, flash2_us=0))
    # With the strobe off only the frame period matters.
    assert timing_allowed(request(mode=wire.Mode.OFF, width_us=0, flash1_us=0, flash2_us=0))
    # One flash: the second offset is ignored.
    assert timing_allowed(request(mode=wire.Mode.SINGLE, flash2_us=0))


def test_telemetry_reports_every_frame_once(rig, sim):
    start(rig)
    rig.world.clock.advance(41 * PERIOD_NS)  # 41 triggers have fired
    assert wait_for(lambda: len(rig.records) >= 40)
    assert [r.frame_counter for r in rig.records] == list(range(40))  # batches of 8

    cam = sim.cfg.camera
    for record in rig.records:
        for ticks in (record.cam1_delay_ticks, record.cam2_delay_ticks):
            delay = wire.ticks_to_us(ticks)
            assert (
                cam.exposure_delay_us
                <= delay
                <= cam.exposure_delay_us + cam.exposure_jitter_us + 0.01
            )
        assert 315 <= record.flash1_adc <= 330 and 315 <= record.flash2_adc <= 330
        assert 5.0 < wire.adc_to_amps(record.flash1_adc) < 5.4
    assert len({r.cam1_delay_ticks for r in rig.records}) > 10  # it jitters

    rig.client.stop_triggers()  # what is left over is sent when the train stops
    assert wait_for(lambda: len(rig.records) == 41)
    assert rig.records[-1].frame_counter == 40


def test_a_trigger_a_camera_ignored_shows_in_telemetry(rig):
    start(rig)
    rig.world.miss_trigger(1, at_s=rig.world.run.trigger_ns(5) / 1e9)
    rig.world.clock.advance(17 * PERIOD_NS)
    assert wait_for(lambda: len(rig.records) >= 16)
    missing = [
        (
            r.frame_counter,
            r.cam1_delay_ticks == wire.DELAY_MISSING,
            r.cam2_delay_ticks == wire.DELAY_MISSING,
        )
        for r in rig.records
        if wire.DELAY_MISSING in (r.cam1_delay_ticks, r.cam2_delay_ticks)
    ]
    assert missing == [(5, False, True)]
    status = rig.client.status()
    assert status.fault_flags & wire.Fault.EXPOSURE_MISSING
    assert status.state is wire.State.RUNNING  # reported, not latched


def test_an_overcurrent_trip_latches_until_it_is_cleared(rig):
    start(rig)
    rig.world.trip_strobe(at_s=rig.world.run.trigger_ns(10) / 1e9)
    rig.world.clock.advance(30 * PERIOD_NS)
    status = rig.client.status()
    assert status.state is wire.State.FAULT and status.fault_flags & wire.Fault.STROBE_OVERCURRENT
    assert rig.world.run.running  # the cameras are still triggered; only the strobe is dark
    assert wait_for(lambda: len(rig.records) >= 24)
    assert rig.records[-1].flash1_adc == 0 and rig.records[-1].flash2_adc == 0
    assert wait_for(lambda: any(isinstance(e, wire.FaultEvent) for e in rig.events))
    event = next(e for e in rig.events if isinstance(e, wire.FaultEvent))
    assert event.fault_flags & wire.Fault.STROBE_OVERCURRENT and event.state is wire.State.FAULT

    for command in (rig.client.arm, rig.client.start_triggers):
        with pytest.raises(CommandRejected) as refused:
            command()
        assert refused.value.result is wire.Result.FAULT
    with pytest.raises(CommandRejected):
        rig.client.set_timing(rig.double, "double")

    rig.client.clear_fault()
    status = rig.client.status()
    assert status.state is wire.State.IDLE and status.fault_flags == wire.Fault.NONE
    assert not rig.world.run.running and not rig.world.tripped()
    start(rig)
    assert rig.client.status().state is wire.State.RUNNING


def test_one_flash_reports_no_second_reading(rig):
    start(rig, "single")
    rig.world.clock.advance(9 * PERIOD_NS)
    assert wait_for(lambda: len(rig.records) >= 8)
    assert all(r.flash2_adc == wire.ADC_NONE and r.flash1_adc > 300 for r in rig.records)


def test_a_strobe_summary_comes_once_a_second(rig):
    start(rig)
    frames_per_s = round(1e6 / 2050)
    rig.world.clock.advance((frames_per_s + 9) * PERIOD_NS)
    assert wait_for(lambda: any(isinstance(e, wire.StrobeSummary) for e in rig.events))
    summary = next(e for e in rig.events if isinstance(e, wire.StrobeSummary))
    assert summary.flash1_count == summary.flash2_count == frames_per_s
    assert summary.frame_counter == frames_per_s - 1
    assert summary.flash1_min <= summary.flash1_mean <= summary.flash1_max
    rig.client.status()  # a summary never gets in the way of a command's reply


def test_config_can_be_read_and_set_within_its_limits(rig):
    assert rig.client.get_config(wire.ConfigKey.TRIP_DAC) == 465
    rig.client.set_config(wire.ConfigKey.NOMINAL_ADC, 323)
    assert rig.client.get_config(wire.ConfigKey.NOMINAL_ADC) == 323
    for key, value in (
        (wire.ConfigKey.TRIP_DAC, 4095),  # a trip at 66 A is no protection
        (wire.ConfigKey.BASELINE1_ADC, 300),  # read only
        (99, 1),  # no such key
    ):
        with pytest.raises(CommandRejected) as refused:
            rig.client.set_config(key, value)
        assert refused.value.result is wire.Result.INVALID
    start(rig)
    with pytest.raises(CommandRejected) as refused:
        rig.client.set_config(wire.ConfigKey.NOMINAL_ADC, 300)
    assert refused.value.result is wire.Result.BAD_STATE
    assert rig.client.get_config(wire.ConfigKey.NOMINAL_ADC) == 323  # reading is always allowed


def raw_packet(kind: int, payload: bytes = b"") -> bytes:
    body = bytes([kind]) + payload
    return wire.cobs_encode(body + struct.pack("<H", wire.crc16(body))) + b"\x00"


def decode(data: bytes) -> list:
    return wire.PacketDecoder().feed(data)


def test_the_board_survives_bad_bytes(sim):
    board = SimController(SimWorld(sim, ManualClock()))
    ping = wire.encode(wire.Ping())

    damaged = bytearray(ping)
    damaged[1] ^= 0x40
    assert board.feed(bytes(damaged)) == b"" and board.bad_packets == 1  # no reply to a bad CRC
    assert board.feed(b"\x00\x00\x00") == b""  # empty packets are nothing
    assert board.feed(b"\x09\x01\x02\x00") == b"" and board.bad_packets == 2  # bad COBS

    # A command arriving a byte at a time is answered once, when it is complete.
    replies = b"".join(board.feed(bytes([byte])) for byte in ping)
    assert decode(replies) == [wire.Pong(wire.PROTOCOL_VERSION, 0, 1, 0)]

    # Two commands in one write.
    two = decode(board.feed(ping + wire.encode(wire.GetStatus())))
    assert isinstance(two[0], wire.Pong) and isinstance(two[1], wire.Status)

    # A command type the board does not know, and one that only the board sends.
    assert decode(board.feed(raw_packet(0x55))) == [wire.Ack(cmd=0x55, result=wire.Result.UNKNOWN)]
    assert decode(board.feed(raw_packet(0x81, bytes(4)))) == [
        wire.Ack(cmd=0x81, result=wire.Result.UNKNOWN)
    ]
    # A known command with the wrong amount of payload.
    assert decode(board.feed(raw_packet(wire.SetTiming.TYPE, b"\x01"))) == [
        wire.Ack(cmd=wire.SetTiming.TYPE, result=wire.Result.INVALID)
    ]
    # A mode value outside the enum.
    bad_mode = struct.pack("<IHHHB", 2050, 20, 1220, 20, 9)
    assert decode(board.feed(raw_packet(wire.SetTiming.TYPE, bad_mode))) == [
        wire.Ack(cmd=wire.SetTiming.TYPE, result=wire.Result.INVALID)
    ]
    # A run of bytes with no end marker is thrown away, and the board still answers.
    assert board.feed(b"\x01" * 2000) == b""
    assert isinstance(decode(board.feed(b"\x00" + ping))[0], wire.Pong)


def test_a_board_that_does_not_answer_times_out():
    class Silent:
        def write(self, data):
            return len(data)

        def read(self, size):
            time.sleep(0.005)
            return b""

        def close(self):
            pass

    client = ControllerClient(Silent(), timeout_s=0.1)
    try:
        began = time.monotonic()
        with pytest.raises(ControllerTimeout):
            client.ping()
        assert time.monotonic() - began < 1.0
    finally:
        client.close()


def test_shot_modes_map_to_board_modes():
    assert wire_mode("double") is wire.Mode.DOUBLE
    assert wire_mode("single") is wire.Mode.SINGLE and wire_mode("putt") is wire.Mode.SINGLE
    with pytest.raises(ValueError):
        wire_mode("triple")


def test_the_real_serial_path_works_over_a_socket(sim):
    """pyserial opens socket:// URLs, so this is the code that will talk to the USB port."""
    world = SimWorld(sim, ManualClock())
    port, stop = serve_tcp(SimController(world))
    records: list = []
    link = SerialLink(f"socket://127.0.0.1:{port}")
    client = ControllerClient(link, timeout_s=2.0, on_telemetry=records.extend)
    try:
        assert client.ping().fw_minor == 1
        client.set_timing(sim.cfg.timing.timing("double"), "double")
        client.arm()
        client.start_triggers()
        world.clock.advance(20 * PERIOD_NS)
        assert client.status().frame_counter == 20
        assert wait_for(lambda: len(records) >= 16)
        assert [r.frame_counter for r in records[:16]] == list(range(16))
        client.stop_triggers()
        assert client.packet_errors == 0
    finally:
        client.close()
        link.close()
        stop()
