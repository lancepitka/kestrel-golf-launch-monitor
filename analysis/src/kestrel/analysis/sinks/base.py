"""Shot sink: where the analysis service sends each solved shot.

A sink owns the connection to one golf simulator. It converts a ShotResult (room-frame
vectors, SI units) into that simulator's units and sign conventions, reports the
ready state, and passes back the club the player selected.
"""

import abc
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from kestrel.protocol.result import ShotResult


class SinkError(RuntimeError):
    """The shot could not be delivered."""


@dataclass(frozen=True)
class ClubSelection:
    name: str
    id: str
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


class ShotSink(abc.ABC):
    name: str = "sink"

    def __init__(self) -> None:
        self.on_club: Callable[[ClubSelection], None] | None = None

    @abc.abstractmethod
    async def start(self) -> None:
        """Begin connecting. Returns at once; the sink reconnects on its own."""

    @abc.abstractmethod
    async def stop(self) -> None: ...

    @abc.abstractmethod
    async def wait_connected(self, timeout: float | None = None) -> bool: ...

    @abc.abstractmethod
    async def set_ready(self, ready: bool) -> None:
        """Tell the simulator whether the launch monitor is ready for a shot."""

    @abc.abstractmethod
    async def send_shot(self, result: ShotResult) -> None:
        """Deliver one shot. Raises SinkError if the simulator is not connected."""
