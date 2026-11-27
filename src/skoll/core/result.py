import typing as t

from attrs import define

from .errors import Error, ValidationFailed

type Result[T] = Ok[T] | Fail
V = t.TypeVar("V", covariant=True)


@define(frozen=True, slots=True)
class Ok(t.Generic[V]):
    value: V


@define(frozen=True, slots=True)
class Fail:
    err: Error


def ok(value: V) -> Result[V]:  # noqa: UP047
    return Ok(value)


def fail(err: Error) -> Result[t.Any]:
    return Fail(err)


def is_ok[T](res: Result[T]) -> t.TypeIs[Ok[T]]:
    return isinstance(res, Ok)


def is_fail[T](res: Result[T]) -> t.TypeIs[Fail]:
    return isinstance(res, Fail)


def unwrap[T](res: Result[T]) -> T:
    """Return the value, or raise the error. Handy at the edges and in tests."""
    if isinstance(res, Fail):
        raise res.err
    return res.value


def _merge(errs: list[Error]) -> Error:
    return errs[0] if len(errs) == 1 else ValidationFailed(errors=tuple(errs))


@t.overload
def combine(results: list[Result[t.Any]]) -> Result[list[t.Any]]: ...
@t.overload
def combine(results: dict[str, Result[t.Any]]) -> Result[dict[str, t.Any]]: ...
def combine(results: list[Result[t.Any]] | dict[str, Result[t.Any]]) -> Result[t.Any]:
    """
    All values when every result is ok. Otherwise the single error as is, or several wrapped in
    `ValidationFailed` so none gets lost.
    """
    items = results.values() if isinstance(results, dict) else results
    errs = [r.err for r in items if isinstance(r, Fail)]
    if errs:
        return fail(_merge(errs))
    if isinstance(results, dict):
        return ok({k: t.cast(Ok[t.Any], r).value for k, r in results.items()})
    return ok([t.cast(Ok[t.Any], r).value for r in results])


__all__ = ["Fail", "Ok", "Result", "combine", "fail", "is_fail", "is_ok", "ok", "unwrap"]
