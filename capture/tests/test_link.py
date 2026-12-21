"""The unit's end of the link: it listens, and serves only a PC that proves the key."""

import asyncio

import pytest

from kestrel.capture.config import LinkConfig
from kestrel.capture.link import PcLink, check_link
from kestrel.protocol import framing, messages, pairing

KEY = "K7QM-2XRD-9HPA-W4TE"


def run(scenario):
    return asyncio.run(asyncio.wait_for(scenario, 30))


class Unit:
    """A PcLink with nothing behind it but a record of what arrived."""

    def __init__(self, key: str = KEY) -> None:
        self.received: list[messages.Message] = []
        self.connects = 0
        self.link = PcLink(
            LinkConfig(listen="127.0.0.1", port=0, key=key),
            lambda: messages.Hello(software_version="unit", camera_serials=["A", "B"]),
            on_message=self._message,
            on_connect=self._connect,
        )

    async def _message(self, message, payload) -> None:
        self.received.append(message)

    async def _connect(self, hello) -> None:
        self.connects += 1

    async def __aenter__(self) -> "Unit":
        self.task = asyncio.create_task(self.link.run())
        await self.link.listening.wait()
        return self

    async def __aexit__(self, *exc) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def pc(port: int, key: str = KEY):
    """Connect as the PC does: pair, then exchange hellos."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    await pairing.answer(reader, writer, key)
    hello, _ = await framing.read_frame(reader)
    assert isinstance(hello, messages.Hello) and hello.software_version == "unit"
    framing.write_frame(writer, messages.Hello(software_version="pc", camera_serials=[]))
    await writer.drain()
    return reader, writer


async def until(condition) -> None:
    while not condition():
        await asyncio.sleep(0.01)


def test_a_pc_with_the_key_is_served():
    async def scenario():
        async with Unit() as unit:
            reader, writer = await pc(unit.link.port)
            await until(lambda: unit.link.connected)
            assert unit.connects == 1 and unit.link.peer.software_version == "pc"
            framing.write_frame(writer, messages.SetMode(club="7i", mode=""))
            await writer.drain()
            await until(lambda: unit.received)
            assert unit.received[0].club == "7i"
            assert await unit.link.send(messages.Status(ready=True, ball_detected=True))
            status, _ = await framing.read_frame(reader)
            assert isinstance(status, messages.Status)
            writer.close()
            await until(lambda: not unit.link.connected)

    run(scenario())


def test_without_the_key_nothing_gets_past_the_pairing():
    async def scenario():
        async with Unit() as unit:
            # The wrong key.
            with pytest.raises(pairing.PairingError):
                await pc(unit.link.port, key="AAAA-BBBB-CCCC-DDDD")
            # Something that sends a frame straight away, as a PC from before pairing
            # would: closed before any of it is read as a message.
            reader, writer = await asyncio.open_connection("127.0.0.1", unit.link.port)
            framing.write_frame(writer, messages.Hello(software_version="x", camera_serials=[]))
            await writer.drain()
            await asyncio.wait_for(reader.read(), 10)  # until the unit closes it
            writer.close()
            await until(lambda: unit.link.refused == 2)
            assert unit.connects == 0 and not unit.link.connected and unit.received == []

    run(scenario())


def test_a_pc_that_connects_again_takes_over_from_its_old_connection():
    async def scenario():
        async with Unit() as unit:
            _, first = await pc(unit.link.port)
            await until(lambda: unit.connects == 1)
            # The PC restarted without its old connection being closed.
            reader, second = await pc(unit.link.port)
            await until(lambda: unit.connects == 2)
            assert unit.link.connected
            assert await unit.link.send(messages.Status(ready=False, ball_detected=False))
            status, _ = await framing.read_frame(reader)  # it goes to the newer one
            assert isinstance(status, messages.Status)
            first.close()
            second.close()

    run(scenario())


def test_an_empty_key_is_allowed_only_on_this_computer():
    check_link(LinkConfig(listen="127.0.0.1", key=""))
    check_link(LinkConfig(listen="localhost", key=""))
    check_link(LinkConfig(listen="0.0.0.0", key=KEY))
    with pytest.raises(ValueError, match="no pairing key"):
        check_link(LinkConfig(listen="0.0.0.0", key=""))
    with pytest.raises(ValueError, match="no pairing key"):
        check_link(LinkConfig(listen="192.168.1.20", key=" - "))


def test_a_pc_with_the_wrong_key_does_not_flood_the_log(caplog):
    async def scenario():
        async with Unit() as unit:
            for _ in range(3):  # as a misconfigured PC trying again every 2 s would
                with pytest.raises(pairing.PairingError):
                    await pc(unit.link.port, key="AAAA-BBBB-CCCC-DDDD")
            await until(lambda: unit.link.refused == 3)

    with caplog.at_level("WARNING", logger="kestrel.capture.link"):
        run(scenario())
    refusals = [r for r in caplog.records if "refused a connection" in r.getMessage()]
    assert len(refusals) == 1
