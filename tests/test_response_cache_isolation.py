"""M8 / WP-53: SEC-17 — isolation and freshness proofs for the response cache.

Authority: ``docs/RESPONSE-CACHE-BRIEF.md`` §4.11 (``Data safety``), §4.10's last
bullet ("correctness does not depend on any of these calls; a knowledge-set or
fingerprint change makes an entry unreachable by key. This must be tested with the
purge out of the way") and the WP-53 bullets of §8.

Every test here is written to fail if its guard is broken. The distinguishing case
from WP-52 is **freshness with the purge out of the way**: the key must change on a
knowledge-set, instructions, threshold or model change *even when nothing purges the
Redis index*, because a purge that fails (or a publish that races an in-flight write)
must not leave a stale answer reachable. The scope is what makes that true; the purge
only reclaims memory.

The suite has no Redis service; ``conftest.fake_response_cache`` points
``controls.cache()`` at an in-memory store for every test.
"""

from __future__ import annotations

import asyncio
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.conversation import controls
from app.conversation import service as conversation
from app.conversation.response_cache import ResponseCache
from app.retrieval.embedding import HashingEmbedder

from test_conversation import (  # noqa: F401 - fixtures used by pytest
    FakeProvider,
    _admin,
    _bot_id,
    _start,
    client,
    published_bot,
    stub_embedder,
    tenant,
)
from conftest import FakeResponseRedis


PASSWORD = "correct-horse-battery"


# --- helpers -----------------------------------------------------------------


def _final(events):
    return [p for e, p in events if e == conversation.EVENT_FINAL][-1]


def _run_turn_with(cache, *, tenant_id, conversation_id, question, provider, cache_scope=None):
    """Drive one turn in-process with the fake provider, using ``cache``."""
    from app.db.session import tenant_session

    previous = controls._cache
    controls._cache = cache
    try:
        with tenant_session(uuid.UUID(tenant_id)) as session:
            events = []

            async def collect():
                async for item in conversation.turn_events(
                    session,
                    tenant_id=uuid.UUID(tenant_id),
                    conversation_id=uuid.UUID(conversation_id),
                    question=question,
                    embedder=HashingEmbedder(dimension=1024),
                    provider=provider,
                ):
                    events.append(item)

            asyncio.run(collect())
        return events
    finally:
        controls._cache = previous


def _seed_corpus(
    conn, tenant_id, *, title: str, body: str, threshold: float = 0.05, bot_id=None
):
    """Insert one document/version with a single chunk and publish it via a set.

    ``bot_id`` defaults to the tenant's only bot. The vector is added by the caller
    (``_upsert``), because it needs the same ``HashingEmbedder`` the turn uses.
    """
    from conftest import seed_knowledge_set

    if bot_id is None:
        bot_id = conn.execute(
            "SELECT id FROM bots WHERE tenant_id = %s", (str(tenant_id),)
        ).fetchone()[0]

    source_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO knowledge_sources (id, tenant_id, type) VALUES (%s,%s,'faq')",
        (str(source_id), str(tenant_id)),
    )
    document_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO documents (id, tenant_id, source_id, title, uri)"
        " VALUES (%s,%s,%s,%s,'https://example.test/doc')",
        (str(document_id), str(tenant_id), str(source_id), title),
    )
    version_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_no,"
        " content_hash, status) VALUES (%s,%s,%s,1,%s,'ready')",
        (str(version_id), str(tenant_id), str(document_id), f"h-{version_id.hex[:8]}"),
    )
    chunk_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO chunks (id, tenant_id, document_version_id, ordinal, text, metadata)"
        " VALUES (%s,%s,%s,0,%s,'{\"section\": \"S\"}'::jsonb)",
        (str(chunk_id), str(tenant_id), str(version_id), body),
    )
    conn.execute(
        "UPDATE bots SET confidence_threshold = %s WHERE id = %s",
        (threshold, str(bot_id)),
    )
    return version_id, chunk_id


def _upsert(tenant_id, rows: list[tuple[uuid.UUID, uuid.UUID, str]], db: str) -> None:
    """Load vectors for ``(chunk_id, version_id, text)`` rows through the real store."""
    from sqlalchemy import create_engine

    from app.config import TENANT_SETTING
    from app.db.session import make_session_factory
    from app.db.vector_store import PgVectorStore, VectorRecord
    from conftest import APP_PASSWORD, APP_USER, PG_HOST, PG_PORT

    engine = create_engine(
        f"postgresql+psycopg://{APP_USER}:{APP_PASSWORD}@{PG_HOST}:{PG_PORT}/{db}"
    )
    embedder = HashingEmbedder(dimension=1024)
    factory = make_session_factory(engine)
    with factory() as session:
        session.info[TENANT_SETTING] = str(tenant_id)
        store = PgVectorStore(session, dimension=1024)
        store.upsert(
            uuid.UUID(str(tenant_id)),
            [
                VectorRecord(
                    chunk_id=cid,
                    document_version_id=vid,
                    text=body,
                    embedding=embedder.embed([body])[0],
                )
                for cid, vid, body in rows
            ],
        )
        session.commit()
    engine.dispose()


def _register(client: TestClient, name: str) -> tuple[dict, str]:
    """Register a tenant and return ``(body, session_cookie)``."""
    email = f"iso-{uuid.uuid4().hex[:10]}@example.test"
    body = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": PASSWORD, "tenant_name": name},
    ).json()
    client.cookies.clear()
    login = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    token = next(
        h.split("eva_session=", 1)[1].split(";", 1)[0]
        for h in login.headers.get_list("set-cookie")
        if h.startswith("eva_session=")
    )
    client.cookies.set("eva_session", token)
    return body, token


# --- §4.11 tenant isolation ---------------------------------------------------


def test_two_tenants_asking_the_identical_question_hold_separate_entries(
    client, migrated_db
) -> None:
    """The same question from tenant B must be generated fresh and stored privately.

    Tenant A's answer is already in the cache when B asks. If the key omitted the
    tenant, B would serve A's answer; this asserts it does not, and that each
    tenant's store holds only its own entry.
    """
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")
    question = "How long does standard shipping take?"

    # Tenant A: register, seed a published document, ask once (a miss → stored).
    tenant_a, token_a = _register(client, "Iso A")
    bot_a = _bot_id(migrated_db, tenant_a["tenant_id"])
    with psycopg.connect(_admin(migrated_db)) as conn:
        from conftest import seed_knowledge_set

        version_id, chunk_id = _seed_corpus(
            conn, tenant_a["tenant_id"], title="Shipping", body="Standard shipping takes 3-5 business days."
        )
        seed_knowledge_set(conn, tenant_a["tenant_id"], str(bot_a), [version_id])
        conn.commit()
    _upsert(tenant_a["tenant_id"], [(chunk_id, version_id, "Standard shipping takes 3-5 business days.")], migrated_db)

    conv_a = _start(client, str(bot_a))
    events_a = _run_turn_with(
        controls.cache(), tenant_id=tenant_a["tenant_id"], conversation_id=conv_a,
        question=question, provider=provider,
    )
    assert not _final(events_a).get("cached"), "A's first ask is a miss"

    # Tenant B: its own published document with the SAME body, so a shared key would
    # make B a hit and hide the leak. B must miss and generate.
    tenant_b, token_b = _register(client, "Iso B")
    bot_b = _bot_id(migrated_db, tenant_b["tenant_id"])
    with psycopg.connect(_admin(migrated_db)) as conn:
        from conftest import seed_knowledge_set

        version_b, chunk_b = _seed_corpus(
            conn, tenant_b["tenant_id"], title="Shipping", body="Standard shipping takes 3-5 business days."
        )
        seed_knowledge_set(conn, tenant_b["tenant_id"], str(bot_b), [version_b])
        conn.commit()
    _upsert(tenant_b["tenant_id"], [(chunk_b, version_b, "Standard shipping takes 3-5 business days.")], migrated_db)

    calls_before = len(provider.requests)
    conv_b = _start(client, str(bot_b))
    events_b = _run_turn_with(
        controls.cache(), tenant_id=tenant_b["tenant_id"], conversation_id=conv_b,
        question=question, provider=provider,
    )
    assert not _final(events_b).get("cached"), "B must not be served A's cached answer"
    assert len(provider.requests) > calls_before, "B's answer must be generated, not shared"

    # Each tenant's store holds exactly one entry, its own: every stored key embeds
    # exactly one tenant id, the tenant that asked. A shared key would put one entry
    # under both, or read B's answer from A's key.
    cache = controls.cache()
    names = [n.decode() if isinstance(n, bytes) else n for n in cache._client.store]
    a_keys = [n for n in names if str(tenant_a["tenant_id"]) in n]
    b_keys = [n for n in names if str(tenant_b["tenant_id"]) in n]
    assert len(a_keys) == 1, "tenant A holds exactly its own entry"
    assert len(b_keys) == 1, "tenant B holds exactly its own entry"
    assert not any(str(tenant_b["tenant_id"]) in n for n in a_keys)
    assert not any(str(tenant_a["tenant_id"]) in n for n in b_keys)


# --- §4.11 bot isolation within a tenant -------------------------------------


def test_two_bots_in_one_tenant_never_return_each_others_answers(
    client, tenant, migrated_db, stub_embedder
) -> None:
    """The bot id is in the key, so a second bot's answer is never the first's."""
    from conftest import seed_knowledge_set

    tenant_id = tenant["tenant_id"]
    bot_one = _bot_id(migrated_db, tenant_id)
    bot_two = uuid.uuid4()
    with psycopg.connect(_admin(migrated_db)) as conn:
        conn.execute(
            "INSERT INTO bots (id, tenant_id, public_id, name, confidence_threshold)"
            " VALUES (%s,%s,%s,'Second',0.05)",
            (str(bot_two), tenant_id, f"bot_{bot_two.hex[:20]}"),
        )
        v1, c1 = _seed_corpus(conn, tenant_id, title="One", body="Standard shipping takes 1 business day.", bot_id=str(bot_one))
        seed_knowledge_set(conn, tenant_id, str(bot_one), [v1])
        v2, c2 = _seed_corpus(conn, tenant_id, title="Two", body="Standard shipping takes 9 business days.", bot_id=str(bot_two))
        seed_knowledge_set(conn, tenant_id, str(bot_two), [v2])
        conn.commit()
    _upsert(tenant_id, [(c1, v1, "Standard shipping takes 1 business day."), (c2, v2, "Standard shipping takes 9 business days.")], migrated_db)

    provider = FakeProvider(reply="Bot one says: 1 day.")
    question = "How long does standard shipping take?"
    conv_one = _start(client, str(bot_one))
    events_one = _run_turn_with(
        controls.cache(), tenant_id=tenant_id, conversation_id=conv_one,
        question=question, provider=provider,
    )
    answer_one = "".join(p["text"] for e, p in events_one if e == conversation.EVENT_TOKEN)

    calls_before = len(provider.requests)
    provider.reply = "Bot two says: 9 days."
    conv_two = _start(client, str(bot_two))
    events_two = _run_turn_with(
        controls.cache(), tenant_id=tenant_id, conversation_id=conv_two,
        question=question, provider=provider,
    )
    final_two = _final(events_two)
    answer_two = "".join(p["text"] for e, p in events_two if e == conversation.EVENT_TOKEN)

    assert not final_two.get("cached"), "the second bot must not read the first bot's entry"
    assert len(provider.requests) > calls_before
    assert answer_two != answer_one


# --- freshness with the purge out of the way ---------------------------------


def _published_question_then_mutate(
    client, migrated_db, *, mutate, question="How long does standard shipping take?"
):
    """Ask once (store), mutate a key component in the DB with NO purge, ask again.

    Returns ``(first_cached, second_cached, first_answer, second_answer)``. The
    cache is a fresh in-memory instance that is *never* purged, so the second ask is
    a hit only if the mutation failed to change the key.
    """
    provider = FakeProvider(reply="FIRST-ANSWER.")
    tenant_info, _ = _register(client, "Fresh")
    tenant_id = tenant_info["tenant_id"]
    bot_id = _bot_id(migrated_db, tenant_id)
    with psycopg.connect(_admin(migrated_db)) as conn:
        from conftest import seed_knowledge_set

        version_id, chunk_id = _seed_corpus(
            conn, tenant_id, title="Shipping", body="Standard shipping takes 3-5 business days."
        )
        seed_knowledge_set(conn, tenant_id, str(bot_id), [version_id])
        conn.commit()
    _upsert(tenant_id, [(chunk_id, version_id, "Standard shipping takes 3-5 business days.")], migrated_db)

    cache = ResponseCache(None, client=FakeResponseRedis())

    conv_one = _start(client, str(bot_id))
    first = _run_turn_with(cache, tenant_id=tenant_id, conversation_id=conv_one,
                           question=question, provider=provider)
    first_cached = bool(_final(first).get("cached"))
    first_answer = "".join(p["text"] for e, p in first if e == conversation.EVENT_TOKEN)

    # The mutation, in the database, with the purge NOT called.
    mutate(migrated_db, tenant_id, str(bot_id))

    provider.reply = "SECOND-ANSWER."
    conv_two = _start(client, str(bot_id))
    second = _run_turn_with(cache, tenant_id=tenant_id, conversation_id=conv_two,
                            question=question, provider=provider)
    second_cached = bool(_final(second).get("cached"))
    second_answer = "".join(p["text"] for e, p in second if e == conversation.EVENT_TOKEN)
    return cache, first_cached, second_cached, first_answer, second_answer


def test_a_changed_knowledge_set_makes_the_old_entry_unreachable(client, migrated_db) -> None:
    """A new knowledge set changes the key, so a stale answer is not served.

    The purge is deliberately not called; correctness must rest on the scope.
    """
    from conftest import seed_knowledge_set

    def mutate(db, tenant_id, bot_id):
        with psycopg.connect(_admin(db)) as conn:
            v, c = _seed_corpus(conn, tenant_id, title="New", body="Shipping now takes 10 days.", bot_id=bot_id)
            seed_knowledge_set(conn, tenant_id, bot_id, [v])  # re-points the bot
            conn.commit()
        _upsert(tenant_id, [(c, v, "Shipping now takes 10 days.")], db)

    _cache, first_cached, second_cached, first_answer, second_answer = _published_question_then_mutate(
        client, migrated_db, mutate=mutate
    )
    assert first_cached is False
    assert second_cached is False, "a changed knowledge set must miss, purge or not"
    assert second_answer != first_answer, "the visitor gets a newly generated answer"


def test_a_changed_instructions_make_the_old_entry_unreachable(client, migrated_db) -> None:
    def mutate(db, tenant_id, bot_id):
        with psycopg.connect(_admin(db)) as conn:
            conn.execute(
                "UPDATE bots SET instructions = %s WHERE id = %s",
                ("Always answer in French.", bot_id),
            )
            conn.commit()

    _cache, first_cached, second_cached, first_answer, second_answer = _published_question_then_mutate(
        client, migrated_db, mutate=mutate
    )
    assert first_cached is False
    assert second_cached is False, "the fingerprint must move with the instructions"


def test_a_changed_threshold_makes_the_old_entry_unreachable(client, migrated_db) -> None:
    def mutate(db, tenant_id, bot_id):
        with psycopg.connect(_admin(db)) as conn:
            conn.execute(
                "UPDATE bots SET confidence_threshold = 0.9 WHERE id = %s", (bot_id,)
            )
            conn.commit()

    _cache, first_cached, second_cached, first_answer, second_answer = _published_question_then_mutate(
        client, migrated_db, mutate=mutate
    )
    assert first_cached is False
    # With the floor at 0.9 the same question now declines; either way it is not a hit.
    assert second_cached is False, "the fingerprint must move with the threshold"


def test_a_changed_model_makes_the_old_entry_unreachable(client, migrated_db) -> None:
    """A model is part of the scope, so the same question under a new model misses."""

    def mutate(db, tenant_id, bot_id):
        # No DB change: the model is passed to the turn, not stored on the bot. Handled
        # below by re-running with a different model.
        return None

    provider = FakeProvider(reply="FIRST-ANSWER.")
    tenant_info, _ = _register(client, "ModelChange")
    tenant_id = tenant_info["tenant_id"]
    bot_id = _bot_id(migrated_db, tenant_id)
    with psycopg.connect(_admin(migrated_db)) as conn:
        from conftest import seed_knowledge_set

        version_id, chunk_id = _seed_corpus(
            conn, tenant_id, title="Shipping", body="Standard shipping takes 3-5 business days."
        )
        seed_knowledge_set(conn, tenant_id, str(bot_id), [version_id])
        conn.commit()
    _upsert(tenant_id, [(chunk_id, version_id, "Standard shipping takes 3-5 business days.")], migrated_db)

    cache = ResponseCache(None, client=FakeResponseRedis())
    question = "How long does standard shipping take?"

    conv_one = _start(client, str(bot_id))
    first = _run_turn_model(cache, tenant_id=tenant_id, conversation_id=conv_one,
                            question=question, provider=provider, model="model-a")
    assert not _final(first).get("cached")

    provider.reply = "SECOND-ANSWER."
    conv_two = _start(client, str(bot_id))
    second = _run_turn_model(cache, tenant_id=tenant_id, conversation_id=conv_two,
                             question=question, provider=provider, model="model-b")
    assert not _final(second).get("cached"), "a model change must miss"
    assert "".join(p["text"] for e, p in second if e == conversation.EVENT_TOKEN).startswith("SECOND")


def _run_turn_model(cache, *, tenant_id, conversation_id, question, provider, model):
    from app.db.session import tenant_session

    previous = controls._cache
    controls._cache = cache
    try:
        with tenant_session(uuid.UUID(tenant_id)) as session:
            events = []

            async def collect():
                async for item in conversation.turn_events(
                    session, tenant_id=uuid.UUID(tenant_id),
                    conversation_id=uuid.UUID(conversation_id), question=question,
                    embedder=HashingEmbedder(dimension=1024), provider=provider, model=model,
                ):
                    events.append(item)

            asyncio.run(collect())
        return events
    finally:
        controls._cache = previous


# --- §4.10 publish purges the tenant in Redis --------------------------------


def test_publish_clears_the_tenants_redis_entries(client, tenant, migrated_db) -> None:
    """The publish route calls ``purge_tenant``; the tenant's store is emptied.

    This is the memory-reclamation half. The correctness half (a new set makes the
    entry unreachable) is the freshness test above; this one asserts the route
    actually calls the purge, which a scope-only design would let rot.
    """
    from conftest import seed_knowledge_set

    cache = controls.cache()
    tenant_id = tenant["tenant_id"]
    bot_id = _bot_id(migrated_db, tenant_id)
    ctx = {
        "bot_id": uuid.UUID(bot_id), "name": "Acme", "instructions": "Be brief.",
        "confidence_threshold": 0.05, "suggestion_settings": {}, "tenant_settings": {},
        "active_knowledge_set_id": None,
    }
    cache.put(
        conversation._cache_scope(ctx, tenant_id=uuid.UUID(tenant_id), question="q", model="m"),
        {"answer": "a"},
    )
    assert cache.get(
        conversation._cache_scope(ctx, tenant_id=uuid.UUID(tenant_id), question="q", model="m")
    ) is not None

    with psycopg.connect(_admin(migrated_db)) as conn:
        version_id, _chunk = _seed_corpus(conn, tenant_id, title="Doc", body="Body.", bot_id=bot_id)
        conn.commit()

    response = client.post(
        "/api/v1/knowledge/publish",
        json={"bot_id": bot_id, "version_id": str(version_id)},
    )
    assert response.status_code == 200, response.text

    assert cache.get(
        conversation._cache_scope(ctx, tenant_id=uuid.UUID(tenant_id), question="q", model="m")
    ) is None, "publish must purge the tenant's entries in Redis"


# --- §4.7 Redis failing on lookup: the visitor still gets an answer ----------


def test_a_redis_failure_on_lookup_still_answers(client, tenant, published_bot) -> None:
    """A cache that raises on ``get`` costs a hit, never the turn."""

    class ExplodingRedis(FakeResponseRedis):
        def get(self, key):
            raise ConnectionError("redis is down")

    broken = ResponseCache(None, client=ExplodingRedis())
    provider = FakeProvider(reply="Standard shipping takes 3-5 business days.")

    conversation_id = _start(client, published_bot["bot_id"])
    events = _run_turn_with(
        broken, tenant_id=tenant["tenant_id"], conversation_id=conversation_id,
        question="How long does standard shipping take?", provider=provider,
    )
    final = _final(events)
    assert final["declined"] is False
    assert not final.get("cached"), "a broken cache is a miss"
    answer = "".join(p["text"] for e, p in events if e == conversation.EVENT_TOKEN)
    assert answer, "the visitor still receives a grounded answer"
