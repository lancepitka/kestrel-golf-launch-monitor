"""Pairing: the unit and the PC prove to each other that they hold the same key."""

import asyncio

import pytest

from kestrel.protocol import pairing


async def _exchange(
    unit_key: str, pc_key: str
) -> tuple[BaseException | None, BaseException | None]:
    """Run both halves over a real socket. Returns what each side raised, if anything."""
    unit_result: asyncio.Future = asyncio.get_running_loop().create_future()

    async def unit(reader, writer):
        try:
            await pairing.challenge(reader, writer, unit_key)
            unit_result.set_result(None)
        except Exception as exc:  # noqa: BLE001 - reported to the test
            unit_result.set_result(exc)
        finally:
            writer.close()

    server = await asyncio.start_server(unit, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    pc_error = None
    try:
        await pairing.answer(reader, writer, pc_key)
    except Exception as exc:  # noqa: BLE001 - reported to the test
        pc_error = exc
    finally:
        writer.close()
    unit_error = await asyncio.wait_for(unit_result, 5)
    server.close()
    return unit_error, pc_error


def test_the_same_key_pairs_however_it_was_typed():
    key = pairing.new_key()
    assert asyncio.run(_exchange(key, key)) == (None, None)
    typed = " " + key.lower().replace("-", " ") + "\n"
    assert asyncio.run(_exchange(key, typed)) == (None, None)


def test_a_different_key_is_refused_by_both_sides():
    unit_error, pc_error = asyncio.run(_exchange(pairing.new_key(), pairing.new_key()))
    assert isinstance(unit_error, pairing.PairingError)
    assert isinstance(pc_error, pairing.PairingError)


def test_an_empty_key_pairs_only_with_an_empty_key():
    assert asyncio.run(_exchange("", "")) == (None, None)
    unit_error, pc_error = asyncio.run(_exchange("", pairing.new_key()))
    assert unit_error is not None and pc_error is not None


def test_the_pc_recognises_something_that_is_not_a_unit():
    async def scenario():
        async def other(reader, writer):
            writer.write(b"SSH-2.0-OpenSSH_9.9\r\n" + b"x" * 40)
            await writer.drain()

        server = await asyncio.start_server(other, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.sockets[0].getsockname()[1]
        )
        try:
            with pytest.raises(pairing.PairingError, match="not a kestrel capture unit"):
                await pairing.answer(reader, writer, "")
        finally:
            writer.close()
            server.close()

    asyncio.run(scenario())


def test_keys_are_readable_and_fresh():
    keys = {pairing.new_key() for _ in range(50)}
    assert len(keys) == 50
    for key in keys:
        groups = key.split("-")
        assert len(groups) == 4 and all(len(g) == 4 for g in groups)
        assert set(key.replace("-", "")) <= set(pairing.ALPHABET)
        assert not set("01ILO") & set(key)
