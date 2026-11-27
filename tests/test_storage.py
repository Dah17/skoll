import pytest
import typing as t

from skoll.storage.kv import NatsKV, key_matches
from skoll.core import Object, InternalError, AggregateRoot
from skoll.storage.postgres import insert_sql, rows_affected, update_sql
from skoll.storage import Lt, Ne, Gte, Not, ILike, quote, where_sql, PostgresRepo


class OrderId(Object):
    value: str


class Order(AggregateRoot[OrderId]):
    total: int


class Big(Object):
    min_total: int

    def to_sql(self, start: int) -> tuple[str, list[t.Any]]:
        return f"total >= ${start} OR vip", [self.min_total]


class Everything(Object):
    def to_sql(self, start: int) -> tuple[str, list[t.Any]]:
        del start  # matches every row, whatever the placeholders
        return " 1 = 1 ", []


def test_quote_and_where():
    assert quote('public.ord"ers') == '"public"."ord""ers"'
    clause, params = where_sql({"a": 1, "b": None, "c": ["x", "y"], "id": OrderId(value="o1")})
    assert clause == '"a" = $1 AND "b" IS NULL AND "c" = ANY($2) AND "id" = $3'
    assert params == [1, ["x", "y"], "o1"]
    assert where_sql({}) == where_sql(None) == ("TRUE", [])


def test_operators():
    clause, params = where_sql(
        {"age": Gte(18), "n": Lt(5), "name": ILike("aw%"), "s": Ne("x"), "d": Not(None), "r": Not(["a", "b"])}, start=3
    )
    assert clause == (
        '"age" >= $3 AND "n" < $4 AND "name" ILIKE $5 AND "s" <> $6 AND NOT ("d" IS NULL) AND NOT ("r" = ANY($7))'
    )
    assert params == [18, 5, "aw%", "x", ["a", "b"]]


def test_criteria():
    assert where_sql(Big(min_total=10), start=2) == ("(total >= $2 OR vip)", [10])


def test_insert_and_update_sql():
    row = {"id": "o1", "version": 1, "total": 5}
    assert insert_sql("orders", row) == (
        'INSERT INTO "orders" ("id", "version", "total") VALUES ($1, $2, $3)',
        ["o1", 1, 5],
    )
    sql, params = update_sql("orders", row, stored_version=0)
    assert sql == 'UPDATE "orders" SET "version" = $3, "total" = $4 WHERE id = $1 AND version = $2'
    assert params == ["o1", 0, 1, 5]
    assert rows_affected("UPDATE 0") == 0 and rows_affected("INSERT 0 1") == 1 and rows_affected(None) is None


def test_repo_config():
    class Repo(PostgresRepo[Order]):
        table: t.ClassVar[str] = "orders"
        model: t.ClassVar[type[t.Any]] = Order

    repo = Repo(conn=None)  # pyright: ignore[reportArgumentType]
    assert repo.to_row(Order(id=OrderId(value="o1"), total=3)) == {"id": "o1", "version": 0, "total": 3}
    assert PostgresRepo(None, table="t", model=Order).table == "t"  # pyright: ignore[reportArgumentType]


def test_key_matches():
    assert key_matches("users.1", "users.*")
    assert key_matches("users.1.profile", "users.>")
    assert not key_matches("users", "users.>")
    assert not key_matches("users.1.profile", "users.*")
    assert key_matches("a", "a") and not key_matches("a.b", "a")


class FakeConn:
    def __init__(self, rows: list[dict[str, t.Any]] | None = None) -> None:
        self.rows: list[dict[str, t.Any]] = rows or []
        self.calls: list[tuple[str, list[t.Any]]] = []

    async def fetch(self, sql: str, *params: t.Any) -> list[t.Any]:
        self.calls.append((sql, list(params)))
        return [FakeRecord(r) for r in self.rows]

    async def fetchval(self, sql: str, *params: t.Any) -> t.Any:
        self.calls.append((sql, list(params)))
        return 7

    async def execute(self, sql: str, *params: t.Any) -> str:
        self.calls.append((sql, list(params)))
        return "DELETE 2"


class FakeRecord(dict[str, t.Any]):
    pass


class OrderRepo(PostgresRepo[Order]):
    table: t.ClassVar[str] = "orders"
    model: t.ClassVar[type[t.Any]] = Order


async def test_repo_queries_share_one_where():
    rows = [{"id": f"o{i}", "version": 0, "total": i} for i in (1, 2, 3)]
    conn = FakeConn(rows)
    repo = OrderRepo(conn)  # pyright: ignore[reportArgumentType]

    page = await repo.find(Big(min_total=1), limit=2, after="o0")
    assert [o.id.value for o in page.items] == ["o1", "o2"] and page.next_cursor == "o2"
    assert all(o.stored_version == 0 for o in page.items)
    assert conn.calls[-1] == (
        'SELECT * FROM "orders" WHERE (total >= $1 OR vip) AND id > $2 ORDER BY id ASC LIMIT $3',
        [1, "o0", 3],
    )

    assert await repo.count(Big(min_total=1)) == 7
    assert conn.calls[-1] == ('SELECT COUNT(*) FROM "orders" WHERE (total >= $1 OR vip)', [1])

    assert await repo.delete_where({"total": Lt(3)}) == 2
    assert conn.calls[-1] == ('DELETE FROM "orders" WHERE "total" < $1', [3])
    with pytest.raises(InternalError):
        await repo.delete_where({})
    with pytest.raises(InternalError):
        await repo.delete_where(Everything())


def test_ne_none_is_not_null():
    assert where_sql({"a": Ne(None), "b": Ne(1)}) == ('"a" IS NOT NULL AND "b" <> $1', [1])


class FakeWatcher:
    def __init__(self, keys: list[str]) -> None:
        self.entries: list[t.Any] = [FakeEntry(k) for k in keys] + [None]
        self.stopped: bool = False

    def __aiter__(self) -> "FakeWatcher":
        return self

    async def __anext__(self) -> t.Any:
        if not self.entries:
            raise StopAsyncIteration
        return self.entries.pop(0)

    async def stop(self) -> None:
        self.stopped = True


class FakeEntry:
    def __init__(self, key: str) -> None:
        self.key: str = key


class FakeBucket:
    def __init__(self, keys: list[str]) -> None:
        self.keys: list[str] = keys
        self.patterns: list[str] = []

    async def watch(self, pattern: str, **_: t.Any) -> FakeWatcher:
        self.patterns.append(pattern)
        return FakeWatcher([k for k in self.keys if key_matches(k, pattern)])


async def test_kv_keys_filter_on_the_server():
    bucket = FakeBucket(["users.1", "users.2", "orders.1"])
    kv = NatsKV(bucket)  # pyright: ignore[reportArgumentType]
    assert await kv.keys("users.*", "users.1") == ["users.1", "users.2"]
    assert bucket.patterns == ["users.*", "users.1"]
    assert sorted(await kv.keys()) == ["orders.1", "users.1", "users.2"]
