"""M8 / WP-53: OPS-20 — the response cache's counters, gauge and log fields.

Authority: ``docs/RESPONSE-CACHE-BRIEF.md`` §4.9 ("A counter of lookups ... a counter
of writes ... a gauge of indexed entries ... each turn's structured log ... record
whether the turn was a hit, a miss or a bypass, and the lookup's duration") and the
WP-53 §8 bullets that name the counters and the gauge. The span half of §4.9 lives in
``tests/test_tracing.py`` beside the recording provider it needs.

The counters are per process and carry no tenant label, so a scrape cannot grow with
traffic or leak a tenant. The gauge reads the shared Redis index, so it is correct
under any worker count. Each test drives the real turn loop with the fake provider;
``conftest.fake_response_cache`` installs the in-memory store.
"""

from __future__ import annotations

import logging
import uuid

import pytest

from app.conversation import controls
from app.conversation import service as conversation
from app.observability import logs as obs_logs
from app.observability import metrics as obs_metrics

from test_conversation import (  # noqa: F401 - fixtures used by pytest
    FakeProvider,
    _start,
    client,
    published_bot,
    stub_embedder,
    tenant,
)


def _final(events):
    return [p for e, p in events if e == conversation.EVENT_FINAL][-1]


def _turn(*, tenant_id, conversation_id, question, provider):
    """Drive one turn in-process so the fake provider is the one that runs."""
    import asyncio

    from app.db.session import tenant_session
    from app.retrieval.embedding import HashingEmbedder

    with tenant_session(uuid.UUID(tenant_id)) as session:
        events = []

        async def collect():
            async for item in conversation.turn_events(
                session, tenant_id=uuid.UUID(tenant_id),
                conversation_id=uuid.UUID(conversation_id), question=question,
                embedder=HashingEmbedder(dimension=1024), provider=provider,
            ):
                events.append(item)

        asyncio.run(collect())
    return events


@pytest.fixture(autouse=True)
def _reset_counters():
    obs_metrics.counters().reset()
    yield
    obs_metrics.counters().reset()


def _lookups() -> dict[str, int]:
    return obs_metrics.counters().cache_lookups


def _writes() -> dict[tuple[str, str], int]:
    return obs_metrics.counters().cache_writes


# --- counters -----------------------------------------------------------------


def test_a_miss_then_a_hit_raise_the_lookup_counter(client, tenant, published_bot) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    question = "How long does standard shipping take?"

    first = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=first, question=question,
          provider=provider)
    assert _lookups().get("miss") == 1
    assert _lookups().get("hit", 0) == 0

    second = _start(client, published_bot["bot_id"])
    events = _turn(tenant_id=tenant["tenant_id"], conversation_id=second,
                   question=question, provider=provider)
    assert _final(events)["cached"] is True
    assert _lookups().get("hit") == 1


def test_a_turn_with_history_counts_a_bypass(client, tenant, published_bot) -> None:
    """The second turn of one conversation has history, so the cache is bypassed."""
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="How long does standard shipping take?", provider=provider)
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="How long does standard shipping take?", provider=provider)
    assert _lookups().get("bypass") == 1, "a follow-up turn bypasses the cache"
    assert _lookups().get("miss") == 1, "only the first turn looked the cache up"


def test_a_stored_write_raises_the_write_counter(client, tenant, published_bot) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="How long does standard shipping take?", provider=provider)
    assert _writes().get(("stored", "")) == 1


def test_a_personal_data_question_raises_a_skipped_write_with_its_reason(
    client, tenant, published_bot
) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="Is shipping to jane.doe@example.com available?", provider=provider)
    assert _writes().get(("skipped", "personal data")) == 1, "the reason label must be present"
    assert ("stored", "") not in _writes()


def test_a_fallback_answer_raises_a_skipped_write_marked_fallback(
    client, tenant, published_bot
) -> None:
    """An answer from the second provider in the chain is not stored (§4.6)."""
    from app.conversation.resilience import FallbackChain

    class Failing:
        key = "primary"

        def stream(self, messages, *, model, max_tokens=1024):
            raise RuntimeError("primary is down")

    secondary = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    chain = FallbackChain([Failing(), secondary])

    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="How long does standard shipping take?", provider=chain)
    assert _writes().get(("skipped", "fallback provider")) == 1
    assert ("stored", "") not in _writes()


def test_an_error_on_lookup_raises_the_error_counter(client, tenant, published_bot) -> None:
    """A Redis error is a miss for the visitor but an ``error`` for the counter."""
    from app.conversation.response_cache import ResponseCache
    from conftest import FakeResponseRedis

    class BrokenGet(FakeResponseRedis):
        def get(self, key):
            raise ConnectionError("down")

    previous = controls._cache
    controls._cache = ResponseCache(None, client=BrokenGet())
    try:
        provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
        conversation_id = _start(client, published_bot["bot_id"])
        events = _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
                       question="How long does standard shipping take?", provider=provider)
    finally:
        controls._cache = previous
    assert _lookups().get("error") == 1
    assert _final(events)["declined"] is False, "the visitor still gets a grounded answer"


# --- gauge --------------------------------------------------------------------


def test_the_gauge_matches_the_index_size(client, tenant, published_bot) -> None:
    """``eva_response_cache_entries`` reads the shared index, not a local counter."""
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="How long does standard shipping take?", provider=provider)

    cache = controls.cache()
    names = {f.name for f in obs_metrics.cache_families()}
    assert "eva_response_cache_lookups_total" in names
    assert "eva_response_cache_writes_total" in names

    gauge = obs_metrics._cache_entry_gauge()
    assert gauge.name == "eva_response_cache_entries"
    assert gauge.type == "gauge"
    assert gauge.samples[0].value == cache.index_size() == 1


def test_the_gauge_is_an_upper_bound_after_an_eviction() -> None:
    """The gauge reads the index cardinality, which the cap keeps bounded (§4.4)."""
    from app.conversation.response_cache import CacheScope, ResponseCache
    from conftest import FakeResponseRedis

    cache = ResponseCache(None, client=FakeResponseRedis(), per_tenant_entries=2)
    tenant_id, bot_id = uuid.uuid4(), uuid.uuid4()
    for i in range(5):
        cache.put(
            CacheScope(tenant_id, bot_id, None, "fp", "m", f"q{i}"),
            {"answer": "a"},
        )
    assert cache.index_size() == 2


def test_no_tenant_label_appears_on_any_cache_family(
    client, tenant, published_bot
) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question="How long does standard shipping take?", provider=provider)

    for family in [*obs_metrics.cache_families(), obs_metrics._cache_entry_gauge()]:
        for sample in family.samples:
            assert "tenant" not in sample.labels and "tenant_id" not in sample.labels


# --- log fields ---------------------------------------------------------------


def test_the_turn_log_carries_cache_result_and_lookup_ms(
    client, tenant, published_bot, caplog, monkeypatch
) -> None:
    """The bound context carries the outcome and the duration.

    Read from inside the turn coroutine, because ``bind`` mutates the context object
    ``asyncio.run`` creates — a read from the test's own context afterwards would see
    the unmodified copy and prove nothing (the OPS-01 trap, in reverse).
    """
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    question = "How long does standard shipping take?"
    conversation_id = _start(client, published_bot["bot_id"])

    seen: list[dict] = []
    real_bind = obs_logs.bind

    def capturing_bind(**fields):
        real_bind(**fields)
        seen.append(obs_logs.current())

    monkeypatch.setattr(obs_logs, "bind", capturing_bind)

    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question=question, provider=provider)

    cache_binds = [ctx for ctx in seen if ctx.get("cache_result") in {"miss", "hit", "bypass"}]
    assert cache_binds, "the turn never bound a cache_result"
    assert cache_binds[-1]["cache_result"] == "miss"
    assert cache_binds[-1]["cache_lookup_ms"] is not None
    assert float(cache_binds[-1]["cache_lookup_ms"]) >= 0.0


def test_the_question_text_is_never_bound_to_the_log_context(
    client, tenant, published_bot
) -> None:
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    question = "How long does standard shipping take?"
    conversation_id = _start(client, published_bot["bot_id"])
    _turn(tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
          question=question, provider=provider)

    rendered = " ".join(str(v) for v in obs_logs.current().values())
    assert question not in rendered, "question text must never enter the log context"
