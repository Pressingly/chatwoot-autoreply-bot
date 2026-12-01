"""The Chatwoot admin API client, the role cache and the per-account role verdicts."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from chatwoot_autoreply_bot.chatwoot_roles import (
    ChatwootAdminClient,
    Grant,
    RoleDirectory,
    RoleLookupFailed,
    TtlCache,
)
from chatwoot_autoreply_bot.events import InboxRef
from chatwoot_autoreply_bot.identity import Identity

TOKEN = "service-user-token-0123456789"
DOMAIN = "foss.example"
PROFILE = {
    "id": 99,
    "access_token": TOKEN,
    "accounts": [
        {"id": 1, "role": "administrator", "status": "active"},
        {"id": 2, "role": "agent", "status": "active"},
        {"id": 3, "role": "administrator", "status": "suspended"},
        {"id": 4, "role": "administrator"},
        {"id": "five", "role": "administrator"},
        "junk",
    ],
}
AGENTS = [
    {"id": 1, "email": "1234@FOSS.example", "role": "administrator"},
    {"id": 2, "email": "5678@foss.example", "role": "agent"},
    {"id": 3, "email": "boss@corp.example", "role": "administrator"},
    {"id": 4, "role": "administrator"},
    "junk",
]


def api(routes: dict[str, httpx.Response | Exception], seen: list[httpx.Request] | None = None) -> ChatwootAdminClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        answer = routes.get(request.url.path, httpx.Response(404))
        if isinstance(answer, Exception):
            raise answer
        return answer

    http = httpx.AsyncClient(
        base_url="http://chatwoot:3000",
        headers={"api_access_token": TOKEN},
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    return ChatwootAdminClient(http, timeout_seconds=5)


async def test_profile_lists_only_active_accounts_the_service_user_administers() -> None:
    seen: list[httpx.Request] = []
    client = api({"/api/v1/profile": httpx.Response(200, json=PROFILE)}, seen)
    assert await client.administered_account_ids() == frozenset({1, 4})
    assert seen[0].headers["api_access_token"] == TOKEN


async def test_agents_lists_administrator_emails_normalised() -> None:
    client = api({"/api/v1/accounts/1/agents": httpx.Response(200, json=AGENTS)})
    assert await client.administrator_emails(1) == frozenset({"1234@foss.example", "boss@corp.example"})


async def test_inbox_lookup_found_missing_and_mismatched() -> None:
    client = api(
        {
            "/api/v1/accounts/1/inboxes/7": httpx.Response(200, json={"id": 7, "name": "Website"}),
            "/api/v1/accounts/1/inboxes/8": httpx.Response(200, json={"id": 9, "name": "Other"}),
        }
    )
    assert await client.inbox(1, 7) == InboxRef(7, 1, "Website")
    assert await client.inbox(1, 6) is None
    with pytest.raises(RoleLookupFailed):
        await client.inbox(1, 8)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={"error": "Invalid Access Token"}),
        httpx.Response(403, json={"error": "API access is not enabled for this account"}),
        httpx.Response(500),
        httpx.Response(302, headers={"location": "https://evil.example/agents"}),
        httpx.Response(200, content=b"<html>"),
        httpx.Response(200, json={"not": "a list"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
async def test_any_unusable_answer_is_a_failure_that_never_names_the_token(
    answer: httpx.Response | Exception,
) -> None:
    seen: list[httpx.Request] = []
    client = api({"/api/v1/accounts/1/agents": answer}, seen)
    with pytest.raises(RoleLookupFailed) as raised:
        await client.administrator_emails(1)
    assert TOKEN not in str(raised.value)
    assert len(seen) == 1


async def test_profile_without_accounts_fails() -> None:
    client = api({"/api/v1/profile": httpx.Response(200, json={"id": 1})})
    with pytest.raises(RoleLookupFailed):
        await client.administered_account_ids()


async def test_build_never_follows_redirects_and_closes() -> None:
    client = ChatwootAdminClient.build("http://chatwoot:3000", TOKEN)
    assert client._http.follow_redirects is False
    assert client._http.timeout.read == 5.0
    await client.aclose()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_cache_reuses_until_the_ttl_then_reloads() -> None:
    clock, loads = Clock(), []

    async def load() -> int:
        loads.append(clock.now)
        return len(loads)

    cache = TtlCache(60, 10, clock)
    assert await cache.remember("a", load) == 1
    clock.now += 59
    assert await cache.remember("a", load) == 1
    clock.now += 2
    assert await cache.remember("a", load) == 2


async def test_cache_is_bounded_and_drops_the_oldest() -> None:
    cache = TtlCache(60, 2, Clock())

    async def value() -> str:
        return "v"

    for key in ("a", "b", "c"):
        await cache.remember(key, value)
    assert len(cache) == 2
    assert list(cache._entries) == ["b", "c"]


async def test_cache_never_keeps_a_failure() -> None:
    cache, calls = TtlCache(60, 10, Clock()), []

    async def flaky() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise RoleLookupFailed("down")
        return "ok"

    with pytest.raises(RoleLookupFailed):
        await cache.remember("a", flaky)
    assert await cache.remember("a", flaky) == "ok"


class FakeAdminApi:
    def __init__(
        self,
        admins: dict[int, frozenset[str]],
        *,
        failing: frozenset[int] = frozenset(),
        profile_fails: bool = False,
        inboxes: dict[tuple[int, int], InboxRef] | None = None,
    ) -> None:
        self.admins = admins
        self.failing = failing
        self.profile_fails = profile_fails
        self.inboxes = inboxes or {}
        self.inbox_fails = False
        self.calls: list[Any] = []
        self.closed = False

    async def administered_account_ids(self) -> frozenset[int]:
        self.calls.append("profile")
        if self.profile_fails:
            raise RoleLookupFailed("GET /api/v1/profile: HTTP 401")
        return frozenset(self.admins) | self.failing

    async def administrator_emails(self, account_id: int) -> frozenset[str]:
        self.calls.append(("agents", account_id))
        if account_id in self.failing:
            raise RoleLookupFailed(f"GET /api/v1/accounts/{account_id}/agents: HTTP 500")
        return self.admins[account_id]

    async def inbox(self, account_id: int, inbox_id: int) -> InboxRef | None:
        self.calls.append(("inbox", account_id, inbox_id))
        if self.inbox_fails or account_id in self.failing:
            raise RoleLookupFailed("GET inbox: ConnectError")
        return self.inboxes.get((account_id, inbox_id))

    async def aclose(self) -> None:
        self.closed = True


def directory(fake: FakeAdminApi, clock: Clock | None = None) -> RoleDirectory:
    return RoleDirectory.build(fake, DOMAIN, clock or Clock())


@pytest.mark.parametrize(
    ("email", "expected"),
    [
        ("1234", {1}),
        ("1234@foss.example", {1}),
        (" 1234@FOSS.EXAMPLE ", {1}),
        ("boss@corp.example", {1, 2}),
        ("5678", set()),
    ],
)
async def test_administered_accounts_match_the_email_header_in_any_form(email: str, expected: set[int]) -> None:
    fake = FakeAdminApi({1: frozenset({"1234@foss.example", "boss@corp.example"}), 2: frozenset({"boss@corp.example"})})
    assert await directory(fake).administered_accounts(Identity.from_headers(email, None)) == frozenset(expected)


async def test_preferred_username_never_grants_a_role() -> None:
    fake = FakeAdminApi({1: frozenset({"1234@foss.example"})})
    identity = Identity.from_headers("someone@corp.example", "1234")
    assert await directory(fake).administered_accounts(identity) == frozenset()


async def test_role_lookups_are_cached_per_account() -> None:
    clock = Clock()
    fake = FakeAdminApi({1: frozenset({"1234@foss.example"})})
    roles = directory(fake, clock)
    identity = Identity.from_headers("1234", None)
    await roles.administered_accounts(identity)
    await roles.administered_accounts(identity)
    assert fake.calls == ["profile", ("agents", 1)]
    clock.now += 61
    await roles.administered_accounts(identity)
    assert fake.calls == ["profile", ("agents", 1), "profile", ("agents", 1)]


async def test_a_failing_account_grants_nothing_but_others_still_count() -> None:
    fake = FakeAdminApi({1: frozenset({"1234@foss.example"})}, failing=frozenset({2}))
    assert await directory(fake).administered_accounts(Identity.from_headers("1234", None)) == frozenset({1})


async def test_nothing_verifiable_fails_closed() -> None:
    fake = FakeAdminApi({1: frozenset({"other@foss.example"})}, failing=frozenset({2}))
    with pytest.raises(RoleLookupFailed):
        await directory(fake).administered_accounts(Identity.from_headers("1234", None))


async def test_profile_failure_fails_closed_and_is_not_cached() -> None:
    fake = FakeAdminApi({1: frozenset({"1234@foss.example"})}, profile_fails=True)
    roles = directory(fake)
    with pytest.raises(RoleLookupFailed):
        await roles.administered_accounts(Identity.from_headers("1234", None))
    fake.profile_fails = False
    assert await roles.administered_accounts(Identity.from_headers("1234", None)) == frozenset({1})


async def test_failures_are_logged_without_the_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    seen: list[httpx.Request] = []
    client = api(
        {
            "/api/v1/profile": httpx.Response(200, json=PROFILE),
            "/api/v1/accounts/1/agents": httpx.Response(500, text=TOKEN),
            "/api/v1/accounts/4/agents": httpx.ConnectError(TOKEN),
        },
        seen,
    )
    with pytest.raises(RoleLookupFailed):
        await RoleDirectory.build(client, DOMAIN).administered_accounts(Identity.from_headers("1234", None))
    assert "chatwoot role lookup failed account=1" in caplog.text
    assert TOKEN not in caplog.text


async def test_locate_inbox_checks_only_the_given_accounts() -> None:
    fake = FakeAdminApi({}, inboxes={(2, 7): InboxRef(7, 2, "Shop")})
    roles = directory(fake)
    assert await roles.locate_inbox(7, {1, 2}) == InboxRef(7, 2, "Shop")
    assert await roles.locate_inbox(7, {1}) is None
    assert ("inbox", 3, 7) not in fake.calls


def test_grant_coverage() -> None:
    everything = Grant("allowlist")
    scoped = Grant("role", frozenset({1, 2}))
    assert everything.covers(None) and everything.covers(9)
    assert scoped.covers(1) and not scoped.covers(3) and not scoped.covers(None)


async def test_a_service_user_without_any_administered_account_is_unverified() -> None:
    with pytest.raises(RoleLookupFailed, match="no active account"):
        await directory(FakeAdminApi({})).administered_accounts(Identity.from_headers("1234", None))
