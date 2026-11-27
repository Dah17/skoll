import os
import json
import typing as t
import collections.abc as c

from attrs import field
from contextlib import asynccontextmanager
from asyncpg import Connection, Pool, Record, UniqueViolationError, create_pool

from skoll.utils import to_json
from skoll.core import AggregateRoot, Conflict, Error, InternalError, Object, Result, is_fail, serialize

from .criteria import Where, quote, where_sql, is_unfiltered


class PostgresDB:
    """
    A connection pool. JSON and JSONB columns are encoded and decoded automatically.

        db = PostgresDB("postgresql://...")       # or the PG_DB_DSN environment variable
        async with db:                            # connect / close
            async with db.transaction() as conn:
                await OrderRepo(conn).save(order)
    """

    dsn: str
    min_size: int
    max_size: int
    pool_options: dict[str, t.Any]

    def __init__(self, dsn: str | None = None, *, min_size: int = 1, max_size: int = 10, **pool_options: t.Any):
        self.dsn = dsn or os.getenv("PG_DB_DSN", "")
        if not self.dsn:
            raise InternalError(internal={"message": "No DSN given and PG_DB_DSN is not set"})

        self.min_size = min_size
        self.max_size = max_size
        self._pool: Pool | None = None
        self.pool_options = pool_options

    @property
    def pool(self) -> Pool:
        if self._pool is None:
            raise InternalError(internal={"message": "PostgresDB is not connected"})
        return self._pool

    async def connect(self) -> None:
        if self._pool is None:
            self._pool = await create_pool(
                dsn=self.dsn, min_size=self.min_size, max_size=self.max_size, init=_init_connection, **self.pool_options
            )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def __aenter__(self) -> t.Self:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    @asynccontextmanager
    async def connection(self) -> c.AsyncGenerator[Connection]:
        async with self.pool.acquire() as conn:
            yield t.cast(Connection, conn)

    @asynccontextmanager
    async def transaction(self) -> c.AsyncGenerator[Connection]:
        """A connection inside a transaction: committed on exit, rolled back if the block raises."""
        async with self.pool.acquire() as conn, conn.transaction():
            yield t.cast(Connection, conn)


async def _init_connection(conn: Connection) -> None:
    for name in ("json", "jsonb"):
        await conn.set_type_codec(name, encoder=to_json, decoder=json.loads, schema="pg_catalog")


class Page[T](Object):
    items: list[T] = field(factory=list)
    next_cursor: str | None = None


class PostgresRepo[T: AggregateRoot[t.Any]]:
    """
    Store aggregates in one table: one column per serialized field, `id` as primary key, and `version`
    for optimistic concurrency. Nested objects and lists of objects go to JSON(B) columns.

        class OrderRepo(PostgresRepo[Order]):
            table = "orders"
            model = Order

        page = await repo.find({"customer_id": cid, "total": Gte(100)}, limit=50)
        count = await repo.count(OpenOrders(customer_id=cid))      # a reusable Criteria

    Every query method takes the same `where`: a column mapping or a `Criteria` (see `skoll.storage.criteria`),
    so one filter serves `find` and `count` alike. `fetch` runs fully custom SQL. Override `to_row` and
    `from_row` when columns and fields differ.
    """

    conn: Connection
    table: t.ClassVar[str]
    model: t.ClassVar[type[t.Any]]

    def __init__(self, conn: Connection, *, table: str | None = None, model: type[T] | None = None) -> None:
        self.conn = conn
        if table is not None:
            self.table = table  # pyright: ignore[reportAttributeAccessIssue]
        if model is not None:
            self.model = model  # pyright: ignore[reportAttributeAccessIssue]
        if not getattr(self, "table", None) or not getattr(self, "model", None):
            raise TypeError(f"{type(self).__name__} needs a table and a model")

    # -- mapping ---------------------------------------------------------------------------------------

    def to_row(self, item: T) -> dict[str, t.Any]:
        return t.cast(dict[str, t.Any], serialize(item))

    def from_row(self, row: c.Mapping[str, t.Any]) -> Result[T]:
        return t.cast(Result[T], self.model.create(dict(row)))

    def _restore(self, row: Record) -> T:
        res = self.from_row(dict(row.items()))
        if is_fail(res):
            raise InternalError(
                detail=f"A row of {self.table} does not match {self.model.__name__}.",
                internal={"table": self.table, "id": row.get("id"), "error": res.err.serialize(visibility="internal")},
            )
        res.value.mark_stored()
        return res.value

    # -- reads -----------------------------------------------------------------------------------------

    async def get(self, id: t.Any) -> T | None:
        return await self.find_one({"id": id})

    async def find_one(self, where: Where | None = None) -> T | None:
        clause, params = where_sql(where)
        return await self.fetch_one(f"SELECT * FROM {quote(self.table)} WHERE {clause} LIMIT 1", *params)

    async def find(
        self, where: Where | None = None, *, limit: int = 100, after: str | None = None, desc: bool = False
    ) -> Page[T]:
        """
        A page of matches ordered by id, continued by passing `next_cursor` back as `after`. Keyset
        pagination: stable and fast at any depth, given sortable ids (ULIDs).
        """
        clause, params = where_sql(where)
        if after is not None:
            params.append(after)
            clause += f" AND id {'<' if desc else '>'} ${len(params)}"
        params.append(limit + 1)
        sql = (
            f"SELECT * FROM {quote(self.table)} WHERE {clause} "
            f"ORDER BY id {'DESC' if desc else 'ASC'} LIMIT ${len(params)}"
        )
        items = await self.fetch(sql, *params)
        has_more = len(items) > limit
        items = items[:limit]
        cursor = str(serialize(items[-1].id)) if has_more and items else None
        return Page(items=items, next_cursor=cursor)

    async def count(self, where: Where | None = None) -> int:
        clause, params = where_sql(where)
        sql = f"SELECT COUNT(*) FROM {quote(self.table)} WHERE {clause}"
        return int(await self._run("fetchval", sql, *params))

    async def exists(self, where: Where | None = None) -> bool:
        clause, params = where_sql(where)
        sql = f"SELECT EXISTS(SELECT 1 FROM {quote(self.table)} WHERE {clause})"
        return bool(await self._run("fetchval", sql, *params))

    async def fetch(self, sql: str, *params: t.Any) -> list[T]:
        """Run a custom query returning rows of this table."""
        rows = t.cast(list[Record], await self._run("fetch", sql, *params))
        return [self._restore(row) for row in rows]

    async def fetch_one(self, sql: str, *params: t.Any) -> T | None:
        row = t.cast(Record | None, await self._run("fetchrow", sql, *params))
        return None if row is None else self._restore(row)

    # -- writes ----------------------------------------------------------------------------------------

    async def save(self, *items: T) -> None:
        """
        Insert new aggregates and update stored ones. An update only applies if the row is still at the
        version the aggregate was loaded with; otherwise `Conflict` is raised and nothing is overwritten.
        """
        for item in items:
            row = self.to_row(item)
            if item.stored_version is None:
                sql, params = insert_sql(self.table, row)
            else:
                sql, params = update_sql(self.table, row, item.stored_version)
            try:
                status = await self.conn.execute(sql, *params)
            except UniqueViolationError as exc:
                raise Conflict(
                    detail="This item already exists.",
                    flags=(),
                    internal={"table": self.table, "id": row.get("id"), "message": str(exc)},
                ) from exc
            except Exception as exc:
                raise InternalError.from_exception(exc, extra={"table": self.table, "id": row.get("id")}) from exc
            if item.stored_version is not None and rows_affected(status) == 0:
                raise Conflict(
                    detail="This item was changed by someone else since it was read.",
                    internal={"table": self.table, "id": row.get("id"), "stored_version": item.stored_version},
                )
            item.mark_stored()

    async def delete(self, id: t.Any) -> bool:
        return await self.delete_where({"id": id}) != 0

    async def delete_where(self, where: Where) -> int:
        """Delete the matching rows and return how many. An empty filter is refused, not read as "all"."""
        clause, params = where_sql(where)
        if is_unfiltered(clause):
            raise InternalError(detail="Refusing to delete without a filter.", internal={"table": self.table})
        status = await self._run("execute", f"DELETE FROM {quote(self.table)} WHERE {clause}", *params)
        return rows_affected(status) or 0

    async def _run(
        self, method: t.Literal["fetch", "fetchrow", "fetchval", "execute"], sql: str, *params: t.Any
    ) -> t.Any:
        try:
            return await getattr(self.conn, method)(sql, *params)
        except Error:
            raise
        except Exception as exc:
            raise InternalError.from_exception(exc, extra={"table": self.table, "sql": sql}) from exc


def insert_sql(table: str, row: dict[str, t.Any]) -> tuple[str, list[t.Any]]:
    columns = ", ".join(quote(k) for k in row)
    placeholders = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    return f"INSERT INTO {quote(table)} ({columns}) VALUES ({placeholders})", list(row.values())


def update_sql(table: str, row: dict[str, t.Any], stored_version: int) -> tuple[str, list[t.Any]]:
    changes = {k: v for k, v in row.items() if k != "id"}
    assignments = ", ".join(f"{quote(k)} = ${i}" for i, k in enumerate(changes, start=3))
    sql = f"UPDATE {quote(table)} SET {assignments} WHERE id = $1 AND version = $2"
    return sql, [row["id"], stored_version, *changes.values()]


def rows_affected(status: t.Any) -> int | None:
    """The row count of an asyncpg command tag ("UPDATE 1", "INSERT 0 1"), or None if unknown."""
    if not isinstance(status, str):
        return None
    tail = status.rsplit(" ", 1)[-1]
    return int(tail) if tail.isdigit() else None


__all__ = ["Page", "PostgresDB", "PostgresRepo"]
