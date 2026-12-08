"""/connect with CHATWOOT_ADMIN_API_TOKEN: Chatwoot administrators manage their own accounts' inboxes only."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import replace

import httpx
import pytest
from fakeredis import FakeAsyncRedis

from chatwoot_autoreply_bot.app import Services, create_app
from chatwoot_autoreply_bot.config import Settings
from chatwoot_autoreply_bot.connect import NOT_ALLOWED, ROLE_UNVERIFIED
from chatwoot_autoreply_bot.events import InboxRef
from chatwoot_autoreply_bot.keystore import InboxKeyStore, KeyCipher
from chatwoot_autoreply_bot.llm import LlmCredentials
from chatwoot_autoreply_bot.store import ValkeyStore
from tests.helpers import FERNET_KEY
from tests.test_app import SpyScheduler
from tests.test_chatwoot_roles import FakeAdminApi
from tests.test_connect import CONNECT_SETTINGS, DOMAIN, ORIGIN, KeyCheck, Page, _identity

ROLE_ADMIN = "4321"
BREAK_GLASS = "1234"
ADMIN_TOKEN = "svc-admin-token-0123456789abcdef"
ROLE_SETTINGS = replace(CONNECT_SETTINGS, connect_admin_ids=(), chatwoot_admin_api_token=ADMIN_TOKEN)
BOTH_SETTINGS = replace(ROLE_SETTINGS, connect_admin_ids=(BREAK_GLASS,))
OWN_INBOX = InboxRef(3, 1, "Shop website")
FOREIGN_INBOX = InboxRef(5, 2, "Other business")
PASTED_FORM = LlmCredentials("https://api.openai.com/v1", "gpt-test", "sk-stored-0000000000")


@pytest.fixture
def keystore(valkey: FakeAsyncRedis) -> InboxKeyStore:
    return InboxKeyStore(valkey, KeyCipher(FERNET_KEY))


@pytest.fixture
def fake_api() -> FakeAdminApi:
    return FakeAdminApi(
        {1: frozenset({f"{ROLE_ADMIN}@{DOMAIN}"}), 2: frozenset({"someone@corp.example"})},
        inboxes={(1, 8): InboxRef(8, 1, "Typed in"), (2, 9): InboxRef(9, 2, "Foreign typed")},
    )


async def role_page(
    settings: Settings, store: ValkeyStore, keystore: InboxKeyStore, fake_api: FakeAdminApi
) -> AsyncIterator[Page]:
    services = Services(store, SpyScheduler(), keystore=keystore)  # type: ignore[arg-type]
    check = KeyCheck()
    app = create_app(
        settings, lambda _: services, clock=lambda: 1_800_000_000, credential_check=check, chatwoot_admin=fake_api
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            yield Page(client, keystore, check)


@pytest.fixture
async def page(store: ValkeyStore, keystore: InboxKeyStore, fake_api: FakeAdminApi) -> AsyncIterator[Page]:
    await keystore.remember_inbox(OWN_INBOX)
    await keystore.remember_inbox(FOREIGN_INBOX)
    async for value in role_page(ROLE_SETTINGS, store, keystore, fake_api):
        yield value


async def test_routes_exist_with_only_the_admin_token(page: Page) -> None:
    assert (await page.get(ROLE_ADMIN)).status_code == 200


async def test_administrator_sees_only_their_accounts_inboxes(page: Page) -> None:
    await page.keystore.save(5, PASTED_FORM, set_by="x", set_at=1)
    text = (await page.get(ROLE_ADMIN)).text
    assert "Shop website" in text
    assert "Other business" not in text
    assert "/connect/5/delete" not in text


async def test_non_administrator_is_403(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    response = await page.get("5678")
    assert response.status_code == 403
    assert NOT_ALLOWED in response.text
    assert "connect denied mpass_id=5678 reason=not_administrator" in caplog.text


async def test_role_admin_saves_into_their_own_account(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    response = await page.post(identity=ROLE_ADMIN, token=await page.token(ROLE_ADMIN))
    assert response.status_code == 303
    assert await page.keystore.credentials(3) is not None
    assert "llm key saved mpass_id=4321 via=role account=1 inbox=3" in caplog.text
    assert ADMIN_TOKEN not in caplog.text


async def test_cross_account_save_is_refused_before_the_key_check(page: Page) -> None:
    form = {"inbox_id": "5", "base_url": "https://api.openai.com/v1", "model": "m", "api_key": "sk-other-00000000"}
    response = await page.post(fields=form, identity=ROLE_ADMIN, token=await page.token(ROLE_ADMIN))
    assert response.status_code == 403
    assert "not in a Chatwoot account you administer" in response.text
    assert page.check.checked == []
    assert await page.keystore.credentials(5) is None


@pytest.mark.parametrize("path", ["/connect/5/delete", "/connect/5/prompt"])
async def test_cross_account_delete_and_prompt_are_refused(page: Page, path: str) -> None:
    await page.keystore.save(5, PASTED_FORM, set_by="x", set_at=1)
    response = await page.post(path, {"prompt": "x"}, identity=ROLE_ADMIN, token=await page.token(ROLE_ADMIN))
    assert response.status_code == 403
    assert await page.keystore.credentials(5) is not None
    assert await page.keystore.prompt(5) is None


async def test_cross_account_prompt_view_is_refused(page: Page) -> None:
    await page.keystore.save(5, PASTED_FORM, set_by="x", set_at=1, prompt="secret plans")
    response = await page.client.get("/connect?prompt_inbox=5", headers=_identity(ROLE_ADMIN))
    assert response.status_code == 403
    assert "secret plans" not in response.text


async def test_unseen_inbox_is_resolved_in_chatwoot_and_remembered(page: Page, fake_api: FakeAdminApi) -> None:
    form = {"inbox_id": "8", "base_url": "https://api.openai.com/v1", "model": "m", "api_key": "sk-typed-00000000"}
    response = await page.post(fields=form, identity=ROLE_ADMIN, token=await page.token(ROLE_ADMIN))
    assert response.status_code == 303
    assert ("inbox", 1, 8) in fake_api.calls
    assert ("inbox", 2, 8) not in fake_api.calls
    assert await page.keystore.inbox(8) == InboxRef(8, 1, "Typed in")


@pytest.mark.parametrize("inbox_id", ["9", "77"])
async def test_unseen_inbox_outside_the_admins_accounts_is_refused(page: Page, inbox_id: str) -> None:
    form = {"inbox_id": inbox_id, "base_url": "https://api.openai.com/v1", "model": "m", "api_key": "sk-x-0000000000"}
    response = await page.post(fields=form, identity=ROLE_ADMIN, token=await page.token(ROLE_ADMIN))
    assert response.status_code == 403
    assert page.check.checked == []


async def test_inbox_lookup_failure_fails_closed(page: Page, fake_api: FakeAdminApi) -> None:
    token = await page.token(ROLE_ADMIN)
    fake_api.inbox_fails = True
    form = {"inbox_id": "8", "base_url": "https://api.openai.com/v1", "model": "m", "api_key": "sk-x-0000000000"}
    response = await page.post(fields=form, identity=ROLE_ADMIN, token=token)
    assert response.status_code == 403
    assert ROLE_UNVERIFIED in response.text
    assert page.check.checked == []
    assert await page.keystore.inbox(8) is None


async def test_role_api_failure_is_403_with_a_clear_message(
    store: ValkeyStore, keystore: InboxKeyStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    down = FakeAdminApi({}, profile_fails=True)
    async for page in role_page(ROLE_SETTINGS, store, keystore, down):
        response = await page.get(ROLE_ADMIN)
        assert response.status_code == 403
        assert ROLE_UNVERIFIED in response.text
        assert "reason=role_unverified" in caplog.text


async def test_allowlist_is_break_glass_without_any_chatwoot_call(
    store: ValkeyStore, keystore: InboxKeyStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await keystore.remember_inbox(FOREIGN_INBOX)
    down = FakeAdminApi({}, profile_fails=True)
    async for page in role_page(BOTH_SETTINGS, store, keystore, down):
        assert "Other business" in (await page.get(BREAK_GLASS)).text
        form = {"inbox_id": "5", "base_url": "https://api.openai.com/v1", "model": "m", "api_key": "sk-x-0000000000"}
        assert (await page.post(fields=form, identity=BREAK_GLASS)).status_code == 303
        assert down.calls == []
        assert "via=allowlist account=2 inbox=5" in caplog.text


async def test_role_and_allowlist_together_still_check_roles_for_others(
    store: ValkeyStore, keystore: InboxKeyStore, fake_api: FakeAdminApi
) -> None:
    async for page in role_page(BOTH_SETTINGS, store, keystore, fake_api):
        assert (await page.get(ROLE_ADMIN)).status_code == 200
        assert (await page.get("5678")).status_code == 403


async def test_admin_api_is_closed_on_shutdown(
    store: ValkeyStore, keystore: InboxKeyStore, fake_api: FakeAdminApi
) -> None:
    async for _ in role_page(ROLE_SETTINGS, store, keystore, fake_api):
        assert not fake_api.closed
    assert fake_api.closed


REAL_EMAIL_ADMIN = "owner@corp.example"
TOPOLOGY_SETTINGS = replace(
    ROLE_SETTINGS,
    default_email_domain=None,
    connect_real_emails_only=True,
    connect_edge_secret=None,
    connect_edge_secret_required=False,
)


@pytest.fixture
async def topology_page(store: ValkeyStore, keystore: InboxKeyStore) -> AsyncIterator[Page]:
    api = FakeAdminApi({1: frozenset({REAL_EMAIL_ADMIN})})
    async for value in role_page(TOPOLOGY_SETTINGS, store, keystore, api):
        yield value


async def test_without_an_edge_secret_a_real_email_administrator_needs_no_edge_header(topology_page: Page) -> None:
    response = await topology_page.client.get("/connect", headers={"X-Auth-Request-Email": REAL_EMAIL_ADMIN})
    assert response.status_code == 200


async def test_without_an_email_domain_a_bare_mpass_id_matches_no_administrator(topology_page: Page) -> None:
    response = await topology_page.client.get("/connect", headers={"X-Auth-Request-Email": "4321"})
    assert response.status_code == 403


async def test_without_an_edge_secret_a_missing_identity_is_still_401(topology_page: Page) -> None:
    assert (await topology_page.client.get("/connect")).status_code == 401
