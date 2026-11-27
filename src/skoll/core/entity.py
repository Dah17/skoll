import typing as t

from attrs import field

from .result import Result, is_ok
from .object import Object, freeze


class Entity[Id: Object](Object):
    """An object with an identity: two entities are equal when they have the same type and id."""

    id: Id

    @t.override
    def _eq_key(self) -> t.Any:
        return self.id.serialize()

    @t.override
    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return self._eq_key() == t.cast(t.Self, other)._eq_key()

    @t.override
    def __hash__(self) -> int:
        return hash((type(self).__name__, freeze(self._eq_key())))


class AggregateRoot[Id: Object](Entity[Id]):
    """
    An entity saved as a whole, guarded by optimistic concurrency.

    `version` moves one step on every `update` or `evolve` and is stored with the aggregate. `stored_version` is the
    version storage last agreed on: `None` until the aggregate is saved or loaded, then the version the
    stored copy still carries. A repository inserts when it is `None` and otherwise updates only if the
    stored copy is still at `stored_version`, so a concurrent write is detected instead of overwritten.
    It is internal state: never created from input, serialized or compared.
    """

    version: int = 0
    stored_version: int | None = field(default=None, init=False, eq=False, repr=False)

    @property
    def is_new(self) -> bool:
        return self.stored_version is None

    def mark_stored(self) -> None:
        """Called by repositories once storage holds exactly this state."""
        object.__setattr__(self, "stored_version", self.version)

    @t.override
    def update(self, **changes: t.Any) -> Result[t.Self]:
        changes.setdefault("version", self.version + 1)
        res = super().update(**changes)
        if is_ok(res):
            object.__setattr__(res.value, "stored_version", self.stored_version)
        return res

    @t.override
    def evolve(self, *, allow_none: bool = False, **changes: t.Any) -> t.Self:
        changes.setdefault("version", self.version + 1)
        evolved = super().evolve(allow_none=allow_none, **changes)
        object.__setattr__(evolved, "stored_version", self.stored_version)
        return evolved


__all__ = ["AggregateRoot", "Entity"]
