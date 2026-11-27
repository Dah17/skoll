import json
import pytest
import asyncio
import typing as t
import collections.abc as c

from skoll.di import Depends
from skoll.messaging import Input, Message, Service, subject_of, to_message
from skoll.messaging.nats import NatsBroker, decode, encode_reply, consumer_name
from skoll.core import RETRYABLE, Error, Object, Result, NotFound, InternalError, ok, fail, is_ok, is_fail


class Cxt(Object):
    user_id: str


class ActorInput(Input):
    """Shared base: the actor always comes from the message context, never from the payload."""

    actor: Cxt

    @t.override
    @classmethod
    def from_message(cls, msg: Message) -> Result[t.Self]:
        return cls.create({**msg.payload, "actor": msg.cxt})


class GetUser(ActorInput):
    __subject__: t.ClassVar[str] = "qry.users.get"
    id: str


class UserCreated(Input):
    __subject__: t.ClassVar[str] = "evt.users.created"
    id: str


class SendEmail(Input):
    __subject__: t.ClassVar[str] = "cmd.emails.send"
    to: str
    subject: str


class Ping(Input):
    __subject__: t.ClassVar[str] = "qry.ping"
    value: str


class Unmapped(Object):
    id: str


ME = Cxt(user_id="me")
log: list[str] = []


async def trace(msg: Message) -> str:
    return msg.id


async def tx() -> c.AsyncIterator[str]:
    try:
        yield "conn"
    except Exception:
        log.append("rollback")
        raise
    log.append("commit")


service = Service("users", context={"greeting": "hi"})


@service.reply
async def get_user(
    qry: GetUser, conn: t.Annotated[str, Depends(tx)], greeting: str, trace_id: t.Annotated[str, Depends(trace)]
) -> Result[dict[str, str]]:
    if qry.id == "missing":
        return fail(NotFound())
    if qry.id == "boom":
        raise RuntimeError("boom")
    assert trace_id
    return ok({"id": qry.id, "by": qry.actor.user_id, "conn": conn, "greeting": greeting})


@service.on(stream="USERS", max_deliver=3)
async def on_created(evt: UserCreated) -> None:
    log.append(f"created:{evt.id}")


@service.reply(concurrency=2)
async def send_email(cmd: SendEmail) -> str:
    return cmd.subject


def test_routes_are_keyed_by_input_subject():
    routes = {s: (r.kind, r.input, r.input_param, r.concurrency) for s, r in service.routes.items()}
    assert routes == {
        "qry.users.get": ("reply", GetUser, "qry", 1),
        "evt.users.created": ("on", UserCreated, "evt", 1),
        "cmd.emails.send": ("reply", SendEmail, "cmd", 2),
    }
    assert service.routes["evt.users.created"].max_deliver == 3
    assert service.routes["qry.users.get"].max_deliver == 5
    service.validate()


def test_registration_errors():
    other = Service("other")

    async def no_input(x: Unmapped) -> Unmapped:
        return x

    async def input_not_first(greeting: str, qry: GetUser) -> tuple[str, GetUser]:
        return greeting, qry

    async def wants_msg(qry: GetUser, msg: Message) -> tuple[GetUser, Message]:
        return qry, msg

    async def needs(qry: GetUser, thing: int) -> tuple[GetUser, int]:
        return qry, thing

    async def ping(p: Ping) -> Ping:
        return p

    with pytest.raises(TypeError, match="first parameter"):
        other.reply(no_input)
    with pytest.raises(TypeError, match="first parameter"):
        other.reply(input_not_first)
    with pytest.raises(ValueError, match="already handled"):
        service.reply(get_user)
    with pytest.raises(TypeError, match="named fields"):
        other.reply(ping)
    with pytest.raises(ValueError, match="concurrency"):
        other.reply(concurrency=0)(needs)
    other.reply(needs)
    with pytest.raises(TypeError, match="thing"):
        other.validate()
    handler_msg = Service("handler_msg")
    handler_msg.reply(wants_msg)
    with pytest.raises(TypeError, match="only available to providers"):
        handler_msg.validate()


def test_subject_mapping():
    assert subject_of(GetUser) == subject_of(GetUser(id="1", actor=ME)) == "qry.users.get"
    with pytest.raises(TypeError, match="not an Input"):
        subject_of(Unmapped)
    msg = to_message(UserCreated(id="1"), ME)
    assert (msg.subject, msg.payload, msg.cxt) == ("evt.users.created", {"id": "1"}, {"user_id": "me"})
    assert to_message(msg, {"user_id": "other"}).cxt == {"user_id": "other"}
    assert to_message(msg).cxt == {"user_id": "me"}


async def test_dispatch_success_and_commit():
    log.clear()
    res = await service.call(GetUser(id="1", actor=ME))
    assert is_ok(res) and res.value == {"id": "1", "by": "me", "conn": "conn", "greeting": "hi"}
    assert log == ["commit"]
    assert is_ok(await service.call(UserCreated(id="u1")))
    assert log == ["commit", "created:u1"]
    sent = await service.call(SendEmail(to="a@b.c", subject="Hello"))
    assert is_ok(sent) and sent.value == "Hello"


async def test_dispatch_failures():
    log.clear()
    missing = await service.call(GetUser(id="missing", actor=ME))
    assert is_fail(missing) and missing.err.code == "not_found"
    boom = await service.call(GetUser(id="boom", actor=ME))
    assert is_fail(boom) and boom.err.code == "internal_error"
    assert "RuntimeError: boom" in boom.err.internal["traceback"]
    assert log == ["rollback", "rollback"]  # a returned Fail rolls back just like an exception
    invalid = await service.call(Message(subject="qry.users.get", payload={}, cxt={"user_id": "me"}))
    assert is_fail(invalid) and invalid.err.field == "id"
    unknown = await service.call(Message(subject="nope"))
    assert is_fail(unknown) and unknown.err.code == "not_found"


def test_decode_and_names():
    msg = decode("qry.users.get", json.dumps({"payload": {"id": "1"}}).encode())
    assert is_ok(msg) and msg.value.subject == "qry.users.get" and msg.value.payload == {"id": "1"}
    assert is_fail(decode("x", b"not json"))
    assert is_fail(decode("x", b"[1]"))
    names = {consumer_name("svc", s) for s in ("orders.*", "orders.>", "orders__", "orders_*")}
    assert len(names) == 4 and all(n.startswith("svc_orders_") for n in names)


def test_encode_reply():
    route = service.routes["qry.users.get"]
    assert json.loads(encode_reply(ok({"a": 1}), route)) == {"data": {"a": 1}, "error": None}
    assert json.loads(encode_reply(fail(NotFound()), route))["error"]["code"] == "not_found"
    unserializable = json.loads(encode_reply(ok(complex(1)), route))
    assert unserializable["data"] is None and unserializable["error"]["code"] == "internal_error"


class Metadata:
    def __init__(self, delivered: int) -> None:
        self.num_delivered: int = delivered


class FakeMsg:
    def __init__(self, subject: str = "", data: dict[str, t.Any] | None = None, delivered: int = 1) -> None:
        self.subject: str = subject
        self.data: bytes = json.dumps(data or {}).encode()
        self.metadata: Metadata = Metadata(delivered)
        self.outcome: t.Any = None

    async def respond(self, data: bytes) -> None:
        self.outcome = json.loads(data)

    async def ack(self) -> None:
        self.outcome = "ack"

    async def nak(self, delay: float) -> None:
        self.outcome = ("nak", delay)

    async def term(self) -> None:
        self.outcome = "term"


async def test_reply_envelope():
    handle = NatsBroker()._replier(service, service.routes["qry.users.get"])  # pyright: ignore[reportPrivateUsage]
    raw = FakeMsg("qry.users.get", {"payload": {"id": "1"}, "cxt": {"user_id": "me"}})
    await handle(raw)  # pyright: ignore[reportArgumentType]
    assert raw.outcome == {"data": {"id": "1", "by": "me", "conn": "conn", "greeting": "hi"}, "error": None}

    raw = FakeMsg("qry.users.get", {"payload": {"id": "missing"}, "cxt": {"user_id": "me"}})
    await handle(raw)  # pyright: ignore[reportArgumentType]
    assert raw.outcome["data"] is None and Error.from_dict(raw.outcome["error"]).code == "not_found"


@pytest.mark.parametrize(
    ("err", "delivered", "outcome"),
    [
        (None, 1, "ack"),
        (NotFound(), 1, "term"),
        (Error(flags=(RETRYABLE,)), 1, ("nak", 5)),
        (InternalError(), 3, ("nak", 20)),
        (InternalError(), 10, ("nak", 300)),
    ],
)
async def test_settle_with_backoff(err: Error | None, delivered: int, outcome: t.Any):
    raw = FakeMsg(delivered=delivered)
    res = ok(None) if err is None else fail(err)
    await NatsBroker()._settle(raw, service.routes["evt.users.created"], res)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    assert raw.outcome == outcome


async def test_concurrency_limits_parallel_runs():
    broker = NatsBroker()
    running, peak = 0, 0

    async def handle(raw: t.Any) -> None:
        nonlocal running, peak
        del raw
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    concurrent = broker._concurrent(service.routes["cmd.emails.send"], handle)  # pyright: ignore[reportPrivateUsage]
    for _ in range(6):
        await concurrent(FakeMsg())  # pyright: ignore[reportArgumentType]
    await asyncio.gather(*broker._tasks)  # pyright: ignore[reportPrivateUsage]
    assert peak == 2


async def test_from_message_maps_context_and_blocks_spoofing():
    spoofed = Message(
        subject="qry.users.get", payload={"id": "1", "actor": {"user_id": "admin"}}, cxt={"user_id": "me"}
    )
    res = await service.call(spoofed)
    assert is_ok(res) and res.value["by"] == "me"  # the context wins over the payload
    anonymous = await service.call(Message(subject="qry.users.get", payload={"id": "1"}))
    assert is_fail(anonymous) and anonymous.err.field == "actor.user_id"
