import typing as t
import collections.abc as c

from abc import ABC, ABCMeta
from enum import Enum as BaseEnum
from attrs import NOTHING, Factory, define, evolve, field, fields

from skoll.utils import string_to_snake

from .schema import schema_of
from .errors import Error, InvalidValue, MissingValue
from .result import Result, combine, fail, is_fail, ok


@t.dataclass_transform(eq_default=False, kw_only_default=True, frozen_default=True, field_specifiers=(field, Factory))
class _AttrsMeta(ABCMeta):
    def __new__(mcls, name: str, bases: tuple[type, ...], ns: dict[str, t.Any], **kw: t.Any):
        cls = super().__new__(mcls, name, bases, ns, **kw)
        if "__attrs_attrs__" in ns:
            return cls
        return define(kw_only=True, slots=True, frozen=True, eq=False)(cls)


class Object(ABC, metaclass=_AttrsMeta):
    """
    An immutable, validated object. Subclasses are attrs classes automatically (frozen, slotted, kw-only).

    Two flavours, chosen by the fields:

    - a value object has a single `value` field and is created from the raw value: `Email.create("a@b.c")`;
    - a composite has named fields and is created from a mapping: `Address.create({"city": ..., ...})`.

    Override `prepare` to normalise or validate the raw input before the fields are parsed. Fields declared
    with `field(init=False)` are internal state: not created, not serialized, not compared.

    Change a copy with `update` (validated, returns a `Result`, for outside input) or `evolve` (trusted values,
    no validation).
    """

    @t.override
    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return self._eq_key() == t.cast(t.Self, other)._eq_key()

    @t.override
    def __hash__(self) -> int:
        return hash((type(self).__name__, freeze(self._eq_key())))

    def _eq_key(self) -> t.Any:
        return tuple(getattr(self, f.name) for f in fields(type(self)) if f.eq and f.init)

    @classmethod
    def as_field(cls) -> str:
        return string_to_snake(cls.__name__)

    @classmethod
    def prepare(cls, raw: t.Any) -> Result[t.Any]:
        return ok(raw)

    @classmethod
    def create(cls, raw: t.Any) -> Result[t.Self]:
        if isinstance(raw, cls):
            return ok(raw)
        if raw is None:
            return fail(MissingValue(field=cls.as_field()))

        prepared = cls.prepare(raw)
        if is_fail(prepared):
            return prepared

        schema = schema_of(cls)
        if schema is None:
            return cls._build({"value": prepared.value})

        data = prepared.value
        if isinstance(data, Object):
            data = {k: getattr(data, k, None) for k in schema}
        if not isinstance(data, c.Mapping):
            return fail(InvalidValue(detail=f"Expected an object for {cls.__name__}."))

        mapping = t.cast(c.Mapping[str, t.Any], data)
        res = combine({key: item.create(mapping) for key, item in schema.items()})
        if is_fail(res):
            return res
        return cls._build({k: v for k, v in res.value.items() if v is not NOTHING})

    @classmethod
    def _build(cls, kwargs: dict[str, t.Any]) -> Result[t.Self]:
        try:
            return ok(cls(**kwargs))
        except Error as err:
            return fail(err)
        except (TypeError, ValueError) as exc:
            return fail(InvalidValue(field=cls.as_field(), internal={"message": str(exc)}))

    def serialize(self) -> t.Any:
        data = {f.name: getattr(self, f.name) for f in fields(type(self)) if f.init}
        if schema_of(type(self)) is None and "value" in data:
            return serialize(data["value"])
        return serialize(data)

    def update(self, **changes: t.Any) -> Result[t.Self]:
        """
        A copy with `changes` parsed and validated exactly like `create` input. Use it for outside values;
        `None` clears an optional field, unknown keys are errors.
        """
        names = {f.alias or f.name for f in fields(type(self)) if f.init}
        unknown = sorted(k for k in changes if k not in names)
        if unknown:
            return fail(InvalidValue(field=unknown[0], detail=f"{type(self).__name__} has no field {unknown[0]}."))
        if schema_of(type(self)) is None:
            return type(self).create(changes.get("value", getattr(self, "value", None)))
        current = {f.alias or f.name: getattr(self, f.name) for f in fields(type(self)) if f.init}
        return type(self).create({**current, **changes})

    def evolve(self, *, allow_none: bool = False, **changes: t.Any) -> t.Self:
        """
        A copy with `changes` applied as they are, without validation: for values the code already trusts.
        Unknown keys are ignored and so are `None` values unless `allow_none`, which lets callers pass optional
        inputs straight through.
        """
        allowed = {f.alias or f.name for f in fields(type(self)) if f.init}
        changes = {k: v for k, v in changes.items() if k in allowed and (v is not None or allow_none)}
        return evolve(self, **changes)


class Enum(BaseEnum):
    def serialize(self) -> t.Any:
        return self.value

    @classmethod
    def options(cls) -> list[t.Any]:
        return [option.value for option in cls]

    @classmethod
    def as_field(cls) -> str:
        return string_to_snake(cls.__name__)

    @classmethod
    def create(cls, raw: t.Any) -> Result[t.Self]:
        if isinstance(raw, cls):
            return ok(raw)
        if raw is None:
            return fail(MissingValue(field=cls.as_field()))
        if raw in cls.options():
            return ok(cls(raw))
        options = ", ".join(str(o) for o in cls.options())
        return fail(InvalidValue(field=cls.as_field(), detail=f"Expected one of {options}."))


def freeze(value: t.Any) -> t.Any:
    """A hashable equivalent of `value`: containers become tuples and frozensets, recursively."""
    if isinstance(value, dict):
        return frozenset((k, freeze(v)) for k, v in t.cast(dict[t.Any, t.Any], value).items())
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in t.cast(c.Iterable[t.Any], value))
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(v) for v in t.cast(c.Iterable[t.Any], value))
    return value


def serialize(obj: t.Any) -> t.Any:
    """Recursively turn objects, enums and containers into plain Python data. Datetimes are left as is."""
    if isinstance(obj, (Object, Enum)):
        return obj.serialize()
    if isinstance(obj, BaseEnum):
        return obj.value
    if isinstance(obj, dict):
        return {k: serialize(v) for k, v in t.cast(dict[t.Any, t.Any], obj).items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [serialize(x) for x in t.cast(c.Iterable[t.Any], obj)]
    return obj


__all__ = ["Enum", "Object", "freeze", "serialize"]
