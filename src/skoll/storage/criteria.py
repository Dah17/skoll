"""
Filters for repository queries. A `Where` is either

- a mapping of column to value, all ANDed together. A value matches by equality, `None` matches NULL, a
  list/tuple/set matches any of its items, and an operator (`Gte(18)`, `ILike("aw%")`, `Not(None)`...)
  matches as it says:

      {"org_id": org_id, "age": Gte(18), "deleted_at": None, "role": ["admin", "owner"]}

- or a `Criteria`: any object rendering its own SQL condition, for anything a mapping cannot say (OR,
  JSON or array predicates, sub-queries...). Name and reuse them:

      class ActiveInOrg(Object):
          org_id: str

          def to_sql(self, start: int) -> tuple[str, list[Any]]:
              return f"org_id = ${start} AND deleted_at IS NULL", [self.org_id]

  `start` is the number of the first placeholder the condition may use (`$start`, `$start + 1`...): the
  repository adds its own (cursor, limit) after them.
"""

import typing as t
import collections.abc as c

from attrs import define

from skoll.core import serialize


@t.runtime_checkable
class Criteria(t.Protocol):
    def to_sql(self, start: int) -> tuple[str, list[t.Any]]: ...


type Where = c.Mapping[str, t.Any] | Criteria


@define(frozen=True, slots=True)
class Operator:
    """A condition on one column. Subclasses set the SQL operator; `value` is serialized and bound."""

    value: t.Any

    op: t.ClassVar[str] = "="

    def to_sql(self, column: str, start: int) -> tuple[str, list[t.Any]]:
        return f"{column} {self.op} ${start}", [serialize(self.value)]


class Ne(Operator):
    """Not equal. `Ne(None)` is NOT NULL (`<> NULL` would match nothing)."""

    op: t.ClassVar[str] = "<>"

    @t.override
    def to_sql(self, column: str, start: int) -> tuple[str, list[t.Any]]:
        if serialize(self.value) is None:
            return f"{column} IS NOT NULL", []
        return super().to_sql(column, start)


class Gt(Operator):
    op: t.ClassVar[str] = ">"


class Gte(Operator):
    op: t.ClassVar[str] = ">="


class Lt(Operator):
    op: t.ClassVar[str] = "<"


class Lte(Operator):
    op: t.ClassVar[str] = "<="


class Like(Operator):
    op: t.ClassVar[str] = "LIKE"


class ILike(Operator):
    op: t.ClassVar[str] = "ILIKE"


class Not(Operator):
    """The negation of any column value: `Not(None)` is NOT NULL, `Not(["a", "b"])` none of them..."""

    @t.override
    def to_sql(self, column: str, start: int) -> tuple[str, list[t.Any]]:
        clause, params = column_sql(column, self.value, start)
        return f"NOT ({clause})", params


def quote(identifier: str) -> str:
    """Quote a (possibly schema-qualified) identifier, so names never inject SQL."""
    return ".".join('"' + part.replace('"', '""') + '"' for part in identifier.split("."))


def column_sql(column: str, value: t.Any, start: int) -> tuple[str, list[t.Any]]:
    """The condition for one mapping entry. `column` is already quoted."""
    if isinstance(value, Operator):
        return value.to_sql(column, start)
    value = serialize(value)
    if value is None:
        return f"{column} IS NULL", []
    if isinstance(value, list):
        return f"{column} = ANY(${start})", [value]
    return f"{column} = ${start}", [value]


def is_unfiltered(clause: str) -> bool:
    """Whether a rendered condition obviously matches every row."""
    return clause.replace("(", "").replace(")", "").replace(" ", "").upper() in {"", "TRUE", "1=1"}


def where_sql(where: Where | None, start: int = 1) -> tuple[str, list[t.Any]]:
    """Render `where` as a SQL condition (`TRUE` when empty) and its parameters, numbered from `start`."""
    if where is None:
        return "TRUE", []
    if isinstance(where, Criteria):
        clause, params = where.to_sql(start)
        return f"({clause})", list(params)
    conditions: list[str] = []
    params: list[t.Any] = []
    for column, value in where.items():
        clause, values = column_sql(quote(column), value, start + len(params))
        conditions.append(clause)
        params.extend(values)
    return (" AND ".join(conditions) or "TRUE"), params


__all__ = [
    "Lt",
    "Gt",
    "Ne",
    "Not",
    "Lte",
    "Gte",
    "Like",
    "ILike",
    "Where",
    "quote",
    "Criteria",
    "Operator",
    "where_sql",
    "is_unfiltered",
]
