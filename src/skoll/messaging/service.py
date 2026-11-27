import traceback
import typing as t
import collections.abc as c

from attrs import define

from skoll.di import params_of, unannotated, call_with_dependencies
from skoll.core import Ok, Fail, Error, Result, ok, fail, is_fail, NotFound, InternalError

from .message import Input, Message, subject_of, to_message

type Kind = t.Literal["reply", "on"]
type Callback = t.Callable[..., c.Awaitable[t.Any]]

# Deliveries of a stream message before it is given up, unless the route says otherwise (-1: unlimited).
DEFAULT_MAX_DELIVER = 5


@define(frozen=True, slots=True, kw_only=True)
class Route:
    """A callback bound to the subject of its input class."""

    kind: Kind
    fn: Callback
    subject: str
    input_param: str
    input: type[Input]
    concurrency: int = 1
    broadcast: bool = False
    stream: str | None = None
    max_deliver: int = DEFAULT_MAX_DELIVER

    @property
    def name(self) -> str:
        return getattr(self.fn, "__qualname__", repr(self.fn))


class Service:
    """
    A named group of callbacks, dispatched on the type of their input parameter. Each input class maps
    to a subject (`__subject__: ClassVar[str]`), so registering a callback is enough to route messages to it:

        service = Service("users", context={"db": db})

        @service.reply
        async def get_user(qry: GetUser, repo: Annotated[UserRepo, Depends(users)]) -> User: ...

        @service.on(stream="ORDERS", max_deliver=10, concurrency=4)
        async def on_order(evt: OrderCreated) -> None: ...

    - `reply` answers requests: the return value (or error) goes back to the caller.
    - `on` reacts to published messages. Nothing goes back; on a JetStream `stream` a failure is redelivered,
      with a growing delay, if its error is flagged `RETRYABLE` and dropped otherwise, at most `max_deliver`
      times (5 by default, -1 for unlimited).

    Both are load balanced across the instances of the service, unless `on(broadcast=True)`, and handle
    `concurrency` messages at a time per instance (1 by default: in order).

    The first parameter is the input: an `Input` subclass, built from the message by its `from_message`
    (payload, and context if the input maps it). The other parameters come from `context`, by name, or
    from `Annotated[..., Depends(provider)]`; providers may also ask for the raw `msg: Message`.
    A callback may return a value or a `Result`, or raise an `Error`;
    a failure rolls back generator dependencies (transactions).
    """

    def __init__(self, name: str, *, context: dict[str, t.Any] | None = None) -> None:
        self.name: str = name
        self.routes: dict[str, Route] = {}
        self.context: dict[str, t.Any] = context or {}

    @t.overload
    def reply[F: Callback](self, fn: F, /) -> F: ...
    @t.overload
    def reply[F: Callback](self, /, *, concurrency: int = 1) -> t.Callable[[F], F]: ...
    def reply(self, fn: Callback | None = None, /, *, concurrency: int = 1) -> t.Any:
        def decorator(fn: Callback) -> Callback:
            self._add(fn, kind="reply", concurrency=concurrency)
            return fn

        return decorator if fn is None else decorator(fn)

    @t.overload
    def on[F: Callback](self, fn: F, /) -> F: ...
    @t.overload
    def on[F: Callback](
        self,
        /,
        *,
        concurrency: int = 1,
        broadcast: bool = False,
        stream: str | None = None,
        max_deliver: int = DEFAULT_MAX_DELIVER,
    ) -> t.Callable[[F], F]: ...
    def on(
        self,
        fn: Callback | None = None,
        /,
        *,
        concurrency: int = 1,
        broadcast: bool = False,
        stream: str | None = None,
        max_deliver: int = DEFAULT_MAX_DELIVER,
    ) -> t.Any:
        def decorator(fn: Callback) -> Callback:
            options = {"stream": stream, "broadcast": broadcast, "max_deliver": max_deliver}
            self._add(fn, kind="on", concurrency=concurrency, **options)
            return fn

        return decorator if fn is None else decorator(fn)

    def _add(self, fn: Callback, *, kind: Kind, concurrency: int, **options: t.Any) -> None:
        if concurrency < 1:
            raise ValueError(f"{self.name}: concurrency must be at least 1")
        name, input = input_param(fn)
        subject = subject_of(input)
        if subject in self.routes:
            raise ValueError(
                f"{self.name}: {subject} ({input.__name__}) is already handled by {self.routes[subject].name}"
            )
        route = Route(
            kind=kind, fn=fn, subject=subject, input=input, input_param=name, concurrency=concurrency, **options
        )
        self.routes[subject] = route

    def validate(self) -> None:
        """Fail fast, before serving, when a callback has a parameter nothing can provide."""
        for route in self.routes.values():
            for param in params_of(route.fn):
                if param.name == route.input_param or param.name in self.context:
                    continue
                if param.provider is None and param.required:
                    raise TypeError(
                        f"{self.name}: parameter {param.name!r} of {route.name} cannot be provided,"
                        + " add it to the service context or annotate it with Depends(...)"
                        + (" (the raw message is only available to providers)" if param.name == "msg" else "")
                    )

    async def dispatch(self, route: Route, msg: Message, input: Input | None = None) -> Result[t.Any]:
        """
        Run `route` for `msg`, with `input` when it is already built (else from `from_message`). Never raises:
        every failure comes back as a `Fail`. An unexpected exception becomes an `InternalError` whose
        `internal` data carries the traceback; logging it is the caller's job.
        """
        try:
            if input is None:
                parsed = route.input.from_message(msg)
                if is_fail(parsed):
                    return parsed
                input = parsed.value
            context: dict[str, t.Any] = {**self.context, "msg": msg, route.input_param: input}
            result = await call_with_dependencies(route.fn, context, check=_raise_on_fail)
            return t.cast(Result[t.Any], result) if isinstance(result, (Ok, Fail)) else ok(result)
        except _Failed as failed:
            return failed.result
        except Error as err:
            return fail(err)
        except Exception as exc:
            extra = {"subject": msg.subject, "route": route.name, "traceback": traceback.format_exc()}
            return fail(InternalError.from_exception(exc, extra=extra))

    async def call(self, input: Input | Message, *, cxt: t.Any = None) -> Result[t.Any]:
        """
        Dispatch in process, without a broker. Meant for tests. A ready-made `Input` goes straight to the
        callback; a `Message` goes through `from_message`, like one received from the broker.
        """
        msg = to_message(input, cxt)
        route = self.routes.get(msg.subject)
        if route is None:
            return fail(NotFound(detail=f"{self.name} does not handle {msg.subject}."))
        return await self.dispatch(route, msg, input if isinstance(input, Input) else None)


def input_param(fn: Callback) -> tuple[str, type[Input]]:
    """The name and class of the input: the first parameter, annotated with an `Input` subclass."""
    params = params_of(fn)
    tp = unannotated(params[0].annotation) if params else None
    if not (isinstance(tp, type) and issubclass(tp, Input)):
        raise TypeError(f"The first parameter of {getattr(fn, '__qualname__', fn)} must be annotated with an Input")
    return params[0].name, tp


@define(slots=True)
class _Failed(Exception):
    result: Result[t.Any]


def _raise_on_fail(result: t.Any) -> None:
    if isinstance(result, Fail):
        raise _Failed(result)


__all__ = ["DEFAULT_MAX_DELIVER", "Route", "Service"]
