"""Who may use ``/connect`` by their Chatwoot role, read with a dedicated service user's access token.

Chatwoot's mPass patch creates each user with the email mpass-auth sends in
``X-Auth-Request-Email``, the header ``/connect`` reads, so an administrator is
found by matching that header against the account's agent emails. The accounts
checked are the ones the service user administers (``GET /api/v1/profile``): it can
list agents and look up inboxes only there.

Every failure fails closed: an account that cannot be read grants nothing. Lookups
are cached per account for a short time, and failures are never cached.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from chatwoot_autoreply_bot.events import InboxRef, positive_int
from chatwoot_autoreply_bot.identity import AdminAllowlist, Identity, normalise

log = logging.getLogger(__name__)

ADMINISTRATOR = "administrator"
ACTIVE = "active"
ROLE_CACHE_SECONDS = 60.0
ROLE_CACHE_MAX_ENTRIES = 256
ROLE_LOOKUP_TIMEOUT_SECONDS = 5.0
PROFILE_CACHE_KEY = "profile"
MAX_INBOX_NAME_LENGTH = 200

Clock = Callable[[], float]


class RoleLookupFailed(Exception):
    """Chatwoot could not confirm a role; the message names the call, never the token or a body."""


class ChatwootAdminApi(Protocol):
    async def administered_account_ids(self) -> frozenset[int]: ...

    async def administrator_emails(self, account_id: int) -> frozenset[str]: ...

    async def inbox(self, account_id: int, inbox_id: int) -> InboxRef | None: ...

    async def aclose(self) -> None: ...


class ChatwootAdminClient:
    """The three read-only calls the service user's token makes; any non-200 answer is a failure."""

    def __init__(self, http: httpx.AsyncClient, timeout_seconds: float) -> None:
        self._http = http
        self._timeout_seconds = timeout_seconds

    @classmethod
    def build(
        cls, base_url: str, token: str, timeout_seconds: float = ROLE_LOOKUP_TIMEOUT_SECONDS
    ) -> ChatwootAdminClient:
        http = httpx.AsyncClient(
            base_url=base_url,
            headers={"api_access_token": token, "Accept": "application/json"},
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        return cls(http, timeout_seconds)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def administered_account_ids(self) -> frozenset[int]:
        data = await self._json("/api/v1/profile")
        accounts = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(accounts, list):
            raise RoleLookupFailed("GET /api/v1/profile: no accounts list")
        return frozenset(filter(None, map(_administered_account_id, accounts)))

    async def administrator_emails(self, account_id: int) -> frozenset[str]:
        path = f"/api/v1/accounts/{account_id}/agents"
        agents = await self._json(path)
        if not isinstance(agents, list):
            raise RoleLookupFailed(f"GET {path}: not an agent list")
        return frozenset(filter(None, map(_administrator_email, agents)))

    async def inbox(self, account_id: int, inbox_id: int) -> InboxRef | None:
        path = f"/api/v1/accounts/{account_id}/inboxes/{inbox_id}"
        response = await self._get(path)
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        data = _ok_json(path, response)
        if not isinstance(data, dict) or data.get("id") != inbox_id:
            raise RoleLookupFailed(f"GET {path}: unexpected inbox")
        name = data.get("name")
        return InboxRef(inbox_id, account_id, name[:MAX_INBOX_NAME_LENGTH] if isinstance(name, str) else "")

    async def _json(self, path: str) -> Any:
        return _ok_json(path, await self._get(path))

    async def _get(self, path: str) -> httpx.Response:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                return await self._http.get(path)
        except (httpx.HTTPError, TimeoutError) as error:
            raise RoleLookupFailed(f"GET {path}: {type(error).__name__}") from error


def _ok_json(path: str, response: httpx.Response) -> Any:
    if response.status_code != httpx.codes.OK:
        raise RoleLookupFailed(f"GET {path}: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as error:
        raise RoleLookupFailed(f"GET {path}: invalid json") from error


def _administered_account_id(entry: Any) -> int | None:
    if not isinstance(entry, dict) or entry.get("role") != ADMINISTRATOR:
        return None
    if entry.get("status", ACTIVE) != ACTIVE:
        return None
    return positive_int(entry.get("id"))


def _administrator_email(agent: Any) -> str | None:
    if not isinstance(agent, dict) or agent.get("role") != ADMINISTRATOR:
        return None
    email = agent.get("email")
    return normalise(email) or None if isinstance(email, str) else None


@dataclass
class _Entry:
    expires_at: float
    value: Any


class TtlCache:
    """A small get-or-load cache: entries live ``ttl_seconds``, the oldest go first past ``max_entries``."""

    def __init__(self, ttl_seconds: float, max_entries: int, clock: Clock) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._entries: dict[Any, _Entry] = {}

    async def remember[V](self, key: Any, load: Callable[[], Awaitable[V]]) -> V:
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at > now:
            return entry.value
        value = await load()
        self._store(key, _Entry(now + self._ttl_seconds, value))
        return value

    def __len__(self) -> int:
        return len(self._entries)

    def _store(self, key: Any, entry: _Entry) -> None:
        self._entries.pop(key, None)
        while len(self._entries) >= self._max_entries:
            self._entries.pop(next(iter(self._entries)))
        self._entries[key] = entry


@dataclass(frozen=True)
class Grant:
    """What a signed-in user may manage: every account (break-glass), or the listed ones."""

    via: str
    account_ids: frozenset[int] | None = None

    @property
    def everything(self) -> bool:
        return self.account_ids is None

    def covers(self, account_id: int | None) -> bool:
        return self.account_ids is None or (account_id is not None and account_id in self.account_ids)


@dataclass(frozen=True)
class _Verdict:
    account_id: int
    administrator: bool
    failed: bool = False


class RoleDirectory:
    def __init__(self, api: ChatwootAdminApi, default_email_domain: str | None, cache: TtlCache) -> None:
        self._api = api
        self._default_email_domain = default_email_domain
        self._cache = cache

    @classmethod
    def build(
        cls, api: ChatwootAdminApi, default_email_domain: str | None, clock: Clock = time.monotonic
    ) -> RoleDirectory:
        return cls(api, default_email_domain, TtlCache(ROLE_CACHE_SECONDS, ROLE_CACHE_MAX_ENTRIES, clock))

    async def administered_accounts(self, identity: Identity) -> frozenset[int]:
        """The accounts where this person is administrator; raises only when nothing could be verified."""
        account_ids = await self._cache.remember(PROFILE_CACHE_KEY, self._api.administered_account_ids)
        if not account_ids:
            raise RoleLookupFailed("the service user administers no active account")
        verdicts = await asyncio.gather(*(self._verdict(account_id, identity) for account_id in sorted(account_ids)))
        granted = frozenset(verdict.account_id for verdict in verdicts if verdict.administrator)
        if not granted and any(verdict.failed for verdict in verdicts):
            raise RoleLookupFailed("no account could be verified")
        return granted

    async def locate_inbox(self, inbox_id: int, account_ids: Iterable[int]) -> InboxRef | None:
        for account_id in sorted(account_ids):
            found = await self._api.inbox(account_id, inbox_id)
            if found is not None:
                return found
        return None

    async def _verdict(self, account_id: int, identity: Identity) -> _Verdict:
        try:
            emails = await self._cache.remember(
                ("agents", account_id), lambda: self._api.administrator_emails(account_id)
            )
        except RoleLookupFailed as error:
            log.warning("chatwoot role lookup failed account=%s error=%s", account_id, error)
            return _Verdict(account_id, administrator=False, failed=True)
        admins = AdminAllowlist.build(emails, self._default_email_domain)
        return _Verdict(account_id, administrator=admins.matches_email(identity))
