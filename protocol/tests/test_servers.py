"""Stopping a server whose newest connection has not reached the handler's list yet."""

import asyncio
import sys

from kestrel.protocol.servers import close_server


def test_a_connection_that_joins_late_does_not_hold_up_the_stop():
    async def scenario():
        writers: set[asyncio.StreamWriter] = set()
        started = asyncio.Event()

        async def serve(reader, writer):
            started.set()
            await asyncio.sleep(0.2)  # stands for a handler that the stop gets ahead of
            writers.add(writer)
            try:
                await reader.read()
            finally:
                writers.discard(writer)
                writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.wait_for(started.wait(), 5)  # accepted, but not in `writers` yet

        await asyncio.wait_for(close_server(server, writers), 5)
        if sys.version_info >= (3, 12):  # before 3.12 a server does not wait for its connections
            assert await asyncio.wait_for(reader.read(), 5) == b""  # and it was closed
        writer.close()

    asyncio.run(scenario())
