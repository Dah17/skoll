"""
A small async dependency resolver, FastAPI style:

    async def get_repo(db: PostgresDB) -> AsyncIterator[OrderRepo]:
        async with db.transaction() as conn:
            yield OrderRepo(conn)

    async def handler(payload: CreateOrder, repo: Annotated[OrderRepo, Depends(get_repo)]) -> ...

A parameter is filled, in order, from the `context` mapping (matched by name), from its `Depends`
provider, or from its default. Providers may be sync or async functions, generators or async generators
(cleaned up once the call returns, in reverse order) and may themselves take dependencies. Each provider
runs at most once per call.
"""

import inspect
import functools
import typing as t
import collections.abc as c

from attrs import define
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager

type Context = c.Mapping[str, t.Any]


@define(frozen=True, slots=True)
class Depends:
    call: t.Callable[..., t.Any]


@define(frozen=True, slots=True)
class Param:
    name: str
    annotation: t.Any
    default: t.Any
    provider: t.Callable[..., t.Any] | None

    @property
    def required(self) -> bool:
        return self.default is inspect.Parameter.empty


@functools.cache
def params_of(fn: t.Callable[..., t.Any]) -> tuple[Param, ...]:
    """The parameters of `fn` with resolved annotations (forward references included). Cached."""
    target = inspect.unwrap(fn)
    try:
        hints = t.get_type_hints(target, include_extras=True)
    except NameError as exc:
        raise TypeError(f"Cannot resolve the annotations of {getattr(target, '__qualname__', target)}: {exc}") from exc
    params: list[Param] = []
    for p in inspect.signature(target).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        annotation = hints.get(p.name, p.annotation)
        params.append(Param(name=p.name, annotation=annotation, default=p.default, provider=_provider(annotation)))
    return tuple(params)


def _provider(annotation: t.Any) -> t.Callable[..., t.Any] | None:
    if t.get_origin(annotation) is not t.Annotated:
        return None
    return next((m.call for m in t.get_args(annotation)[1:] if isinstance(m, Depends)), None)


def unannotated(annotation: t.Any) -> t.Any:
    """`Annotated[X, ...]` -> `X`."""
    return t.get_args(annotation)[0] if t.get_origin(annotation) is t.Annotated else annotation


async def call_with_dependencies[T](
    fn: t.Callable[..., c.Awaitable[T]] | t.Callable[..., T],
    context: Context | None = None,
    check: t.Callable[[T], None] | None = None,
) -> T:
    """
    Resolve the parameters of `fn`, call it (awaiting if needed), then close the dependencies.

    `check` runs on the result while dependencies are still open: raising there makes generator providers
    see the failure (a transaction rolls back) exactly as if `fn` had raised.
    """
    async with AsyncExitStack() as stack:
        kwargs = await _kwargs(fn, context or {}, {}, stack)
        result = fn(**kwargs)
        result = t.cast(T, await result if inspect.isawaitable(result) else result)
        if check is not None:
            check(result)
        return result


async def _kwargs(
    fn: t.Callable[..., t.Any], context: Context, cache: dict[t.Any, t.Any], stack: AsyncExitStack
) -> dict[str, t.Any]:
    kwargs: dict[str, t.Any] = {}
    for param in params_of(fn):
        if param.name in context:
            kwargs[param.name] = context[param.name]
        elif param.provider is not None:
            kwargs[param.name] = await _resolve(param.provider, context, cache, stack)
        elif not param.required:
            kwargs[param.name] = param.default
        else:
            raise TypeError(f"Cannot resolve parameter {param.name!r} of {getattr(fn, '__qualname__', fn)!r}")
    return kwargs


async def _resolve(
    provider: t.Callable[..., t.Any], context: Context, cache: dict[t.Any, t.Any], stack: AsyncExitStack
) -> t.Any:
    if provider in cache:
        return cache[provider]
    kwargs = await _kwargs(provider, context, cache, stack)
    if inspect.isasyncgenfunction(provider):
        value = await stack.enter_async_context(asynccontextmanager(provider)(**kwargs))
    elif inspect.isgeneratorfunction(provider):
        value = stack.enter_context(contextmanager(provider)(**kwargs))
    else:
        value = provider(**kwargs)
        if inspect.isawaitable(value):
            value = await value
    cache[provider] = value
    return value


__all__ = ["Depends", "call_with_dependencies", "params_of", "unannotated"]
