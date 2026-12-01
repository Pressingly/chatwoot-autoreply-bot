"""Per-inbox LLM keys, encrypted with Fernet, in a durable Valkey of their own.

The shared ``VALKEY_URL`` runs ``allkeys-lru`` and may evict, so keys live in
``KEYSTORE_VALKEY_URL`` (appendonly, noeviction). The sealed blob carries its inbox,
base URL and model as well as the key, so neither a ciphertext copied onto another
inbox nor an edited plaintext base URL can send the key anywhere else. The plaintext
fields only feed the Connect page listing.

An inbox's business description is sealed separately, bound to the inbox id the same
way, so updating it never decrypts the key. Records written before descriptions existed
have no ``sealed_prompt`` and read as "no description".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from redis.asyncio import Redis
from redis.exceptions import WatchError

from chatwoot_autoreply_bot.digits import parse_digits
from chatwoot_autoreply_bot.events import InboxRef
from chatwoot_autoreply_bot.llm import LlmCredentials

KEYS_HASH = "cwbot:llm-keys"
INBOXES_HASH = "cwbot:inboxes"
MIN_KEY_LENGTH_FOR_HINT = 12
MAX_INBOX_NAME_LENGTH = 200
MAX_UPDATE_ATTEMPTS = 5

log = logging.getLogger(__name__)

Record = dict[str, Any]


class KeyUnreadable(Exception):
    """A stored key exists but cannot be decrypted or parsed."""


@dataclass(frozen=True)
class Connection:
    """What the Connect page may show about a stored key: never the key itself."""

    inbox_id: int
    host: str
    model: str
    key_hint: str
    set_by: str
    set_at: float
    prompt_length: int = 0


@dataclass(frozen=True)
class StoredInbox:
    credentials: LlmCredentials
    prompt: str | None = None


@dataclass(frozen=True)
class PromptChange:
    """Description lengths before and after a write; the text itself never leaves the keystore here."""

    before: int
    after: int


def key_hint(api_key: str) -> str:
    return api_key[-4:] if len(api_key) >= MIN_KEY_LENGTH_FOR_HINT else ""


class KeyCipher:
    def __init__(self, fernet_key: str) -> None:
        self._fernet = Fernet(fernet_key)

    def seal(self, inbox_id: int, credentials: LlmCredentials) -> str:
        plaintext = {
            "inbox_id": inbox_id,
            "base_url": credentials.base_url,
            "model": credentials.model,
            "api_key": credentials.api_key,
        }
        return self._fernet.encrypt(json.dumps(plaintext).encode()).decode()

    def open(self, inbox_id: int, sealed: str) -> LlmCredentials:
        try:
            data = json.loads(self._fernet.decrypt(sealed.encode()))
        except (InvalidToken, ValueError) as error:
            raise KeyUnreadable(type(error).__name__) from error
        if not _sealed_for(data, inbox_id):
            raise KeyUnreadable("sealed key belongs to another inbox or is incomplete")
        return LlmCredentials(base_url=data["base_url"], model=data["model"], api_key=data["api_key"])

    def seal_prompt(self, inbox_id: int, prompt: str) -> str:
        return self._fernet.encrypt(json.dumps({"inbox_id": inbox_id, "prompt": prompt}).encode()).decode()

    def open_prompt(self, inbox_id: int, sealed: str) -> str:
        try:
            data = json.loads(self._fernet.decrypt(sealed.encode()))
        except (InvalidToken, ValueError) as error:
            raise KeyUnreadable(type(error).__name__) from error
        if not (isinstance(data, dict) and data.get("inbox_id") == inbox_id and isinstance(data.get("prompt"), str)):
            raise KeyUnreadable("sealed prompt belongs to another inbox or is incomplete")
        return data["prompt"]


def _sealed_for(data: Any, inbox_id: int) -> bool:
    return (
        isinstance(data, dict)
        and data.get("inbox_id") == inbox_id
        and isinstance(data.get("base_url"), str | None)
        and isinstance(data.get("model"), str)
        and isinstance(data.get("api_key"), str)
    )


class InboxKeyStore:
    def __init__(self, client: Redis, cipher: KeyCipher) -> None:
        self._client = client
        self._cipher = cipher

    async def save(
        self, inbox_id: int, credentials: LlmCredentials, *, set_by: str, set_at: float, prompt: str | None = None
    ) -> PromptChange:
        """Store a key. ``prompt=None`` keeps the inbox's current description, so a key rotation never drops it."""
        key_fields = {
            "base_url": credentials.base_url,
            "model": credentials.model,
            "sealed_key": self._cipher.seal(inbox_id, credentials),
            "key_hint": key_hint(credentials.api_key),
            "set_by": set_by,
            "set_at": set_at,
        }
        prompt_fields = None if prompt is None else self._prompt_fields(inbox_id, prompt)

        def change(current: Record | None) -> Record:
            kept = self._readable_prompt_fields(inbox_id, current) if prompt_fields is None else prompt_fields
            return {**key_fields, **kept}

        before, after = await self._update(inbox_id, change, replace_malformed=True)
        return PromptChange(_prompt_length(before), _prompt_length(after))

    async def set_prompt(self, inbox_id: int, prompt: str | None) -> PromptChange | None:
        """Replace or remove (``None``) the description of an inbox with a key; None when there is no key."""
        prompt_fields = {} if prompt is None else self._prompt_fields(inbox_id, prompt)

        def change(current: Record | None) -> Record | None:
            if current is None:
                return None
            return {**_without_prompt(current), **prompt_fields}

        before, after = await self._update(inbox_id, change)
        if before is None:
            return None
        return PromptChange(_prompt_length(before), _prompt_length(after))

    async def delete(self, inbox_id: int) -> bool:
        return bool(await self._client.hdel(KEYS_HASH, str(inbox_id)))

    async def stored(self, inbox_id: int) -> StoredInbox | None:
        raw = await self._client.hget(KEYS_HASH, str(inbox_id))
        if raw is None:
            return None
        record = _record(raw)
        if record is None:
            raise KeyUnreadable("malformed record")
        credentials = self._cipher.open(inbox_id, record["sealed_key"])
        return StoredInbox(credentials, self._readable_prompt(inbox_id, record))

    async def credentials(self, inbox_id: int) -> LlmCredentials | None:
        stored = await self.stored(inbox_id)
        return None if stored is None else stored.credentials

    async def prompt(self, inbox_id: int) -> str | None:
        raw = await self._client.hget(KEYS_HASH, str(inbox_id))
        record = None if raw is None else _record(raw)
        return None if record is None else self._readable_prompt(inbox_id, record)

    def _prompt_fields(self, inbox_id: int, prompt: str) -> Record:
        return {"sealed_prompt": self._cipher.seal_prompt(inbox_id, prompt), "prompt_length": len(prompt)}

    def _readable_prompt_fields(self, inbox_id: int, record: Record | None) -> Record:
        """A description is carried over a key change only while it still opens, so the listing never lies."""
        if record is None or self._readable_prompt(inbox_id, record) is None:
            return {}
        return {name: record[name] for name in ("sealed_prompt", "prompt_length") if name in record}

    def _readable_prompt(self, inbox_id: int, record: Record) -> str | None:
        """An unreadable description is dropped, not fatal: the reply falls back to the operator's prompt."""
        sealed = record.get("sealed_prompt")
        if not isinstance(sealed, str):
            return None
        try:
            return self._cipher.open_prompt(inbox_id, sealed)
        except KeyUnreadable as error:
            log.warning("stored inbox prompt unreadable inbox=%s error=%s", inbox_id, error)
            return None

    async def _update(
        self,
        inbox_id: int,
        change: Callable[[Record | None], Record | None],
        *,
        replace_malformed: bool = False,
    ) -> tuple[Record | None, Record | None]:
        """Read, change and write one record atomically; a concurrent write to the hash retries the change.

        A malformed record is unreadable unless the change replaces it whole (a new key), which repairs it.
        """
        field = str(inbox_id)
        async with self._client.pipeline(transaction=True) as pipe:
            for _ in range(MAX_UPDATE_ATTEMPTS):
                try:
                    await pipe.watch(KEYS_HASH)
                    raw = await pipe.hget(KEYS_HASH, field)
                    current = None if raw is None else _record(raw)
                    if raw is not None and current is None and not replace_malformed:
                        raise KeyUnreadable("malformed record")
                    updated = change(current)
                    pipe.multi()
                    if updated is not None:
                        pipe.hset(KEYS_HASH, field, json.dumps(updated))
                    await pipe.execute()
                    return current, updated
                except WatchError:
                    continue
        raise KeyUnreadable("record kept changing during the update")

    async def connection(self, inbox_id: int) -> Connection | None:
        raw = await self._client.hget(KEYS_HASH, str(inbox_id))
        return None if raw is None else _connection(str(inbox_id), raw)

    async def connections(self) -> list[Connection]:
        rows = await self._client.hgetall(KEYS_HASH)
        connections = (_connection(field, value) for field, value in rows.items())
        return sorted(filter(None, connections), key=lambda connection: connection.inbox_id)

    async def remember_inbox(self, inbox: InboxRef) -> None:
        value = json.dumps({"account_id": inbox.account_id, "name": inbox.name[:MAX_INBOX_NAME_LENGTH]})
        await self._client.hset(INBOXES_HASH, str(inbox.inbox_id), value)

    async def inbox(self, inbox_id: int) -> InboxRef | None:
        raw = await self._client.hget(INBOXES_HASH, str(inbox_id))
        return None if raw is None else _inbox_ref(str(inbox_id), raw)

    async def inboxes(self) -> list[InboxRef]:
        rows = await self._client.hgetall(INBOXES_HASH)
        inboxes = (_inbox_ref(field, value) for field, value in rows.items())
        return sorted(filter(None, inboxes), key=lambda inbox: inbox.inbox_id)


def _text(raw: bytes | str) -> str:
    return raw.decode() if isinstance(raw, bytes) else raw


def _record(raw: bytes | str) -> Record | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    fields_ok = (
        isinstance(data, dict) and isinstance(data.get("sealed_key"), str) and isinstance(data.get("model"), str)
    )
    return data if fields_ok else None


def _connection(field: bytes | str, value: bytes | str) -> Connection | None:
    inbox_id = parse_digits(_text(field))
    record = _record(value)
    if inbox_id is None or record is None:
        return None
    set_at = record.get("set_at")
    return Connection(
        inbox_id=inbox_id,
        host=LlmCredentials(base_url=_base_url(record), model=record["model"], api_key="").host,
        model=record["model"],
        key_hint=str(record.get("key_hint") or ""),
        set_by=str(record.get("set_by") or ""),
        set_at=float(set_at) if isinstance(set_at, int | float) else 0.0,
        prompt_length=_prompt_length(record),
    )


def _prompt_length(record: Record | None) -> int:
    if record is None or not isinstance(record.get("sealed_prompt"), str):
        return 0
    length = record.get("prompt_length")
    return length if isinstance(length, int) and length > 0 else 0


def _without_prompt(record: Record) -> Record:
    return {name: value for name, value in record.items() if name not in ("sealed_prompt", "prompt_length")}


def _base_url(record: Record) -> str | None:
    base_url = record.get("base_url")
    return base_url if isinstance(base_url, str) else None


def _inbox_ref(field: bytes | str, value: bytes | str) -> InboxRef | None:
    inbox_id = parse_digits(_text(field))
    try:
        data = json.loads(value)
    except ValueError:
        return None
    if inbox_id is None or not isinstance(data, dict):
        return None
    account_id = data.get("account_id")
    return InboxRef(
        inbox_id=inbox_id,
        account_id=account_id if isinstance(account_id, int) else None,
        name=str(data.get("name") or ""),
    )
