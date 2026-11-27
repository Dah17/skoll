"""
Turn raw data (decoded JSON, a database row, ...) into typed values, driven by the field annotations of an
attrs class. Used by `Object.create`; rarely needed directly.
"""

import enum
import attrs
import functools
import typing as t
import collections.abc as c

from types import UnionType
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from .result import Result, combine, fail, is_ok, ok
from .errors import Error, InvalidValue, MissingValue

_TRUE = frozenset({"true", "1", "yes"})
_FALSE = frozenset({"false", "0", "no"})


@attrs.define(kw_only=True, slots=True, frozen=True)
class SchemaItem:
    key: str
    tp: t.Any
    default: t.Any = attrs.NOTHING

    def create(self, data: c.Mapping[str, t.Any]) -> Result[t.Any]:
        raw = data.get(self.key)
        if raw is None:
            # An explicit None clears an optional field; only an absent key falls back to the default.
            if self.key in data and _accepts_none(self.tp):
                return ok(None)
            if self.default is not attrs.NOTHING:
                if not isinstance(self.default, attrs.Factory):  # pyright: ignore[reportArgumentType]
                    return ok(self.default)
                # A factory that takes `self` can only run inside `__init__`: leave the key out.
                return ok(attrs.NOTHING if self.default.takes_self else self.default.factory())
            if _accepts_none(self.tp):
                return ok(None)
            return fail(MissingValue(field=self.key))
        return parse(raw, self.tp, self.key)


def parse(raw: t.Any, tp: t.Any, path: str) -> Result[t.Any]:
    """Parse `raw` as `tp`, reporting errors under `path`."""
    if tp is t.Any or tp is object or isinstance(tp, t.TypeVar):
        # An unbound generic has nothing to check against. Bind it (`class X(Base[Concrete])`) to validate.
        return ok(raw)

    origin = t.get_origin(tp)
    args = t.get_args(tp)

    if origin is t.Annotated:
        return parse(raw, args[0], path)
    if origin is t.Literal:
        return ok(raw) if raw in args else fail(InvalidValue(field=path, detail=f"Expected one of {list(args)}."))
    if _is_union(origin):
        return _parse_union(raw, args, path)
    if origin in (list, set, frozenset) or tp in (list, set, frozenset):
        return _parse_sequence(raw, origin or tp, args[0] if args else t.Any, path)
    if origin is tuple or tp is tuple:
        return _parse_tuple(raw, args, path)
    if origin is dict or tp is dict:
        return _parse_dict(raw, args, path)

    create = getattr(tp, "create", None)
    if callable(create):
        res = t.cast(Result[t.Any], create(raw))
        if is_ok(res):
            return res
        # A value object reports under its own name: replace it. A composite reports relative paths: prefix them.
        return fail(res.err.at(path) if schema_of(tp) is not None else res.err.with_field(path))

    if isinstance(tp, type):
        return _parse_scalar(raw, tp, path)
    return ok(raw)


def _parse_union(raw: t.Any, args: tuple[t.Any, ...], path: str) -> Result[t.Any]:
    candidates = [a for a in args if a is not type(None)]
    errors: list[Error] = []
    for candidate in candidates:
        res = parse(raw, candidate, path)
        if is_ok(res):
            return res
        errors.append(res.err)
    if len(errors) == 1:
        return fail(errors[0])
    expected = " | ".join(_type_name(c) for c in candidates)
    return fail(InvalidValue(field=path, detail=f"Expected {expected}."))


def _parse_sequence(raw: t.Any, kind: type, item_tp: t.Any, path: str) -> Result[t.Any]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return fail(InvalidValue(field=path, detail="Expected a list."))
    items = list(t.cast(c.Iterable[t.Any], raw))
    res = combine([parse(item, item_tp, f"{path}[{idx}]") for idx, item in enumerate(items)])
    return res if not is_ok(res) else ok(kind(res.value))


def _parse_tuple(raw: t.Any, args: tuple[t.Any, ...], path: str) -> Result[t.Any]:
    if not isinstance(raw, (list, tuple)):
        return fail(InvalidValue(field=path, detail="Expected a list."))
    items = list(t.cast(c.Iterable[t.Any], raw))
    if not args or (len(args) == 2 and args[1] is Ellipsis):
        item_tp = args[0] if args else t.Any
        types = [item_tp] * len(items)
    else:
        if len(args) != len(items):
            return fail(InvalidValue(field=path, detail=f"Expected exactly {len(args)} items."))
        types = list(args)
    res = combine([parse(item, tp, f"{path}[{idx}]") for idx, (item, tp) in enumerate(zip(items, types))])
    return res if not is_ok(res) else ok(tuple(res.value))


def _parse_dict(raw: t.Any, args: tuple[t.Any, ...], path: str) -> Result[t.Any]:
    if not isinstance(raw, dict):
        return fail(InvalidValue(field=path, detail="Expected an object."))
    key_tp = args[0] if args else t.Any
    value_tp = args[1] if len(args) > 1 else t.Any
    keys: list[Result[t.Any]] = []
    values: list[Result[t.Any]] = []
    for k, v in t.cast(dict[t.Any, t.Any], raw).items():
        keys.append(parse(k, key_tp, f"{path}.{k}"))
        values.append(parse(v, value_tp, f"{path}.{k}"))
    res = combine([combine(keys), combine(values)])
    if not is_ok(res):
        return res
    parsed_keys, parsed_values = res.value
    return ok(dict(zip(parsed_keys, parsed_values)))


def _parse_scalar(raw: t.Any, tp: type, path: str) -> Result[t.Any]:
    value = _coerce(raw, tp)
    if value is not None:
        return ok(value)
    return fail(InvalidValue(field=path, detail=f"Expected {_type_name(tp)}."))


def _coerce(raw: t.Any, tp: type) -> t.Any:
    """The value as `tp`, or None when it cannot be one. Lossless conversions only."""
    if tp is bool:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in _TRUE | _FALSE:
            return raw.strip().lower() in _TRUE
        return None
    if isinstance(raw, bool) and tp in (int, float, Decimal, str):
        return None  # bool is an int subclass, never let it pass as a number or text
    if tp is int:
        if isinstance(raw, int):
            return raw
        if isinstance(raw, float) and raw.is_integer():
            return int(raw)
        if isinstance(raw, str):
            try:
                return int(raw.strip())
            except ValueError:
                return None
        return None
    if tp is float:
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str):
            try:
                return float(raw.strip())
            except ValueError:
                return None
        return None
    if tp is Decimal:
        try:
            return Decimal(str(raw)) if isinstance(raw, (int, float, str, Decimal)) else None
        except InvalidOperation:
            return None
    if tp is str:
        return str(raw) if isinstance(raw, (str, int, float)) else None
    if tp is datetime:
        return _to_datetime(raw)
    if tp is date:
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        try:
            return date.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            return None
    if issubclass(tp, enum.Enum):
        try:
            return tp(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, tp) else None


def _to_datetime(raw: t.Any) -> datetime | None:
    """A timezone-aware datetime, from a datetime, an ISO-8601 string or epoch milliseconds."""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            return datetime.fromtimestamp(raw / 1000, tz=UTC)
        except OverflowError, OSError, ValueError:
            return None
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return _to_datetime(int(raw)) if raw.strip().isdigit() else None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _is_union(origin: t.Any) -> bool:
    return origin is UnionType or origin is t.Union  # pyright: ignore[reportDeprecated]


def _accepts_none(tp: t.Any) -> bool:
    return tp is t.Any or (_is_union(t.get_origin(tp)) and type(None) in t.get_args(tp))


def _type_params_map(cls: type[t.Any]) -> dict[t.Any, t.Any]:
    mapping: dict[t.Any, t.Any] = {}
    for klass in cls.__mro__:
        for base in getattr(klass, "__orig_bases__", ()):
            origin = t.get_origin(base)
            if origin is None:
                continue
            params = getattr(origin, "__type_params__", None) or getattr(origin, "__parameters__", ())
            for param, arg in zip(params, t.get_args(base), strict=False):
                mapping.setdefault(param, mapping.get(arg, arg))
    return mapping


def _substitute(tp: t.Any, mapping: dict[t.Any, t.Any]) -> t.Any:
    if isinstance(tp, t.TypeVar):
        return mapping.get(tp, tp)
    args = t.get_args(tp)
    origin = t.get_origin(tp)
    if origin is None or not args:
        return tp
    new_args = tuple(_substitute(arg, mapping) for arg in args)
    if new_args == args:
        return tp
    if _is_union(origin):
        return functools.reduce(lambda a, b: a | b, new_args)
    if origin is t.Annotated:
        return t.Annotated[new_args[0], *args[1:]]
    return origin[new_args]


def _type_name(tp: t.Any) -> str:
    args = t.get_args(tp)
    origin = t.get_origin(tp)
    if _is_union(origin):
        return " | ".join(_type_name(a) for a in args)
    if origin is not None:
        return f"{getattr(origin, '__name__', str(origin))}[{', '.join(_type_name(a) for a in args)}]"
    if tp is type(None):
        return "None"
    return getattr(tp, "__name__", str(tp))


@functools.cache
def schema_of(cls: type[t.Any]) -> dict[str, SchemaItem] | None:
    """
    The fields `create` fills, keyed by their `__init__` name, or None for a value object: a class
    whose only field is `value`, created straight from the raw value instead of from a mapping.

    Fields declared with `init=False` are internal state and are not part of the schema.
    """
    if not attrs.has(cls):
        return None
    fields = [f for f in attrs.fields(cls) if f.init]
    if len(fields) == 1 and fields[0].name == "value":
        return None
    try:
        hints = t.get_type_hints(cls, include_extras=True)
    except NameError as exc:
        # Without the real types nothing would be validated, so refuse rather than accept anything.
        raise TypeError(f"Cannot resolve the annotations of {cls.__qualname__}: {exc}") from exc
    params = _type_params_map(cls)
    schema: dict[str, SchemaItem] = {}
    for f in fields:
        key = f.alias or f.name
        tp = _substitute(hints.get(f.name, f.type if f.type is not None else t.Any), params)
        schema[key] = SchemaItem(key=key, tp=tp, default=f.default)
    return schema


__all__ = ["SchemaItem", "parse", "schema_of"]
