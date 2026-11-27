import attrs
import typing as t

type Visibility = t.Literal["internal", "public"]


# Flag: the same operation may succeed if tried again (a listener message is redelivered, not dropped).
RETRYABLE = "RETRYABLE"


@t.dataclass_transform(
    eq_default=False, kw_only_default=True, frozen_default=True, field_specifiers=(attrs.field, attrs.Factory)
)
class _ErrorMeta(type):
    def __new__(mcs, name: str, bases: tuple[type, ...], ns: dict[str, t.Any], **kw: t.Any):
        cls = super().__new__(mcs, name, bases, ns)
        if "__attrs_attrs__" in ns:
            return cls
        return attrs.define(kw_only=True, slots=True, frozen=True)(cls)


class Error(Exception, metaclass=_ErrorMeta):
    """
    Base of every skoll error. Subclass it and override `code`, `detail` and `flags` as defaults:

        class OrderClosed(Error):
            code: str = "order_closed"
            detail: str = "This order can no longer be changed."

    `flags` are plain strings telling callers how to treat the error (`RETRYABLE in err.flags`). Being data
    rather than class behaviour, they survive the wire: an error rebuilt by `from_dict`, as a base `Error`,
    is handled like the original. `internal` carries debug data, only serialized with
    `visibility="internal"`. Errors know nothing about transports: mapping codes to HTTP statuses, for
    instance, is the job of the edge that speaks HTTP.
    """

    field: str | None = None
    code: str = "error"
    detail: str = "Something went wrong."
    flags: tuple[str, ...] = ()
    errors: tuple[Error, ...] = attrs.field(factory=tuple, converter=tuple)
    internal: dict[str, t.Any] = attrs.field(factory=dict, eq=False, repr=False)

    def __attrs_post_init__(self) -> None:
        object.__setattr__(self, "args", (self.detail,))

    @t.override
    def __reduce__(self) -> tuple[t.Any, ...]:
        # Exceptions pickle through `args`, which a keyword-only constructor cannot take back.
        return (_rebuild, (type(self), {f.name: getattr(self, f.name) for f in attrs.fields(type(self)) if f.init}))

    def at(self, path: str) -> t.Self:
        """
        Locate this error under `path`. A bare error takes `path` as its field; one that already
        has a field gets prefixed (`address` + `city` -> `address.city`). Nested errors follow.
        """
        field = path if self.field is None else f"{path}.{self.field}"
        return attrs.evolve(self, field=field, errors=tuple(e.at(path) for e in self.errors))

    def with_field(self, field: str) -> t.Self:
        return attrs.evolve(self, field=field)

    @t.override
    def __str__(self) -> str:
        return f"[{self.code}] {self.detail}"

    def serialize(self, *, visibility: Visibility = "public") -> dict[str, t.Any]:
        data: dict[str, t.Any] = {"code": self.code, "detail": self.detail}
        if self.flags:
            data["flags"] = list(self.flags)
        if self.field is not None:
            data["field"] = self.field
        if self.errors:
            data["errors"] = [e.serialize(visibility=visibility) for e in self.errors]
        if visibility == "internal" and self.internal:
            data["internal"] = self.internal
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, t.Any]) -> Error:
        """Rebuild an error received over the wire. The class is lost; code and flags are kept."""
        return Error(
            field=raw.get("field"),
            code=str(raw.get("code", Error.code)),
            detail=str(raw.get("detail", Error.detail)),
            flags=tuple(str(v) for v in raw.get("flags") or ()),
            internal=raw.get("internal") or {},
            errors=tuple(
                Error.from_dict(t.cast(dict[str, t.Any], e)) for e in raw.get("errors") or () if isinstance(e, dict)
            ),
        )


def _rebuild(cls: type[Error], kwargs: dict[str, t.Any]) -> Error:
    return cls(**kwargs)


class MissingValue(Error):
    code: str = "missing_value"
    detail: str = "This value or field is required."


class InvalidValue(Error):
    code: str = "invalid_value"
    detail: str = "This value or field is invalid."


class ValidationFailed(Error):
    code: str = "validation_failed"
    detail: str = "Some values are missing or invalid, see errors for details."


class Unauthenticated(Error):
    code: str = "unauthenticated"
    detail: str = "Authentication is required."


class Forbidden(Error):
    code: str = "forbidden"
    detail: str = "You are not allowed to perform this action."


class NotFound(Error):
    code: str = "not_found"
    detail: str = "The requested resource was not found."


class Conflict(Error):
    code: str = "conflict"
    detail: str = "The resource was changed or already exists."
    flags: tuple[str, ...] = (RETRYABLE,)


class RateLimited(Error):
    code: str = "rate_limited"
    detail: str = "Too many requests, try again later."
    flags: tuple[str, ...] = (RETRYABLE,)


class InternalError(Error):
    code: str = "internal_error"
    detail: str = "An unexpected error occurred."
    flags: tuple[str, ...] = (RETRYABLE,)

    @classmethod
    def from_exception(cls, exc: BaseException, extra: dict[str, t.Any] | None = None) -> t.Self:
        return cls(internal={"error": type(exc).__name__, "message": str(exc), **(extra or {})})


class Unavailable(Error):
    code: str = "unavailable"
    detail: str = "The service is temporarily unavailable."
    flags: tuple[str, ...] = (RETRYABLE,)


__all__ = [
    "RETRYABLE",
    "Conflict",
    "Error",
    "Forbidden",
    "InternalError",
    "InvalidValue",
    "MissingValue",
    "NotFound",
    "RateLimited",
    "Unauthenticated",
    "Unavailable",
    "ValidationFailed",
]
