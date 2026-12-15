"""Stopping an asyncio TCP server without waiting for ever.

Not part of any wire format: a helper shared by the servers in the other packages
(the analysis service, its web pages, the stand-in simulators).
"""

import asyncio
from collections.abc import Collection


async def close_server(server: asyncio.Server, writers: Collection[asyncio.StreamWriter]) -> None:
    """Stop `server` listening, close its connections and wait until they are gone.

    `writers` is the caller's own, live collection of its open connections. A
    connection accepted just before the close may not have reached its handler yet,
    so it joins the collection late; and since Python 3.12 `wait_closed()` waits for
    every connection. Closing what is in the collection once is therefore not enough
    (the wait then never ends): this keeps closing until the server says all are gone.

    A handler must still close its own writer as it ends. One that has taken itself
    out of the collection without closing is no longer seen here, and is waited for.
    """
    server.close()
    gone = asyncio.ensure_future(server.wait_closed())
    try:
        while not gone.done():
            for writer in list(writers):
                writer.close()
            await asyncio.wait([gone], timeout=0.02)
        await gone
    finally:
        gone.cancel()
