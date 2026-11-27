import typing as t

from attrs import field

from skoll.core import Object, Result
from skoll.core.schema import schema_of
from skoll.utils import now, new_id, to_millis


class Message(Object):
    """
    The envelope that travels between services: a subject, the raw payload, the raw context (caller
    identity, locale, tracing...), an id and a creation time in epoch milliseconds.
    """

    subject: str
    id: str = field(factory=new_id)
    cxt: dict[str, t.Any] = field(factory=dict)
    payload: dict[str, t.Any] = field(factory=dict)
    created_at: int = field(factory=lambda: to_millis(now()))


class Input(Object):
    """
    What a service callback receives: the base of every message input. A subclass maps itself to a subject
    with `__subject__` (so that `subject` stays free as a field name) and has named fields, since its
    payload travels as a JSON object:

        class GetUser(Input):
            __subject__: ClassVar[str] = "qry.users.get"
            id: str

    `from_message` builds the input from the whole message. By default it validates the payload; override
    it to also take values from the message context (caller identity, tenant, locale...), so the callback
    gets everything it needs in one validated object. Write context values *after* the payload so a client
    cannot supply them itself, and put such a mapping in a shared base input to write it once:

        class ActorInput(Input):
            actor: Actor

            @classmethod
            def from_message(cls, msg: Message) -> Result[Self]:
                return cls.create({**msg.payload, "actor": msg.cxt.get("actor")})
    """

    __subject__: t.ClassVar[str]

    @classmethod
    def from_message(cls, msg: Message) -> Result[t.Self]:
        return cls.create(msg.payload)


def subject_of(input: type[t.Any] | Object) -> str:
    """The subject an `Input` class (or instance) is mapped to."""
    cls = input if isinstance(input, type) else type(input)
    if not issubclass(cls, Input):
        raise TypeError(f"{cls.__name__} is not an Input: subclass skoll.Input to use it as a message input")
    subject = getattr(cls, "__subject__", None)
    if not isinstance(subject, str) or not subject:
        raise TypeError(f"{cls.__name__} has no subject: declare `__subject__: ClassVar[str] = '...'` on it")
    if schema_of(cls) is None:
        raise TypeError(f"{cls.__name__} must have named fields to be a message input")
    return subject


def to_message(input: Input | Message, cxt: t.Any = None) -> Message:
    """Wrap an input object in a message for its subject. A message passes through, `cxt` replacing its own."""
    raw_cxt: dict[str, t.Any] | None = None
    if cxt is not None:
        raw_cxt = t.cast(dict[str, t.Any], cxt.serialize() if isinstance(cxt, Object) else dict(cxt))
    if isinstance(input, Message):
        return input if raw_cxt is None else input.evolve(cxt=raw_cxt)
    return Message(subject=subject_of(input), payload=t.cast(dict[str, t.Any], input.serialize()), cxt=raw_cxt or {})


__all__ = ["Input", "Message", "subject_of", "to_message"]
