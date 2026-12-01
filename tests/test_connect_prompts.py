"""/connect business descriptions: set with a key, edit or remove without the key, audited by length only."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator

import pytest
from fakeredis import FakeAsyncRedis

from chatwoot_autoreply_bot.connect import prompt_event
from chatwoot_autoreply_bot.connect_form import MAX_PROMPT_LENGTH
from chatwoot_autoreply_bot.keystore import InboxKeyStore, KeyCipher, PromptChange
from chatwoot_autoreply_bot.llm import LlmCredentials
from chatwoot_autoreply_bot.store import ValkeyStore
from tests.helpers import FERNET_KEY
from tests.test_connect import ADMIN, CONNECT_SETTINGS, VALID_FORM, KeyCheck, Page, _identity, page_for

PROMPT = "We sell <b>handmade</b> shoes & repair them."
STORED = LlmCredentials("https://api.openai.com/v1", "gpt-test", "sk-stored-0000000000")


@pytest.fixture
async def page(store: ValkeyStore, valkey: FakeAsyncRedis) -> AsyncIterator[Page]:
    keystore = InboxKeyStore(valkey, KeyCipher(FERNET_KEY))
    async for value in page_for(CONNECT_SETTINGS, store, keystore, KeyCheck()):
        yield value


async def test_save_with_a_description_stores_and_audits_its_length_only(
    page: Page, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    response = await page.post(fields={**VALID_FORM, "prompt": PROMPT})
    assert response.status_code == 303
    assert await page.keystore.prompt(3) == PROMPT
    assert (
        f"inbox prompt set mpass_id={ADMIN} via=allowlist account=unknown inbox=3 length={len(PROMPT)}" in caplog.text
    )
    assert "handmade" not in caplog.text


async def test_table_shows_whether_a_description_is_set(page: Page) -> None:
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt=PROMPT)
    await page.keystore.save(4, STORED, set_by=ADMIN, set_at=1)
    text = (await page.get()).text
    assert f"set, {len(PROMPT)} characters" in text
    assert "not set" in text
    assert "handmade" not in text
    assert 'href="/connect?prompt_inbox=3#about"' in text


async def test_edit_view_prefills_the_description_escaped(page: Page) -> None:
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt=PROMPT)
    response = await page.client.get("/connect?prompt_inbox=3", headers=_identity(ADMIN))
    assert response.status_code == 200
    assert "We sell &lt;b&gt;handmade&lt;/b&gt; shoes &amp; repair them.</textarea>" in response.text
    assert "<b>handmade</b>" not in response.text
    assert 'action="/connect/3/prompt"' in response.text
    assert "sk-stored" not in response.text


@pytest.mark.parametrize(("query", "message"), [("x", "positive whole number"), ("4", "before adding")])
async def test_edit_view_needs_a_connected_inbox(page: Page, query: str, message: str) -> None:
    response = await page.client.get(f"/connect?prompt_inbox={query}", headers=_identity(ADMIN))
    assert response.status_code == 422
    assert message in response.text


async def test_prompt_only_update_keeps_the_key(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    response = await page.post("/connect/3/prompt", {"prompt": "New description."})
    assert response.status_code == 303
    assert await page.keystore.prompt(3) == "New description."
    assert await page.keystore.credentials(3) == STORED
    assert page.check.checked == []
    assert "inbox prompt changed mpass_id=1234 via=allowlist account=unknown inbox=3 length=16" in caplog.text


async def test_empty_prompt_update_removes_it(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    assert (await page.post("/connect/3/prompt", {"prompt": "  "})).status_code == 303
    assert await page.keystore.prompt(3) is None
    assert "inbox prompt removed mpass_id=1234 via=allowlist account=unknown inbox=3 length=4" in caplog.text


async def test_prompt_update_without_a_key_is_422(page: Page) -> None:
    response = await page.post("/connect/3/prompt", {"prompt": "Hello"})
    assert response.status_code == 422
    assert "Connect an LLM key for inbox 3" in response.text


async def test_too_long_prompt_is_422_and_refilled(page: Page) -> None:
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    response = await page.post("/connect/3/prompt", {"prompt": "x" * (MAX_PROMPT_LENGTH + 1)})
    assert response.status_code == 422
    assert f"at most {MAX_PROMPT_LENGTH} characters" in response.text
    assert await page.keystore.prompt(3) == "Old."


async def test_too_long_prompt_on_save_is_422_before_the_key_check(page: Page) -> None:
    response = await page.post(fields={**VALID_FORM, "prompt": "x" * (MAX_PROMPT_LENGTH + 1)})
    assert response.status_code == 422
    assert page.check.checked == []


async def test_full_length_non_latin_prompt_fits_the_form_limit(page: Page) -> None:
    response = await page.post(fields={**VALID_FORM, "prompt": "ب" * MAX_PROMPT_LENGTH})
    assert response.status_code == 303


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [({"origin": "https://evil.example"}, 403), ({"token": "x" * 43}, 403), ({"identity": None}, 401)],
)
async def test_prompt_update_needs_csrf_origin_and_identity(page: Page, kwargs: dict, status: int) -> None:
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    response = await page.post("/connect/3/prompt", {"prompt": "Changed"}, **kwargs)
    assert response.status_code == status
    assert await page.keystore.prompt(3) == "Old."


async def test_prompt_update_with_a_bad_inbox_id_is_422(page: Page) -> None:
    assert (await page.post("/connect/x/prompt", {"prompt": "Hi"})).status_code == 422


async def test_deleting_the_key_logs_the_prompt_removal(page: Page, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    assert (await page.post("/connect/3/delete", {})).status_code == 303
    assert await page.keystore.prompt(3) is None
    assert "inbox prompt removed mpass_id=1234 via=allowlist account=unknown inbox=3 length=4" in caplog.text


async def test_connect_form_has_the_optional_description_field(page: Page) -> None:
    text = (await page.get()).text
    assert re.search(r'<textarea id="field-prompt" name="prompt" maxlength="2000"></textarea>', text)


@pytest.mark.parametrize(
    ("before", "after", "event"),
    [(0, 5, "set"), (5, 6, "changed"), (5, 0, "removed"), (0, 0, None)],
)
def test_prompt_event(before: int, after: int, event: str | None) -> None:
    assert prompt_event(PromptChange(before, after)) == event


async def test_key_rotation_without_a_description_logs_no_prompt_change(
    page: Page, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    assert (await page.post()).status_code == 303
    assert "llm key saved" in caplog.text
    assert "inbox prompt" not in caplog.text
    assert await page.keystore.prompt(3) == "Old."


async def test_edit_card_and_key_form_use_distinct_textarea_ids(page: Page) -> None:
    await page.keystore.save(3, STORED, set_by=ADMIN, set_at=1, prompt="Old.")
    text = (await page.client.get("/connect?prompt_inbox=3", headers=_identity(ADMIN))).text
    ids = re.findall(r'<textarea id="([^"]+)"', text)
    assert sorted(ids) == ["edit-prompt", "field-prompt"]
