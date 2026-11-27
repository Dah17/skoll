import re
import asyncio
import hashlib
import logging
import typing as t

from ssl import SSLContext
from nats.aio.msg import Msg
from attrs import field, define
from nats.aio.client import Client
from nats.js import JetStreamContext
from collections.abc import Awaitable
from nats.js.api import ConsumerConfig
from nats.js.errors import NotFoundError
from nats.aio.subscription import Subscription
from nats.errors import NoRespondersError, TimeoutError as NatsTimeoutError

from skoll.storage.kv import NatsKV
from skoll.utils import to_json, from_json
from skoll.core import Unavailable, InternalError, ValidationFailed
from skoll.core import RETRYABLE, ok, fail, is_ok, Error, Result, is_fail

from .service import Route, Service
from .message import Input, Message, to_message

logger = logging.getLogger("skoll.nats")


@define(kw_only=True, slots=True)
class NatsBroker:
    """
    The NATS side of skoll: publish, request, serve services and open KV buckets.

        async with NatsBroker(servers=["nats://localhost:4222"]) as broker:
            await broker.serve(users)
            await broker.publish(UserCreated(id="..."))
            res = await broker.request(GetUser(id="..."))

    Each route of a service is one subscription on its subject, in a queue group named after the
    service so instances share the load. `on` routes with a `stream` are durable JetStream consumers.
    """

    nak_delay: float = 5
    max_nak_delay: float = 300
    creds: str | None = None
    request_timeout: float = 30
    tls: SSLContext | None = None
    connect_options: dict[str, t.Any] = field(factory=dict)
    servers: list[str] = field(factory=lambda: ["nats://127.0.0.1:4222"])

    _nc: Client = field(init=False, factory=Client)
    _kv: dict[str, NatsKV] = field(init=False, factory=dict)
    _js: JetStreamContext | None = field(init=False, default=None)
    _subscriptions: list[Subscription] = field(init=False, factory=list)
    _tasks: set[asyncio.Task[None]] = field(init=False, factory=set)

    @property
    def nc(self) -> Client:
        return self._nc

    @property
    def js(self) -> JetStreamContext:
        if self._js is None:
            raise InternalError(internal={"message": "NatsBroker is not connected"})
        return self._js

    async def connect(self) -> None:
        if self._nc.is_connected or self._nc.is_reconnecting:
            return
        options: dict[str, t.Any] = {"servers": self.servers, "max_reconnect_attempts": -1}
        if self.creds is not None:
            options["user_credentials"] = self.creds
        if self.tls is not None:
            options["tls"] = self.tls
        await self._nc.connect(**{**options, **self.connect_options})
        self._js = self._nc.jetstream()

    async def close(self) -> None:
        """Stop taking messages, let the ones in flight finish (replies and acks included), then disconnect."""
        if self._nc.is_connected:
            for sub in self._subscriptions:
                await sub.drain()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._subscriptions.clear()
        self._kv.clear()
        if self._nc.is_connected:
            await self._nc.drain()

    async def __aenter__(self) -> t.Self:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    # -- client side -----------------------------------------------------------------------------------

    async def publish(self, input: Input | Message, *, cxt: t.Any = None, confirm: bool = False) -> None:
        """
        Publish an input object on its subject (or a raw `Message`). With `confirm`, wait for a JetStream
        stream to acknowledge storing it (raises when no stream captures the subject).
        """
        msg = to_message(input, cxt)
        data = to_json(msg.serialize()).encode()
        if confirm:
            await self.js.publish(msg.subject, data)
        else:
            await self._nc.publish(msg.subject, data)

    async def request(
        self, input: Input | Message, *, cxt: t.Any = None, timeout: float | None = None
    ) -> Result[t.Any]:
        """Send an input object to the service that replies on its subject. Its error comes back as a `Fail`."""
        msg = to_message(input, cxt)
        try:
            reply = await self._nc.request(
                msg.subject, to_json(msg.serialize()).encode(), timeout=timeout or self.request_timeout
            )
            body = from_json(reply.data)
        except NoRespondersError:
            return fail(Unavailable(detail=f"Nothing replies on {msg.subject}.", internal={"subject": msg.subject}))
        except TimeoutError, NatsTimeoutError:
            return fail(Unavailable(detail=f"{msg.subject} did not reply in time.", internal={"subject": msg.subject}))
        except Exception as exc:
            return fail(InternalError.from_exception(exc, extra={"subject": msg.subject}))
        if not isinstance(body, dict):
            return fail(InternalError(internal={"message": "Malformed reply", "subject": msg.subject}))
        envelope = t.cast(dict[str, t.Any], body)
        if envelope.get("error"):
            return fail(Error.from_dict(t.cast(dict[str, t.Any], envelope["error"])))
        return ok(envelope.get("data"))

    async def kv(self, bucket: str, *, ttl: float | None = None, history: int = 1) -> NatsKV:
        """The KV bucket `bucket`, created with `ttl` (seconds) and `history` if it does not exist yet."""
        if bucket not in self._kv:
            self._kv[bucket] = await NatsKV.open(self.js, bucket, ttl=ttl, history=history)
        return self._kv[bucket]

    # -- server side -----------------------------------------------------------------------------------

    async def serve(self, *services: Service) -> None:
        if not self._nc.is_connected:
            raise InternalError(internal={"message": "Connect the broker before serving"})
        for service in services:
            service.validate()
        for service in services:
            for route in service.routes.values():
                self._subscriptions.append(await self._subscribe(service, route))
            logger.info("Serving %s (%d routes)", service.name, len(service.routes))

    async def _subscribe(self, service: Service, route: Route) -> Subscription:
        if route.kind == "reply":
            replier = self._concurrent(route, self._replier(service, route))
            return await self._nc.subscribe(route.subject, queue=service.name, cb=replier)

        listener = self._concurrent(route, self._listener(service, route))
        if route.stream is None:
            return await self._nc.subscribe(route.subject, queue="" if route.broadcast else service.name, cb=listener)

        # Broadcast listeners get an ephemeral consumer each; the others share one durable consumer.
        durable = None if route.broadcast else consumer_name(service.name, route.subject)
        config = ConsumerConfig(max_deliver=route.max_deliver)
        if durable is not None:
            await self._sync_consumer(route, durable)
        return await self.js.subscribe(
            route.subject,
            cb=listener,
            config=config,
            queue=durable,
            durable=durable,
            manual_ack=True,
            stream=route.stream,
        )

    def _concurrent(
        self, route: Route, handle: t.Callable[[Msg], Awaitable[None]]
    ) -> t.Callable[[Msg], Awaitable[None]]:
        """
        nats-py runs a subscription's callbacks one at a time. With `concurrency` > 1, each message runs in its
        own task instead, at most `concurrency` at once: the callback waits for a free slot, which keeps the
        backpressure on the subscription.
        """
        if route.concurrency <= 1:
            return handle
        slots = asyncio.Semaphore(route.concurrency)

        async def run(raw: Msg) -> None:
            try:
                await handle(raw)
            finally:
                slots.release()

        async def spawn(raw: Msg) -> None:
            await slots.acquire()
            task = asyncio.create_task(run(raw))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        return spawn

    def _replier(self, service: Service, route: Route) -> t.Callable[[Msg], Awaitable[None]]:
        async def handle(raw: Msg) -> None:
            try:
                result = await self._run(service, route, raw)
                await raw.respond(encode_reply(result, route))
            except Exception:
                logger.exception("Unhandled error replying on %s (%s)", raw.subject, route.name)

        return handle

    def _listener(self, service: Service, route: Route) -> t.Callable[[Msg], Awaitable[None]]:
        async def handle(raw: Msg) -> None:
            try:
                result = await self._run(service, route, raw)
                if route.stream is not None:
                    await self._settle(raw, route, result)
            except Exception:
                logger.exception("Unhandled error in listener %s (%s)", route.name, raw.subject)

        return handle

    async def _run(self, service: Service, route: Route, raw: Msg) -> Result[t.Any]:
        parsed = decode(raw.subject, raw.data)
        result = parsed if is_fail(parsed) else await service.dispatch(route, parsed.value)
        if is_fail(result) and isinstance(result.err, InternalError):
            log_internal(route, raw.subject, result.err)
        return result

    async def _settle(self, raw: Msg, route: Route, result: Result[t.Any]) -> None:
        if is_ok(result):
            await raw.ack()
        elif RETRYABLE in result.err.flags:
            await raw.nak(delay=self.retry_delay(raw))
        else:
            logger.error("Dropping message on %s for %s: %s", raw.subject, route.name, result.err.serialize())
            await raw.term()

    def retry_delay(self, raw: Msg) -> float:
        """`nak_delay`, doubled on every redelivery, up to `max_nak_delay`."""
        try:
            delivered = raw.metadata.num_delivered
        except Exception:
            delivered = 1
        return min(self.nak_delay * 2 ** max(delivered - 1, 0), self.max_nak_delay)

    async def _sync_consumer(self, route: Route, durable: str) -> None:
        """`js.subscribe` only applies its config when it creates the consumer: update an existing one."""
        if route.stream is None:
            return
        try:
            info = await self.js.consumer_info(route.stream, durable)
        except NotFoundError:
            return
        if info.config.max_deliver != route.max_deliver:
            await self.js.add_consumer(route.stream, config=info.config.evolve(max_deliver=route.max_deliver))


def decode(subject: str, data: bytes) -> Result[Message]:
    """Parse a message body. The subject defaults to the NATS subject it arrived on."""
    try:
        raw = from_json(data) if data else {}
    except ValueError as exc:
        return fail(ValidationFailed(detail="The message is not valid JSON.", internal={"message": str(exc)}))
    if not isinstance(raw, dict):
        return fail(ValidationFailed(detail="The message must be a JSON object."))
    body = t.cast(dict[str, t.Any], raw)
    body.setdefault("subject", subject)
    return Message.create(body)


def encode_reply(result: Result[t.Any], route: Route) -> bytes:
    """The reply envelope. A value that cannot be encoded still gets an answer: an internal error."""
    if is_fail(result):
        return to_json({"data": None, "error": result.err.serialize()}).encode()
    try:
        return to_json({"data": result.value, "error": None}).encode()
    except (TypeError, ValueError) as exc:
        err = InternalError.from_exception(exc, extra={"route": route.name, "reason": "reply not serializable"})
        log_internal(route, route.subject, err)
        return to_json({"data": None, "error": err.serialize()}).encode()


def log_internal(route: Route, subject: str, err: Error) -> None:
    logger.error("%s failed on %s: %s", route.name, subject, err.serialize(visibility="internal"))


def consumer_name(service: str, subject: str) -> str:
    """A readable durable name, unique per subject: wildcards and dots would otherwise collide."""
    digest = hashlib.sha1(subject.encode(), usedforsecurity=False).hexdigest()[:8]
    return f"{service}_{re.sub(r'[^A-Za-z0-9_-]', '_', subject)}_{digest}"


__all__ = ["NatsBroker"]
