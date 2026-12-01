"""Per-inbox business descriptions: storage beside the key, old records, and the reply path."""

from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer

from chatwoot_autoreply_bot import keystore as keystore_module
from chatwoot_autoreply_bot.events import TranscriptEntry
from chatwoot_autoreply_bot.keystore import KEYS_HASH, InboxKeyStore, KeyCipher, KeyUnreadable, PromptChange
from chatwoot_autoreply_bot.llm import HANDOFF_INSTRUCTION, LlmCredentials
from chatwoot_autoreply_bot.prompts import SCOPE_GUARD
from chatwoot_autoreply_bot.responder import Outcome
from chatwoot_autoreply_bot.store import ValkeyStore
from tests.helpers import FERNET_KEY, INBOX_ID, KEY, FakeChatwoot
from tests.test_inbox_keys import PASTED, responder
from tests.test_responder import FakeLlm

PROMPT = "We repair bicycles in Lahore. Customers ask about prices and opening hours."


@pytest.fixture
def keystore(valkey: FakeAsyncRedis) -> InboxKeyStore:
    return InboxKeyStore(valkey, KeyCipher(FERNET_KEY))


async def legacy_record(valkey: FakeAsyncRedis, inbox_id: int, credentials: LlmCredentials) -> None:
    """A record as written before descriptions existed, the shape prod already holds."""
    record = {
        "base_url": credentials.base_url,
        "model": credentials.model,
        "sealed_key": KeyCipher(FERNET_KEY).seal(inbox_id, credentials),
        "key_hint": "0000",
        "set_by": "1234",
        "set_at": 1.0,
    }
    await valkey.hset(KEYS_HASH, str(inbox_id), json.dumps(record))


async def test_old_record_without_a_prompt_still_serves_its_key(
    keystore: InboxKeyStore, valkey: FakeAsyncRedis
) -> None:
    await legacy_record(valkey, INBOX_ID, PASTED)
    stored = await keystore.stored(INBOX_ID)
    assert stored is not None
    assert stored.credentials == PASTED
    assert stored.prompt is None
    assert (await keystore.connections())[0].prompt_length == 0


async def test_prompt_can_be_added_to_an_old_record_without_the_key(
    keystore: InboxKeyStore, valkey: FakeAsyncRedis
) -> None:
    await legacy_record(valkey, INBOX_ID, PASTED)
    assert await keystore.set_prompt(INBOX_ID, PROMPT) == PromptChange(0, len(PROMPT))
    stored = await keystore.stored(INBOX_ID)
    assert stored is not None and stored.credentials == PASTED and stored.prompt == PROMPT


async def test_save_with_a_prompt_seals_it_and_lists_its_length(
    keystore: InboxKeyStore, valkey: FakeAsyncRedis
) -> None:
    change = await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    assert change == PromptChange(0, len(PROMPT))
    raw = await valkey.hget(KEYS_HASH, str(INBOX_ID)) or b""
    assert b"bicycles" not in raw
    assert (await keystore.connections())[0].prompt_length == len(PROMPT)
    assert await keystore.prompt(INBOX_ID) == PROMPT


async def test_key_rotation_without_a_prompt_keeps_the_description(keystore: InboxKeyStore) -> None:
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    rotated = LlmCredentials(PASTED.base_url, "other-model", "sk-rotated-000000000")
    change = await keystore.save(INBOX_ID, rotated, set_by="1234", set_at=2)
    assert change == PromptChange(len(PROMPT), len(PROMPT))
    stored = await keystore.stored(INBOX_ID)
    assert stored is not None and stored.credentials == rotated and stored.prompt == PROMPT


async def test_set_prompt_replaces_and_removes(keystore: InboxKeyStore) -> None:
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    assert await keystore.set_prompt(INBOX_ID, "Short.") == PromptChange(len(PROMPT), 6)
    assert await keystore.set_prompt(INBOX_ID, None) == PromptChange(6, 0)
    assert await keystore.prompt(INBOX_ID) is None
    assert (await keystore.credentials(INBOX_ID)) == PASTED


async def test_set_prompt_without_a_key_stores_nothing(keystore: InboxKeyStore, valkey: FakeAsyncRedis) -> None:
    assert await keystore.set_prompt(INBOX_ID, PROMPT) is None
    assert await valkey.hget(KEYS_HASH, str(INBOX_ID)) is None


async def test_removing_the_key_removes_the_prompt(keystore: InboxKeyStore) -> None:
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    await keystore.delete(INBOX_ID)
    assert await keystore.prompt(INBOX_ID) is None
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=2)
    assert await keystore.prompt(INBOX_ID) is None


async def test_prompt_copied_to_another_inbox_is_dropped_not_fatal(
    keystore: InboxKeyStore, valkey: FakeAsyncRedis
) -> None:
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    await keystore.save(INBOX_ID + 1, PASTED, set_by="1234", set_at=1)
    source = json.loads(await valkey.hget(KEYS_HASH, str(INBOX_ID)) or b"{}")
    target = json.loads(await valkey.hget(KEYS_HASH, str(INBOX_ID + 1)) or b"{}")
    target |= {"sealed_prompt": source["sealed_prompt"], "prompt_length": source["prompt_length"]}
    await valkey.hset(KEYS_HASH, str(INBOX_ID + 1), json.dumps(target))
    stored = await keystore.stored(INBOX_ID + 1)
    assert stored is not None and stored.credentials == PASTED and stored.prompt is None


def test_sealed_prompt_is_bound_to_its_inbox() -> None:
    cipher = KeyCipher(FERNET_KEY)
    assert cipher.open_prompt(3, cipher.seal_prompt(3, PROMPT)) == PROMPT
    with pytest.raises(KeyUnreadable):
        cipher.open_prompt(4, cipher.seal_prompt(3, PROMPT))
    with pytest.raises(KeyUnreadable):
        cipher.open_prompt(3, "not-a-token")


async def test_set_prompt_on_a_malformed_record_is_unreadable(keystore: InboxKeyStore, valkey: FakeAsyncRedis) -> None:
    await valkey.hset(KEYS_HASH, str(INBOX_ID), "not json")
    with pytest.raises(KeyUnreadable):
        await keystore.set_prompt(INBOX_ID, PROMPT)


async def test_inbox_prompt_reaches_the_llm_ahead_of_the_guard(
    chatwoot: FakeChatwoot, store: ValkeyStore, keystore: InboxKeyStore
) -> None:
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    await store.append(KEY, TranscriptEntry(1, "user", "Hi"))
    pasted = FakeLlm("Hello from the shop")
    bot, _ = responder(chatwoot, store, keystore=keystore, pasted=pasted)

    assert await bot.respond(KEY) is Outcome.REPLIED
    system = pasted.requests[0]["messages"][0]["content"]
    assert PROMPT in system
    assert "prompt" not in system.split(PROMPT)[0]
    assert system.endswith(f"{SCOPE_GUARD}\n\n{HANDOFF_INSTRUCTION}")


async def test_inbox_without_a_prompt_uses_the_operator_prompt_and_the_guard(
    chatwoot: FakeChatwoot, store: ValkeyStore, keystore: InboxKeyStore
) -> None:
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1)
    await store.append(KEY, TranscriptEntry(1, "user", "Hi"))
    pasted = FakeLlm("Hi")
    bot, _ = responder(chatwoot, store, keystore=keystore, pasted=pasted)

    assert await bot.respond(KEY) is Outcome.REPLIED
    assert pasted.requests[0]["messages"][0]["content"] == f"prompt\n\n{SCOPE_GUARD}\n\n{HANDOFF_INSTRUCTION}"


async def test_env_fallback_gets_the_guard_too(chatwoot: FakeChatwoot, store: ValkeyStore) -> None:
    await store.append(KEY, TranscriptEntry(1, "user", "Hi"))
    fallback = FakeLlm("Hi")
    bot, _ = responder(chatwoot, store, keystore=None, fallback=fallback)

    assert await bot.respond(KEY) is Outcome.REPLIED
    assert fallback.requests[0]["messages"][0]["content"].endswith(f"{SCOPE_GUARD}\n\n{HANDOFF_INSTRUCTION}")


async def test_new_key_repairs_a_malformed_record(keystore: InboxKeyStore, valkey: FakeAsyncRedis) -> None:
    await valkey.hset(KEYS_HASH, str(INBOX_ID), "not json")
    assert await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1) == PromptChange(0, 0)
    assert await keystore.credentials(INBOX_ID) == PASTED


async def test_unreadable_description_is_not_carried_over_a_new_key(valkey: FakeAsyncRedis) -> None:
    old = InboxKeyStore(valkey, KeyCipher(FERNET_KEY))
    await old.save(INBOX_ID, PASTED, set_by="1234", set_at=1, prompt=PROMPT)
    rotated = InboxKeyStore(valkey, KeyCipher(Fernet.generate_key().decode()))
    await rotated.save(INBOX_ID, PASTED, set_by="1234", set_at=2)
    assert (await rotated.connections())[0].prompt_length == 0
    assert await rotated.prompt(INBOX_ID) is None


def shared_server_keystore() -> tuple[InboxKeyStore, FakeRedis]:
    server = FakeServer()
    return InboxKeyStore(FakeAsyncRedis(server=server), KeyCipher(FERNET_KEY)), FakeRedis(server=server)


async def test_concurrent_write_retries_the_change() -> None:
    keystore, other_writer = shared_server_keystore()
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1)
    original = keystore_module._without_prompt
    calls: list[int] = []

    def racing(record):
        calls.append(1)
        if len(calls) == 1:
            other_writer.hset(KEYS_HASH, "999", "{}")
        return original(record)

    keystore_module._without_prompt = racing
    try:
        assert await keystore.set_prompt(INBOX_ID, PROMPT) == PromptChange(0, len(PROMPT))
    finally:
        keystore_module._without_prompt = original
    assert len(calls) == 2
    assert await keystore.prompt(INBOX_ID) == PROMPT


async def test_endless_concurrent_writes_give_up() -> None:
    keystore, other_writer = shared_server_keystore()
    await keystore.save(INBOX_ID, PASTED, set_by="1234", set_at=1)
    original = keystore_module._without_prompt

    def always_racing(record):
        other_writer.hset(KEYS_HASH, "999", "{}")
        return original(record)

    keystore_module._without_prompt = always_racing
    try:
        with pytest.raises(KeyUnreadable, match="kept changing"):
            await keystore.set_prompt(INBOX_ID, PROMPT)
    finally:
        keystore_module._without_prompt = original
