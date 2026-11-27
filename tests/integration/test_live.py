"""
End-to-end tests against real servers (see compose.yaml). Skipped unless SKOLL_NATS_URL and SKOLL_PG_DSN are set.
"""

import os
import pytest
import asyncio
import typing as t

from nats.js.api import StreamConfig

from skoll import Gte, Input, Service, NatsBroker, PostgresDB, PostgresRepo
from skoll.core import Object, Conflict, NotFound, InternalError, AggregateRoot, ok, fail, is_ok, unwrap, is_fail

NATS_URL = os.getenv("SKOLL_NATS_URL")
PG_DSN = os.getenv("SKOLL_PG_DSN")

pytestmark = pytest.mark.skipif(not (NATS_URL and PG_DSN), reason="SKOLL_NATS_URL and SKOLL_PG_DSN are not set")


class OrderId(Object):
    value: str


class Order(AggregateRoot[OrderId]):
    total: int
    tags: list[str]


class OrderRepo(PostgresRepo[Order]):
    table: t.ClassVar[str] = "skoll_test_orders"
    model: t.ClassVar[type[t.Any]] = Order


class GetOrder(Input):
    __subject__: t.ClassVar[str] = "skoll.test.qry.order"
    id: str


class OrderPlaced(Input):
    __subject__: t.ClassVar[str] = "skoll.test.evt.placed"
    id: str
    fail_with: str | None = None


async def test_postgres_repository():
    async with PostgresDB(PG_DSN) as db, db.connection() as conn:
        await conn.execute("DROP TABLE IF EXISTS skoll_test_orders")
        await conn.execute(
            "CREATE TABLE skoll_test_orders (id text PRIMARY KEY, version int NOT NULL, total int, tags jsonb)"
        )
        repo = OrderRepo(conn)
        orders = [Order(id=OrderId(value=f"o{i}"), total=i * 10, tags=["a"]) for i in range(1, 6)]
        await repo.save(*orders)

        stored = await repo.get(OrderId(value="o1"))
        assert stored is not None and stored.tags == ["a"] and stored.stored_version == 0

        page = await repo.find({"total": Gte(20)}, limit=2)
        assert [o.id.value for o in page.items] == ["o2", "o3"] and page.next_cursor == "o3"
        rest = await repo.find({"total": Gte(20)}, limit=2, after=page.next_cursor)
        assert [o.id.value for o in rest.items] == ["o4", "o5"] and rest.next_cursor is None
        assert await repo.count({"total": Gte(20)}) == 4

        changed = unwrap(stored.update(total=99))
        await repo.save(changed)
        with pytest.raises(Conflict):
            await repo.save(unwrap(stored.update(total=1)))  # still at version 0: someone else won
        with pytest.raises(Conflict):
            await repo.save(Order(id=OrderId(value="o2"), total=1, tags=[]))  # already exists

        assert await repo.delete_where({"total": Gte(40)}) == 3
        await conn.execute("DROP TABLE skoll_test_orders")


async def test_nats_request_reply_streams_and_kv():
    attempts: list[str] = []
    service = Service("skoll_test")

    @service.reply
    async def get_order(qry: GetOrder) -> dict[str, str]:
        if qry.id == "missing":
            raise NotFound()
        return {"id": qry.id}

    @service.on(stream="SKOLL_TEST", max_deliver=3)
    async def on_placed(evt: OrderPlaced) -> t.Any:
        attempts.append(evt.id)
        if evt.fail_with == "retry":
            return fail(InternalError())
        if evt.fail_with == "drop":
            return fail(NotFound())
        return ok(None)

    broker = NatsBroker(servers=[t.cast(str, NATS_URL)], nak_delay=0.05)
    async with broker:
        try:
            await broker.js.delete_stream("SKOLL_TEST")
        except Exception:
            pass
        await broker.js.add_stream(StreamConfig(name="SKOLL_TEST", subjects=["skoll.test.evt.>"]))
        await broker.serve(service)

        found = await broker.request(GetOrder(id="o1"))
        assert is_ok(found) and found.value == {"id": "o1"}
        missing = await broker.request(GetOrder(id="missing"))
        assert is_fail(missing) and missing.err.code == "not_found"

        await broker.publish(OrderPlaced(id="ok"), confirm=True)
        await broker.publish(OrderPlaced(id="retry", fail_with="retry"), confirm=True)
        await broker.publish(OrderPlaced(id="drop", fail_with="drop"), confirm=True)
        await asyncio.sleep(1.5)
        assert attempts.count("ok") == 1
        assert attempts.count("retry") == 3  # redelivered up to max_deliver
        assert attempts.count("drop") == 1  # terminated at once

        kv = await broker.kv("skoll_test")
        await kv.put("users.1", {"name": "a"})
        await kv.put("users.2", {"name": "b"})
        await kv.put("orders.1", {"total": 1})
        assert sorted(await kv.keys("users.*")) == ["users.1", "users.2"]
        assert await kv.get("users.1") == {"name": "a"}
        await kv.delete("users.1")
        assert await kv.get("users.1") is None
        await broker.js.delete_key_value("skoll_test")
        await broker.js.delete_stream("SKOLL_TEST")
