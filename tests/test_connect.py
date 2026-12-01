from __future__ import annotations

import base64
import hashlib
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from html import escape

import httpx
import pytest
from fakeredis import FakeAsyncRedis

from chatwoot_autoreply_bot import app as app_module
from chatwoot_autoreply_bot.app import Services, create_app
from chatwoot_autoreply_bot.config import Settings
from chatwoot_autoreply_bot.connect import CSRF_COOKIE, SECURITY_HEADERS
from chatwoot_autoreply_bot.connect_page import ACCOUNT_PENDING, NAME_PENDING, NO_INBOXES
from chatwoot_autoreply_bot.events import InboxRef
from chatwoot_autoreply_bot.keystore import KEYS_HASH, InboxKeyStore, KeyCipher
from chatwoot_autoreply_bot.llm import LlmCredentials
from chatwoot_autoreply_bot.store import ValkeyStore
from tests.helpers import FERNET_KEY
from tests.test_app import SETTINGS, SpyScheduler

ORIGIN = "https://chatwoot-autoreply.example.com"
ADMIN = "1234"
DOMAIN = "foss.example"
API_KEY = "sk-live-abcdefghijklmnop"
EDGE_SECRET = "edge-secret-0123456789abcdefghijklmnop"
CONNECT_SETTINGS = replace(
    SETTINGS,
    connect_admin_ids=(ADMIN,),
    key_encryption_key=FERNET_KEY,
    keystore_valkey_url="redis://unused-keystore",
    public_base_url=ORIGIN,
    default_email_domain=DOMAIN,
    connect_edge_secret=EDGE_SECRET,
    connect_trust_preferred_username=True,
)
VALID_FORM = {
    "inbox_id": "3",
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-test",
    "api_key": API_KEY,
}


class KeyCheck:
    def __init__(self, problem: str | None = None) -> None:
        self.problem = problem
        self.checked: list[LlmCredentials] = []

    async def __call__(self, credentials: LlmCredentials) -> str | None:
        self.checked.append(credentials)
        return self.problem


class Page:
    def __init__(self, client: httpx.AsyncClient, keystore: InboxKeyStore, check: KeyCheck) -> None:
        self.client = client
        self.keystore = keystore
        self.check = check

    async def get(self, identity: str | None = ADMIN) -> httpx.Response:
        return await self.client.get("/connect", headers=_identity(identity))

    async def token(self, identity: str = ADMIN) -> str:
        response = await self.get(identity)
        match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
        assert match is not None
        return match.group(1)

    async def post(
        self,
        path: str = "/connect",
        fields: dict[str, str] | None = None,
        *,
        identity: str | None = ADMIN,
        origin: str | None = ORIGIN,
        token: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        form = dict(VALID_FORM if fields is None else fields)
        form["csrf_token"] = token if token is not None else await self.token(identity or ADMIN)
        headers = {**_identity(identity), **({"Origin": origin} if origin is not None else {}), **(extra_headers or {})}
        return await self.client.post(path, data=form, headers=headers)


def _identity(identity: str | None, edge_secret: str | None = EDGE_SECRET) -> dict[str, str]:
    edge = {} if edge_secret is None else {"X-Mpass-Edge-Secret": edge_secret}
    return edge if identity is None else {**edge, "X-Auth-Request-Email": identity}


@pytest.fixture
def keystore(valkey: FakeAsyncRedis) -> InboxKeyStore:
    return InboxKeyStore(valkey, KeyCipher(FERNET_KEY))


@pytest.fixture
def check() -> KeyCheck:
    return KeyCheck()


async def page_for(
    settings: Settings, store: ValkeyStore, keystore: InboxKeyStore, check: KeyCheck
) -> AsyncIterator[Page]:
    services = Services(store, SpyScheduler(), keystore=keystore)  # type: ignore[arg-type]
    app = create_app(settings, lambda _: services, clock=lambda: 1_800_000_000, credential_check=check)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            yield Page(client, keystore, check)


@pytest.fixture
async def page(store: ValkeyStore, keystore: InboxKeyStore, check: KeyCheck) -> AsyncIterator[Page]:
    async for value in page_for(CONNECT_SETTINGS, store, keystore, check):
        yield value


@pytest.mark.parametrize(("method", "path"), [("GET", "/connect"), ("POST", "/connect"), ("POST", "/connect/3/delete")])
async def test_routes_are_absent_when_the_allowlist_is_empty(
    store: ValkeyStore, keystore: InboxKeyStore, check: KeyCheck, method: str, path: str
) -> None:
    async for page in page_for(SETTINGS, store, keystore, check):
        response = await page.client.request(method, path, headers=_identity(ADMIN))
        assert response.status_code == 404


async def test_missing_identity_is_401(page: Page) -> None:
    response = await page.get(identity=None)
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"


async def test_blank_identity_is_401(page: Page) -> None:
    assert (await page.get(identity="   ")).status_code == 401


@pytest.mark.parametrize("edge_secret", [None, "", "wrong-secret", EDGE_SECRET[:-1]])
@pytest.mark.parametrize(("method", "path"), [("GET", "/connect"), ("POST", "/connect"), ("POST", "/connect/3/delete")])
async def test_forged_identity_without_the_edge_secret_is_401(
    page: Page, edge_secret: str | None, method: str, path: str
) -> None:
    headers = {**_identity(ADMIN, edge_secret), "Origin": ORIGIN}
    response = await page.client.request(method, path, headers=headers, data=VALID_FORM if method == "POST" else None)
    assert response.status_code == 401
    assert await page.keystore.connections() == []


async def test_post_without_identity_is_401(page: Page) -> None:
    response = await page.post(identity=None, token="x" * 43)
    assert response.status_code == 401
    assert await page.keystore.connections() == []


async def test_unlisted_identity_is_403_and_logged_without_email(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    response = await page.get(identity="intruder@corp.example")
    assert response.status_code == 403
    assert "not allowed" in response.text
    assert "intruder" not in caplog.text
    assert (await page.get(identity="5678")).status_code == 403
    assert "mpass_id=5678" in caplog.text


@pytest.mark.parametrize("identity", [ADMIN, f"{ADMIN}@{DOMAIN}", f" {ADMIN}@{DOMAIN.upper()} "])
async def test_admin_in_any_form_sees_the_page(page: Page, identity: str) -> None:
    response = await page.get(identity=identity)
    assert response.status_code == 200
    assert "Auto-reply LLM keys" in response.text


async def test_page_sets_a_host_prefixed_strict_csrf_cookie_and_security_headers(page: Page) -> None:
    response = await page.get()
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{CSRF_COOKIE}=")
    for attribute in ("Secure", "HttpOnly", "SameSite=strict", "Path=/"):
        assert attribute.lower() in cookie.lower()
    assert "domain=" not in cookie.lower()
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def _served_style_source(response: httpx.Response) -> str:
    styles = re.findall(r"<style>(.*?)</style>", response.text, flags=re.DOTALL)
    assert len(styles) == 1
    digest = base64.b64encode(hashlib.sha256(styles[0].encode()).digest()).decode()
    return f"'sha256-{digest}'"


async def test_page_stylesheet_is_allowed_only_by_its_hash(page: Page) -> None:
    response = await page.get()
    policy = response.headers["content-security-policy"]
    assert f"style-src {_served_style_source(response)};" in policy
    assert "unsafe-inline" not in policy
    assert "default-src 'none'; " in policy
    assert " style=" not in response.text
    assert "<script" not in response.text


async def test_refusal_page_stylesheet_matches_its_policy(page: Page) -> None:
    response = await page.get(identity="5678")
    assert response.status_code == 403
    assert f"style-src {_served_style_source(response)};" in response.headers["content-security-policy"]


async def test_page_without_inboxes_shows_an_empty_state(page: Page) -> None:
    response = await page.get()
    assert escape(NO_INBOXES) in response.text
    assert "<table>" not in response.text


async def test_inbox_without_a_name_or_account_shows_hints(page: Page) -> None:
    await page.keystore.remember_inbox(InboxRef(5, None, ""))
    response = await page.get()
    assert f'<td class="muted">{escape(NAME_PENDING)}</td>' in response.text
    assert f'<td class="muted">{escape(ACCOUNT_PENDING)}</td>' in response.text


async def test_connected_inbox_never_seen_shows_hints(page: Page) -> None:
    assert (await page.post()).status_code == 303
    response = await page.get()
    assert "<td>3</td>" in response.text
    assert f'<td class="muted">{escape(NAME_PENDING)}</td>' in response.text
    assert "Remove key" in response.text


async def test_csrf_token_is_stable_across_page_loads(page: Page) -> None:
    assert await page.token() == await page.token()


async def test_malformed_csrf_cookie_is_replaced(page: Page) -> None:
    page.client.cookies.set(CSRF_COOKIE, "bad token", domain="chatwoot-autoreply.example.com")
    assert await page.token() != "bad token"


async def test_save_validates_encrypts_and_redirects(page: Page, valkey: FakeAsyncRedis, caplog) -> None:
    caplog.set_level(logging.INFO)
    response = await page.post()
    assert response.status_code == 303
    assert response.headers["location"] == "/connect"
    assert page.check.checked == [LlmCredentials("https://api.openai.com/v1", "gpt-test", API_KEY)]
    assert await page.keystore.credentials(3) == page.check.checked[0]
    assert API_KEY.encode() not in (await valkey.hget(KEYS_HASH, "3") or b"")
    assert (
        "llm key saved mpass_id=1234 via=allowlist account=unknown inbox=3 host=api.openai.com model=gpt-test"
        in caplog.text
    )
    assert API_KEY not in caplog.text


async def test_page_lists_connections_without_the_key(page: Page) -> None:
    await page.keystore.remember_inbox(InboxRef(3, 1, "Website"))
    await page.keystore.remember_inbox(InboxRef(4, 1, "WhatsApp"))
    await page.post()
    html = (await page.get()).text
    assert "Website" in html and "WhatsApp" in html
    assert "api.openai.com" in html and "gpt-test" in html
    assert "ending mnop" in html
    assert "2027-01-15 08:00 UTC" in html
    assert API_KEY not in html
    assert 'action="/connect/3/delete"' in html
    assert 'action="/connect/4/delete"' not in html


async def test_inbox_names_are_escaped(page: Page) -> None:
    await page.keystore.remember_inbox(InboxRef(3, 1, "<script>alert(1)</script>"))
    html = (await page.get()).text
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


async def test_email_admin_is_recorded_as_a_placeholder(page: Page, store, keystore, check) -> None:
    settings = replace(CONNECT_SETTINGS, connect_admin_ids=("admin@corp.example",))
    async for email_page in page_for(settings, store, keystore, check):
        response = await email_page.post(identity="admin@corp.example")
        assert response.status_code == 303
    assert (await keystore.connections())[0].set_by == "email-identity"


async def test_missing_csrf_token_is_403(page: Page) -> None:
    await page.get()
    response = await page.client.post("/connect", data=VALID_FORM, headers={**_identity(ADMIN), "Origin": ORIGIN})
    assert response.status_code == 403
    assert page.check.checked == []


async def test_mismatched_csrf_token_is_403(page: Page) -> None:
    await page.get()
    response = await page.post(token="y" * 43)
    assert response.status_code == 403
    assert await page.keystore.connections() == []


async def test_csrf_token_without_cookie_is_403(page: Page) -> None:
    token = await page.token()
    page.client.cookies.clear()
    assert (await page.post(token=token)).status_code == 403


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://chatwoot-autoreply.example.com"])
async def test_foreign_origin_is_403(page: Page, origin: str) -> None:
    response = await page.post(origin=origin)
    assert response.status_code == 403
    assert page.check.checked == []


async def test_missing_origin_falls_back_to_referer(page: Page) -> None:
    ok = await page.post(origin=None, extra_headers={"Referer": f"{ORIGIN}/connect"})
    assert ok.status_code == 303
    bad = await page.post(origin=None, extra_headers={"Referer": "https://evil.example/connect"})
    assert bad.status_code == 403


async def test_missing_origin_and_referer_is_403(page: Page) -> None:
    assert (await page.post(origin=None)).status_code == 403


async def test_invalid_form_is_422_and_never_refills_the_key(page: Page) -> None:
    response = await page.post(fields={**VALID_FORM, "base_url": "https://evil.example/v1"})
    assert response.status_code == 422
    assert "Base URL host must be one of" in response.text
    assert "https://evil.example/v1" in response.text
    assert API_KEY not in response.text
    assert page.check.checked == []


async def test_rejected_key_is_422_with_the_checker_message(page: Page) -> None:
    page.check.problem = "The provider rejected this API key."
    response = await page.post()
    assert response.status_code == 422
    assert "The provider rejected this API key." in response.text
    assert API_KEY not in response.text
    assert await page.keystore.connections() == []


async def test_oversized_form_is_413(page: Page) -> None:
    response = await page.post(fields={**VALID_FORM, "model": "m" * 40_000})
    assert response.status_code == 413


async def test_unreadable_form_is_400(page: Page) -> None:
    await page.get()
    headers = {**_identity(ADMIN), "Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"}
    response = await page.client.post("/connect", content=b"a=\xff\xfe", headers=headers)
    assert response.status_code == 400


async def test_too_many_fields_is_400(page: Page) -> None:
    await page.get()
    headers = {**_identity(ADMIN), "Origin": ORIGIN}
    response = await page.client.post("/connect", data={f"f{i}": "x" for i in range(20)}, headers=headers)
    assert response.status_code == 400


async def test_delete_removes_the_key_and_logs_it(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    await page.post()
    caplog.set_level(logging.INFO)
    response = await page.post("/connect/3/delete", fields={})
    assert response.status_code == 303
    assert await page.keystore.credentials(3) is None
    assert (
        "llm key deleted mpass_id=1234 via=allowlist account=unknown inbox=3 host=api.openai.com model=gpt-test"
        in caplog.text
    )


async def test_delete_of_an_unknown_inbox_is_harmless(page: Page) -> None:
    assert (await page.post("/connect/9/delete", fields={})).status_code == 303


async def test_delete_needs_csrf_and_origin(page: Page) -> None:
    await page.post()
    assert (await page.post("/connect/3/delete", fields={}, origin="https://evil.example")).status_code == 403
    assert (await page.post("/connect/3/delete", fields={}, token="z" * 43)).status_code == 403
    assert await page.keystore.credentials(3) is not None


async def test_delete_with_a_bad_inbox_id_is_422(page: Page) -> None:
    assert (await page.post("/connect/0/delete", fields={})).status_code == 422


async def test_keystore_outage_is_503(store: ValkeyStore, valkey: FakeAsyncRedis, check: KeyCheck) -> None:
    class DownKeystore(InboxKeyStore):
        async def connections(self):
            raise ConnectionError("down")

    async for page in page_for(CONNECT_SETTINGS, store, DownKeystore(valkey, KeyCipher(FERNET_KEY)), check):
        response = await page.get()
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"


async def test_default_key_check_probes_once_with_a_short_timeout(
    monkeypatch: pytest.MonkeyPatch, store: ValkeyStore, keystore: InboxKeyStore
) -> None:
    seen: list[tuple[LlmCredentials, object]] = []

    async def probe(credentials: LlmCredentials, limits) -> str:
        seen.append((credentials, limits))
        return "The provider rejected this API key."

    monkeypatch.setattr(app_module, "check_credentials", probe)
    async for page in page_for(CONNECT_SETTINGS, store, keystore, None):  # type: ignore[arg-type]
        assert (await page.post()).status_code == 422
    (credentials, limits), *_ = seen
    assert credentials.api_key == API_KEY
    assert limits.max_retries == 0
    assert limits.timeout == 15


async def test_stored_key_on_a_host_no_longer_allowed_is_flagged(page: Page) -> None:
    retired = LlmCredentials("https://llm.retired.example/v1", "gpt-old", API_KEY)
    await page.keystore.save(5, retired, set_by=ADMIN, set_at=1)
    await page.post()
    html = (await page.get()).text
    assert "llm.retired.example (host no longer allowed, reconnect)" in html
    assert "api.openai.com (host no longer allowed" not in html


class FailingWrites(InboxKeyStore):
    async def save(self, *args, **kwargs) -> None:
        raise ConnectionError(f"down {API_KEY}")

    async def delete(self, inbox_id: int) -> bool:
        raise ConnectionError(f"down {API_KEY}")


class FailingLookup(InboxKeyStore):
    async def connection(self, inbox_id: int):
        raise ConnectionError(f"down {API_KEY}")


@pytest.mark.parametrize(
    ("keystore_class", "path", "fields"),
    [
        (FailingWrites, "/connect", None),
        (FailingWrites, "/connect/3/delete", {}),
        (FailingLookup, "/connect/3/delete", {}),
    ],
)
async def test_keystore_outage_on_save_or_delete_is_a_503_page(
    store: ValkeyStore,
    valkey: FakeAsyncRedis,
    check: KeyCheck,
    caplog: pytest.LogCaptureFixture,
    keystore_class: type[InboxKeyStore],
    path: str,
    fields: dict[str, str] | None,
) -> None:
    caplog.set_level(logging.INFO)
    async for page in page_for(CONNECT_SETTINGS, store, keystore_class(valkey, KeyCipher(FERNET_KEY)), check):
        response = await page.post(path, fields=fields)
    assert response.status_code == 503
    assert "key store is unavailable" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == SECURITY_HEADERS["Content-Security-Policy"]
    assert "error=ConnectionError" in caplog.text
    assert API_KEY not in caplog.text


REAL_EMAIL = "admin@realdomain.example"


def _capture_on(preferred_username: str) -> dict[str, str]:
    return {"X-Auth-Request-Preferred-Username": preferred_username}


async def test_capture_on_admin_matches_by_mpass_id_and_is_audited_by_it(
    page: Page, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    token = await page.token()
    response = await page.post(identity=REAL_EMAIL, token=token, extra_headers=_capture_on(ADMIN))
    assert response.status_code == 303
    assert (await page.keystore.connections())[0].set_by == ADMIN
    assert f"mpass_id={ADMIN} via=allowlist account=unknown inbox=3" in caplog.text
    assert REAL_EMAIL not in caplog.text


@pytest.mark.parametrize("preferred_username", ["Admin Person", "3f2b1c9e-8d7a-4e6f-9b0a-1c2d3e4f5a6b", f"{ADMIN}x"])
async def test_preferred_username_that_is_not_a_bare_id_does_not_grant_access(
    page: Page, preferred_username: str
) -> None:
    headers = {**_identity(REAL_EMAIL), **_capture_on(preferred_username)}
    assert (await page.client.get("/connect", headers=headers)).status_code == 403


async def test_preferred_username_without_the_email_header_is_401(page: Page) -> None:
    headers = {**_identity(None), **_capture_on(ADMIN)}
    assert (await page.client.get("/connect", headers=headers)).status_code == 401


async def test_preferred_username_is_ignored_unless_the_deployment_trusts_it(
    store: ValkeyStore, keystore: InboxKeyStore, check: KeyCheck
) -> None:
    untrusting = replace(CONNECT_SETTINGS, connect_trust_preferred_username=False)
    async for page in page_for(untrusting, store, keystore, check):
        headers = {**_identity(REAL_EMAIL), **_capture_on(ADMIN)}
        assert (await page.client.get("/connect", headers=headers)).status_code == 403


@pytest.mark.parametrize("own_identity", ["5555", f"5555@{DOMAIN}"])
async def test_capture_off_user_cannot_borrow_an_admin_id_through_preferred_username(
    page: Page, own_identity: str
) -> None:
    headers = {**_identity(own_identity), **_capture_on(ADMIN)}
    assert (await page.client.get("/connect", headers=headers)).status_code == 403
