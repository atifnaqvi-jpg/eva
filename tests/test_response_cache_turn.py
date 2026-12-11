"""M8 / WP-52: the shared response cache wired into the turn (CONV-16, CONV-17).

Authority: ``docs/RESPONSE-CACHE-BRIEF.md`` §4.1, §4.3, §4.5, §4.6, §4.7, §4.8, the
erasure purge of §4.10 and the WP-52 list in §8. The cache module itself is covered
in ``tests/test_response_cache.py`` (WP-51); these tests exercise the *turn*: where the
lookup and the write happen, what scope they use, and every rule that decides whether
an answer may be stored.

The suite has no Redis service, so ``conftest.fake_response_cache`` points
``controls.cache()`` at an in-memory store for every test.
"""

from __future__ import annotations

import uuid

import pytest

from app.conversation import controls
from app.conversation import service as conversation
from app.conversation.resilience import FallbackChain
from app.conversation.service import _has_personal_data, _first_choice_key

from test_conversation import (  # noqa: F401 - fixtures used by pytest
    FakeProvider,
    _bot_id,
    _run_turn,
    _start,
    client,
    published_bot,
    stub_embedder,
    tenant,
)


def _final(events):
    return [p for e, p in events if e == conversation.EVENT_FINAL][-1]


def _answer_text(events) -> str:
    return "".join(p["text"] for e, p in events if e == conversation.EVENT_TOKEN)


# --- §4.6 the personal-data pattern in isolation -----------------------------

@pytest.mark.parametrize(
    "text,flagged",
    [
        ("email me at jane.doe@example.com", True),
        ("my number is +44 20 7946 0958", True),
        ("call (555) 123-4567 please", True),
        ("order 1234567 is late", True),          # 7 digits — a long order number
        ("how long is shipping", False),
        ("what does the $30 plan include", False),
        ("version 3.5 mm cable", False),
        ("order 12345 placed", False),            # 5 digits, under the threshold
    ],
)
def test_personal_data_screen(text, flagged):
    assert _has_personal_data(text) is flagged


# --- §4.6 first-choice provider ----------------------------------------------

class _P:
    def __init__(self, key):
        self.key = key


def test_first_choice_is_the_chain_head_or_the_single_provider_key():
    assert _first_choice_key(FallbackChain(providers=[_P("a"), _P("b")])) == "a"
    assert _first_choice_key(_P("solo")) == "solo"


# --- §4.1 scope at the lookup/write: the turn passes set + fingerprint through --

def test_cache_scope_carries_the_live_knowledge_set_and_fingerprint() -> None:
    """The wiring must hand the module the knowledge set and a fingerprint that
    changes with an answer-shaping field, not a constant (§4.1, §4.3)."""
    from app.conversation.service import _cache_scope

    tenant_id, bot_id = uuid.uuid4(), uuid.uuid4()
    base = {
        "bot_id": bot_id, "name": "Acme", "instructions": "Be brief.",
        "confidence_threshold": 0.05, "suggestion_settings": {}, "tenant_settings": {},
        "active_knowledge_set_id": uuid.uuid4(),
    }
    k1 = controls.cache().key(
        _cache_scope(base, tenant_id=tenant_id, question="q", model="m")
    )
    # a different active knowledge set yields a different key
    other_set = dict(base, active_knowledge_set_id=uuid.uuid4())
    k2 = controls.cache().key(
        _cache_scope(other_set, tenant_id=tenant_id, question="q", model="m")
    )
    assert k1 != k2, "the live knowledge set must be part of the key"
    # a change to an answer-shaping field (instructions) changes the fingerprint
    changed = dict(base, instructions="Be verbose.")
    k3 = controls.cache().key(
        _cache_scope(changed, tenant_id=tenant_id, question="q", model="m")
    )
    assert k1 != k3, "a bot instructions change must change the key via the fingerprint"


# --- §4.5, §4.7 the main path: store once, serve from cache -------------------

def test_second_conversation_is_served_from_the_cache_with_citations(
    client, tenant, published_bot
) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")

    first = _start(client, published_bot["bot_id"])
    first_events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=first,
        question="How long does standard shipping take?", provider=provider,
    )
    assert not _final(first_events).get("cached")
    calls_after_first = len(provider.requests)

    second = _start(client, published_bot["bot_id"])
    second_events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=second,
        # different case and trailing punctuation — must fold to the same key
        question="how long does standard shipping take", provider=provider,
    )
    final = _final(second_events)
    assert final["cached"] is True
    assert len(provider.requests) == calls_after_first, "a hit must not spend a completion"
    assert final["citations"], "a cached answer keeps its citations"
    assert final["suggestions"] is not None


def test_cached_answer_is_byte_faithful_unicode_and_markdown(
    client, tenant, published_bot
) -> None:
    reply = "Shipping is **3–5** days — café ☕️ ready."
    provider = FakeProvider(reply=reply)

    first = _start(client, published_bot["bot_id"])
    first_events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=first,
        question="Is the cafe shipping fast?", provider=provider,
    )
    first_served = _answer_text(first_events)

    second = _start(client, published_bot["bot_id"])
    second_events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=second,
        # different case and trailing punctuation — folds to the same key
        question="is the cafe shipping fast", provider=provider,
    )
    final = _final(second_events)
    assert final["cached"] is True
    # the cached answer is exactly what was stored and first served, unicode intact
    assert _answer_text(second_events) == first_served
    assert "café" in first_served and "☕️" in first_served and "**3–5**" in first_served


def test_cached_turn_stores_the_message_and_records_no_usage(
    client, tenant, published_bot
) -> None:
    """A hit is served without spending a completion, so the budget is not charged."""
    from sqlalchemy import text

    from app.db.session import tenant_session

    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    first = _start(client, published_bot["bot_id"])
    _run_turn(client, tenant_id=tenant["tenant_id"], conversation_id=first,
              question="How long does standard shipping take?", provider=provider)

    second = _start(client, published_bot["bot_id"])
    events = _run_turn(client, tenant_id=tenant["tenant_id"], conversation_id=second,
                       question="How long does standard shipping take?", provider=provider)
    final = _final(events)
    assert final["cached"] is True
    assert final["usage"] == {}, "a cached turn records no LLM usage"
    assert final["message_id"], "a cached turn still stores the assistant message"

    with tenant_session(uuid.UUID(tenant["tenant_id"])) as session:
        rows = session.execute(
            text("SELECT COUNT(*) FROM usage_records WHERE conversation_id = :c"),
            {"c": second},
        ).scalar_one()
    assert rows == 0, "no usage charged for the cached conversation"


# --- §4.6 declines are not stored --------------------------------------------

def test_a_declined_turn_is_not_stored(client, tenant, migrated_db) -> None:
    """The decline path returns before the lookup and never reaches the write."""
    # A bot with no published knowledge declines on no candidates, so the turn
    # stops at the decline branch before the cache lookup or the write.
    bot_id = _bot_id(migrated_db, tenant["tenant_id"])
    provider = FakeProvider()
    conversation_id = _start(client, bot_id)
    events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="What is the warranty on a 1998 model not in the docs?",
        provider=provider,
    )
    assert _final(events)["declined"] is True
    # The cache must hold nothing for this tenant after a decline.
    assert controls.cache()._client.store == {}, "a declined turn must not be cached"


# --- §4.6 question-side personal data ----------------------------------------

def test_question_with_email_is_answered_but_not_stored(
    client, tenant, published_bot
) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="can you email me at jane@example.com about shipping time",
        provider=provider,
    )
    assert _final(events)["declined"] is False, "the visitor still gets an answer"
    assert controls.cache()._client.store == {}, "PII in the question blocks the write"


def test_question_with_phone_is_answered_but_not_stored(
    client, tenant, published_bot
) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="please call me on 555 123 4567 about shipping time",
        provider=provider,
    )
    assert _final(events)["declined"] is False
    assert controls.cache()._client.store == {}, "a phone number in the question blocks the write"


# --- §4.6 answer-side personal data ------------------------------------------

def test_clean_question_with_pii_answer_is_not_stored(
    client, tenant, published_bot
) -> None:
    """The answer is screened too, because the answer is what gets stored."""
    provider = FakeProvider(reply="Email support@example.com or call 555 123 4567.")
    conversation_id = _start(client, published_bot["bot_id"])
    events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="How long does standard shipping take?", provider=provider,
    )
    assert _final(events)["declined"] is False
    assert controls.cache()._client.store == {}, "a PII answer blocks the write"


# --- §4.6 fallback provider is not stored ------------------------------------

def test_second_provider_answer_is_not_stored_then_first_is(
    client, tenant, published_bot
) -> None:
    first = FakeProvider(reply="standard shipping takes 3-5 business days")
    second = FakeProvider(reply="standard shipping takes 3-5 business days")
    first.key = "primary"
    second.key = "secondary"
    first.fail = True  # first choice raises before its first token → chain falls back

    chain = FallbackChain(providers=[first, second])
    conversation_id = _start(client, published_bot["bot_id"])
    events = _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="How long does standard shipping take?", provider=chain,
    )
    assert _final(events)["declined"] is False, "the fallback provider still answers"
    assert controls.cache()._client.store == {}, "a fallback answer must not be stored"

    # Now the first choice answers: the same question must be stored.
    first.fail = False
    conversation_id = _start(client, published_bot["bot_id"])
    _run_turn(
        client, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="How long does standard shipping take?", provider=chain,
    )
    assert controls.cache()._client.store, "the first provider's answer is stored"


def test_two_turns_for_the_same_question_leave_one_entry_that_reads_back(
    client, tenant, published_bot
) -> None:
    """Writing the same key twice does not duplicate, and the entry serves the second
    turn intact — one consistent entry, read back correctly."""
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    first = _start(client, published_bot["bot_id"])
    _run_turn(client, tenant_id=tenant["tenant_id"], conversation_id=first,
              question="How long does standard shipping take?", provider=provider)
    calls_after_first = len(provider.requests)

    second = _start(client, published_bot["bot_id"])
    events = _run_turn(client, tenant_id=tenant["tenant_id"], conversation_id=second,
                       question="How long does standard shipping take?", provider=provider)

    store = controls.cache()._client.store
    assert len(store) == 1, "the same question must not create two entries"
    final = _final(events)
    assert final["cached"] is True, "the single entry is read back and served"
    assert final["citations"], "the read-back entry keeps its citations"
    assert len(provider.requests) == calls_after_first, "no second completion spent"


# --- §4.8 off switch ---------------------------------------------------------

def test_switch_off_means_no_read_and_no_write(client, tenant, published_bot, monkeypatch):
    """With the switch off the turn is normal: every lookup and write is a no-op."""
    from app.conversation.response_cache import ResponseCache

    monkeypatch.setattr(controls, "_cache", ResponseCache(None))  # enabled == False
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")

    first = _start(client, published_bot["bot_id"])
    _run_turn(client, tenant_id=tenant["tenant_id"], conversation_id=first,
              question="How long does standard shipping take?", provider=provider)
    calls_after_first = len(provider.requests)

    second = _start(client, published_bot["bot_id"])
    events = _run_turn(client, tenant_id=tenant["tenant_id"], conversation_id=second,
                       question="How long does standard shipping take?", provider=provider)
    assert not _final(events).get("cached"), "the switch is off: nothing is served from cache"
    assert len(provider.requests) > calls_after_first, "the answer is generated, not cached"


# --- §4.10 erasure purges the tenant, not others -----------------------------

def test_erasing_a_conversation_purges_that_tenant_only(
    client, tenant, published_bot
) -> None:
    from app.conversation import service as svc

    cache = controls.cache()
    tenant_id = uuid.UUID(tenant["tenant_id"])
    bot_id = uuid.UUID(published_bot["bot_id"])
    ctx = {
        "bot_id": bot_id, "name": "Acme", "instructions": "Be brief.",
        "confidence_threshold": 0.05, "suggestion_settings": {}, "tenant_settings": {},
        "active_knowledge_set_id": None,
    }
    cache.put(svc._cache_scope(ctx, tenant_id=tenant_id, question="q-a", model="m"),
              {"answer": "a"})
    other_tenant = uuid.uuid4()
    cache.put(svc._cache_scope(ctx, tenant_id=other_tenant, question="q-b", model="m"),
              {"answer": "b"})
    assert cache._client.store  # both stored

    conversation_id = _start(client, published_bot["bot_id"])
    response = client.delete(f"/api/v1/conversations/{conversation_id}")
    assert response.status_code == 204, response.text

    assert cache.get(svc._cache_scope(ctx, tenant_id=tenant_id, question="q-a", model="m")) is None
    assert cache.get(svc._cache_scope(ctx, tenant_id=other_tenant, question="q-b", model="m")) is not None


# --- §4.6 preview performs no cache read and no cache write ------------------

def test_preview_performs_no_cache_read_or_write(client) -> None:
    """The preview route has its own retrieval path and must not touch the cache."""
    cache = controls.cache()
    reads = {"n": 0}
    writes = {"n": 0}
    real_get, real_put = cache.get, cache.put

    def counting_get(scope):
        reads["n"] += 1
        return real_get(scope)

    def counting_put(scope, payload):
        writes["n"] += 1
        return real_put(scope, payload)

    cache.get = counting_get          # instance attribute shadows the method
    cache.put = counting_put
    try:
        client.post("/api/v1/knowledge/preview", json={"question": "Anything?"})
    finally:
        cache.get = real_get
        cache.put = real_put

    assert reads["n"] == 0, "preview must not read the cache"
    assert writes["n"] == 0, "preview must not write the cache"
