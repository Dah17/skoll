import pytest
import typing as t
import collections.abc as c

from skoll.di import Depends, call_with_dependencies

events: list[str] = []


async def resource() -> c.AsyncIterator[str]:
    events.append("open")
    try:
        yield "res"
    except Exception:
        events.append("rollback")
        raise
    events.append("commit")


def counter(res: t.Annotated[str, Depends(resource)]) -> str:
    return res + "+1"


async def test_resolves_context_providers_and_cleans_up():
    events.clear()

    async def fn(name: str, a: t.Annotated[str, Depends(resource)], b: t.Annotated[str, Depends(counter)]):
        return name, a, b

    assert await call_with_dependencies(fn, {"name": "x"}) == ("x", "res", "res+1")
    assert events == ["open", "commit"]  # resource opened once, shared by `a` and `counter`


async def test_check_failure_reaches_generators():
    events.clear()

    async def fn(a: t.Annotated[str, Depends(resource)]) -> str:
        return f"bad {a}"

    def check(value: str) -> None:
        raise RuntimeError(value)

    with pytest.raises(RuntimeError):
        await call_with_dependencies(fn, check=check)
    assert events == ["open", "rollback"]


async def test_missing_parameter():
    async def fn(nope: int) -> int:
        return nope

    with pytest.raises(TypeError, match="nope"):
        await call_with_dependencies(fn)
