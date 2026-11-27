import typing as t

from skoll.core import Result

from .message import Input, Message


class Bus(t.Protocol):
    """What application code needs from the messaging layer. `NatsBroker` implements it."""

    async def publish(self, input: Input | Message, *, cxt: t.Any = None) -> None: ...

    async def request(
        self, input: Input | Message, *, cxt: t.Any = None, timeout: float | None = None
    ) -> Result[t.Any]: ...


__all__ = ["Bus"]
