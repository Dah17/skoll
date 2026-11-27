import asyncio
import logging
import typing as t

from attrs import define
from nats.js.kv import KeyValue
from nats.js import JetStreamContext
from nats.js.errors import KeyNotFoundError, BucketNotFoundError, KeyWrongLastSequenceError

from skoll.core import Object, is_ok
from skoll.utils import from_json, to_json

logger = logging.getLogger("skoll.kv")


@define(frozen=True, slots=True)
class NatsKV:
    """
    A JetStream key-value bucket storing JSON. Values are plain data or `Object`s; pass `cls` to `get` to
    get an `Object` back. Usually obtained with `await broker.kv("bucket")`.
    """

    bucket: KeyValue

    @classmethod
    async def open(cls, js: JetStreamContext, name: str, *, ttl: float | None = None, history: int = 1) -> t.Self:
        try:
            return cls(await js.key_value(name))
        except BucketNotFoundError:
            return cls(await js.create_key_value(bucket=name, ttl=ttl, history=history))

    @t.overload
    async def get(self, key: str) -> t.Any: ...
    @t.overload
    async def get[T: Object](self, key: str, cls: type[T]) -> T | None: ...
    async def get(self, key: str, cls: type[Object] | None = None) -> t.Any:
        """The value at `key`, or None when missing, deleted, expired or (with `cls`) no longer valid."""
        try:
            entry = await self.bucket.get(key)
        except KeyNotFoundError:  # also raised for deleted and purged keys
            return None
        if not entry.value:
            return None
        raw = from_json(entry.value)
        if cls is None:
            return raw
        res = cls.create(raw)
        if is_ok(res):
            return res.value
        logger.warning("Ignoring invalid %s at %s: %s", cls.__name__, key, res.err.serialize())
        return None

    async def put(self, key: str, value: t.Any, *, ttl: float | None = None) -> int:
        """
        Store `value` at `key` and return the new revision. `ttl` (seconds) expires this key only, on top
        of the bucket TTL; it needs NATS server 2.11+.
        """
        data = to_json(value).encode()
        if ttl is None:
            return await self.bucket.put(key, data)
        try:
            return await self.bucket.create(key, data, msg_ttl=ttl)
        except KeyWrongLastSequenceError:  # the key exists: replace it, still with a per-message TTL
            entry = await self.bucket.get(key)
            return await self.bucket.update(key, data, last=entry.revision, msg_ttl=ttl)

    async def delete(self, key: str) -> None:
        await self.bucket.delete(key)

    async def keys(self, *filters: str) -> list[str]:
        """Keys matching any of `filters` (NATS wildcards: `users.*`, `users.>`), or all keys."""
        found: dict[str, None] = {}
        for pattern in filters or (">",):
            for key in await self._watch_keys(pattern):
                found.setdefault(key, None)
        return list(found)

    async def _watch_keys(self, pattern: str) -> list[str]:
        # The server filters on `pattern`; nats-py's own `keys(filters=...)` lists everything, then substring-matches.
        watcher = await self.bucket.watch(pattern, meta_only=True, ignore_deletes=True)
        keys: list[str] = []
        try:
            async for entry in watcher:
                update = t.cast(KeyValue.Entry | None, entry)  # nats-py yields None once the current values are sent
                if update is None:
                    break
                keys.append(update.key)
        finally:
            await watcher.stop()
        return [k for k in keys if key_matches(k, pattern)]

    async def values[T: Object](self, cls: type[T], *filters: str) -> list[T]:
        items = await asyncio.gather(*(self.get(key, cls) for key in await self.keys(*filters)))
        return [item for item in items if item is not None]


def key_matches(key: str, pattern: str) -> bool:
    """NATS subject matching: `*` matches one token, a trailing `>` one or more."""
    tokens, parts = key.split("."), pattern.split(".")
    for idx, part in enumerate(parts):
        if part == ">":
            return len(tokens) > idx
        if idx >= len(tokens) or (part != "*" and part != tokens[idx]):
            return False
    return len(tokens) == len(parts)


__all__ = ["NatsKV", "key_matches"]
