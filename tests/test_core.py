import types
import pickle
import pytest
import typing as t

from attrs import field
from datetime import UTC, datetime

from skoll.core import (
    AggregateRoot,
    RETRYABLE,
    Entity,
    Enum,
    Error,
    InvalidValue,
    NotFound,
    Object,
    Unavailable,
    ValidationFailed,
    combine,
    fail,
    is_fail,
    ok,
    unwrap,
)


class Email(Object):
    value: str

    @t.override
    @classmethod
    def prepare(cls, raw: t.Any):
        value = str(raw).strip().lower()
        return ok(value) if "@" in value else fail(InvalidValue(field=cls.as_field(), detail="Not an email."))


class Color(Enum):
    RED = "red"


class Address(Object):
    city: str
    zip: int
    tags: list[str] = field(factory=list)


class UserId(Object):
    value: str


class User(AggregateRoot[UserId]):
    email: Email
    address: Address
    color: Color | None = None
    active: bool = True
    born: datetime | None = None


RAW = {"id": "u1", "email": " A@B.co ", "address": {"city": "Bamako", "zip": "12"}}


def test_create_parses_nested_values():
    user = unwrap(User.create({**RAW, "active": "false", "born": 0}))
    assert user.email == Email(value="a@b.co")
    assert user.address.zip == 12
    assert user.active is False
    assert user.born == datetime(1970, 1, 1, tzinfo=UTC)


def test_errors_are_collected_with_paths():
    res = User.create({"id": "u1", "email": "nope", "address": {"zip": 1.5, "tags": ["a", True]}, "color": "blue"})
    assert is_fail(res)
    fields = {e.field: e.code for e in res.err.errors}
    assert fields["email"] == "invalid_value"
    assert fields["color"] == "invalid_value"
    address = next(e for e in res.err.errors if e.field == "address")
    assert {e.field for e in address.errors} == {"address.city", "address.zip", "address.tags[1]"}


def test_bool_strings_and_lossy_numbers():
    class Flags(Object):
        on: bool
        n: int

    assert unwrap(Flags.create({"on": "False", "n": 2.0})) == Flags(on=False, n=2)
    assert is_fail(Flags.create({"on": "maybe", "n": 1}))
    assert is_fail(Flags.create({"on": True, "n": 1.5}))
    assert is_fail(Flags.create({"on": True, "n": True}))


def test_composite_requires_mapping():
    res = Address.create("Bamako")
    assert is_fail(res) and res.err.code == "invalid_value"


def test_serialize_round_trip():
    user = unwrap(User.create(RAW))
    data = user.serialize()
    assert data["email"] == "a@b.co" and data["address"] == {"city": "Bamako", "zip": 12, "tags": []}
    assert "stored_version" not in data
    assert unwrap(User.create(data)) == user


def test_entity_equality_is_identity():
    class Thing(Entity[UserId]):
        name: str

    one, two = UserId(value="1"), UserId(value="2")
    assert Thing(id=one, name="a") == Thing(id=UserId(value="1"), name="b")
    assert Thing(id=one, name="a") != Thing(id=two, name="a")
    assert Thing(id=one, name="a") != None  # noqa: E711
    assert hash(Thing(id=one, name="a")) == hash(Thing(id=one, name="b"))


def test_aggregate_versioning():
    user = unwrap(User.create(RAW))
    assert user.is_new and user.version == 0
    user.mark_stored()
    changed = user.evolve(active=False).evolve(color=Color.RED)
    assert changed.version == 2 and changed.stored_version == 0
    assert changed.evolve(color=None).color is Color.RED  # None is ignored unless allow_none
    assert changed.evolve(color=None, allow_none=True).color is None


def test_combine():
    assert unwrap(combine([ok(1), ok(2)])) == [1, 2]
    single = combine({"a": ok(1), "b": fail(NotFound())})
    assert is_fail(single) and isinstance(single.err, NotFound)
    many = combine([fail(NotFound()), fail(InvalidValue())])
    assert is_fail(many) and isinstance(many.err, ValidationFailed) and len(many.err.errors) == 2


def test_error_wire_format():
    err = InvalidValue(field="email", internal={"secret": 1}, errors=(NotFound(),))
    public = err.serialize()
    assert "internal" not in public and "flags" not in public
    assert err.serialize(visibility="internal")["internal"] == {"secret": 1}
    back = Error.from_dict(public)
    assert (back.code, back.field, back.errors[0].code) == ("invalid_value", "email", "not_found")
    remote = Error.from_dict(Unavailable().serialize())
    assert type(remote) is Error and RETRYABLE in remote.flags
    assert Unavailable().serialize()["flags"] == ["RETRYABLE"]
    assert RETRYABLE not in NotFound().flags


def test_objects_with_containers_are_hashable():
    address = Address(city="x", zip=1, tags=["a"])
    assert hash(address) == hash(Address(city="x", zip=1, tags=["a"]))
    assert len({address, Address(city="x", zip=1, tags=["a"])}) == 1


def test_unresolvable_annotations_raise():
    class Outer(Object):
        inner: "Missing"  # noqa: F821  # pyright: ignore[reportUndefinedVariable]

    with pytest.raises(TypeError, match="Cannot resolve"):
        Outer.create({"inner": 1})


def test_explicit_none_clears_optional_field():
    class Opt(Object):
        c: int | None = 5

    assert unwrap(Opt.create({})).c == 5
    assert unwrap(Opt.create({"c": None})).c is None


def test_update_validates_and_versions():
    user = unwrap(User.create(RAW))
    user.mark_stored()
    updated = unwrap(user.update(email="NEW@b.co", color="red"))
    assert updated.email == Email(value="new@b.co") and updated.color is Color.RED
    assert (updated.version, updated.stored_version) == (1, 0)
    assert is_fail(user.update(email="nope"))
    assert is_fail(user.update(unknown=1))
    assert unwrap(Email(value="a@b.co").update(value="C@D.E")) == Email(value="c@d.e")


def test_errors_pickle():
    err = InvalidValue(field="x", errors=(NotFound(),), internal={"a": 1})
    back = pickle.loads(pickle.dumps(err))
    assert type(back) is InvalidValue and (back.field, back.internal, back.errors[0].code) == (
        "x",
        {"a": 1},
        "not_found",
    )


def test_star_import_exports_no_modules():
    namespace: dict[str, t.Any] = {}
    exec("from skoll import *", namespace)
    assert not [k for k, v in namespace.items() if isinstance(v, types.ModuleType)]
    assert "Object" in namespace and "NatsBroker" in namespace
