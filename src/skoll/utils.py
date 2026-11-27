import re
import json
import inspect
import typing as t
import collections.abc as c

from enum import Enum
from decimal import Decimal
from zoneinfo import ZoneInfo
from ulid import ulid as _ulid
from datetime import UTC, date, datetime

from skoll.constants import MILLIS_PER_SECOND, NON_ALPHA_NUMERIC_REGEX

_MULTI_UNDERSCORE = re.compile(r"_+")
_CAMEL_BOUNDARY_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")


def new_id() -> str:
    """A new lowercase ULID: 26 characters, unique, and sortable by creation time."""
    return _ulid().lower()


def now() -> datetime:
    return datetime.now(UTC)


def to_millis(value: datetime) -> int:
    return int(value.timestamp() * MILLIS_PER_SECOND)


def tz_from(tz_str: str, fallback: ZoneInfo | None = None) -> ZoneInfo | None:
    try:
        return ZoneInfo(tz_str)
    except Exception:
        return fallback


def sanitize_dict(obj: dict[str, t.Any]) -> dict[str, t.Any]:
    new_obj: dict[str, t.Any] = {}
    for k, v in obj.items():
        if isinstance(v, dict):
            new_obj[k] = sanitize_dict(t.cast(dict[str, t.Any], v))
        elif v is not None:
            new_obj[k] = v
    return new_obj


def string_to_snake(value: str) -> str:
    if not value:
        return value
    value = NON_ALPHA_NUMERIC_REGEX.sub("_", value)
    value = _CAMEL_BOUNDARY_1.sub(r"\1_\2", value)
    value = _CAMEL_BOUNDARY_2.sub(r"\1_\2", value)
    value = _MULTI_UNDERSCORE.sub("_", value)
    return value.strip("_").lower()


def string_to_camel(value: str, *, pascal: bool = False) -> str:
    if not value:
        return value
    value = NON_ALPHA_NUMERIC_REGEX.sub("_", value)
    parts = [p for p in value.split("_") if p]
    if not parts:
        return ""
    if pascal:
        return "".join(p.capitalize() for p in parts)
    return parts[0].lower() + "".join(p.capitalize() for p in parts[1:])


def to_snake_case(val: t.Any) -> t.Any:
    if isinstance(val, dict):
        return {string_to_snake(k) if isinstance(k, str) else k: to_snake_case(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [to_snake_case(i) for i in val]
    return val


def to_camel_case(val: t.Any, *, pascal: bool = False) -> t.Any:
    if isinstance(val, dict):
        return {
            string_to_camel(k, pascal=pascal) if isinstance(k, str) else k: to_camel_case(v, pascal=pascal)
            for k, v in val.items()
        }
    if isinstance(val, (list, tuple)):
        return [to_camel_case(i, pascal=pascal) for i in val]
    return val


def json_default(value: t.Any) -> t.Any:
    """
    `json.dumps(default=...)` hook used on every wire and storage boundary.

    Datetimes travel as epoch milliseconds, which is also what the schema accepts back.
    """
    if hasattr(value, "serialize") and callable(value.serialize):
        return value.serialize()
    if isinstance(value, datetime):
        return to_millis(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(t.cast(c.Iterable[t.Any], value))
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def to_json(value: t.Any) -> str:
    return json.dumps(value, default=json_default)


def from_json(value: str | bytes) -> t.Any:
    return json.loads(value)


@t.overload
def safe_call[T](
    func: t.Callable[..., c.Coroutine[t.Any, t.Any, T]], *args: t.Any, default: T, **kwargs: t.Any
) -> c.Coroutine[t.Any, t.Any, T]: ...
@t.overload
def safe_call[T](
    func: t.Callable[..., c.Coroutine[t.Any, t.Any, T]], *args: t.Any, default: None = None, **kwargs: t.Any
) -> c.Coroutine[t.Any, t.Any, T | None]: ...
@t.overload
def safe_call[T](func: t.Callable[..., T], *args: t.Any, default: T, **kwargs: t.Any) -> T: ...
@t.overload
def safe_call[T](func: t.Callable[..., T], *args: t.Any, default: None = None, **kwargs: t.Any) -> T | None: ...
def safe_call(func: t.Callable[..., t.Any], *args: t.Any, default: t.Any = None, **kwargs: t.Any) -> t.Any:
    """
    Call (or await, for coroutine functions) `func`, returning `default` if it raises any `Exception`.

    Only use it where failure is an expected, uninteresting outcome (parsing, coercion): it hides the error.
    """
    if inspect.iscoroutinefunction(func):

        async def _async() -> t.Any:
            try:
                return await func(*args, **kwargs)
            except Exception:
                return default

        return _async()

    try:
        return func(*args, **kwargs)
    except Exception:
        return default


__all__ = [
    "now",
    "new_id",
    "to_json",
    "tz_from",
    "to_millis",
    "safe_call",
    "from_json",
    "json_default",
    "sanitize_dict",
    "to_camel_case",
    "to_snake_case",
    "string_to_camel",
    "string_to_snake",
]
