"""M8: atomic budget reservation and usage recording on client disconnect.

Findings X-38460aa62a and X-22400c70ab. Two defects share one cause — a turn's cost
was only checked and only recorded on the happy path:

* ``check_budget`` read the month's ``usage_records`` and then let the turn call the
  provider. Two turns starting together both read the same total and both passed a
  budget that could afford one. The fix is a per-tenant advisory lock plus a committed
  claim in ``usage_reservations`` taken before the provider call, released (and
  replaced by the reported usage) once the turn settles.
* A client disconnecting closes the turn generator at the token yield; the ordinary
  post-stream write never ran, so the tokens already spent vanished from the ledger
  and the reservation would never be released. A ``finally`` settles an aborted turn
  in a fresh tenant session, without letting a failed write break the response.

The concurrency test uses real HTTP connections to the real app: one turn is held
inside its provider (and has committed its claim) while a second turn starts.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid

os.environ.setdefault("ARGON2_MEMORY_KIB", "32")
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import psycopg
import pytest
from conftest import _admin_dsn, app_dsn

from app.conversation import controls
from app.conversation import service as conversation
from app.conversation.llm import CompletionChunk
from app.retrieval.embedding import HashingEmbedder

from test_conversation import (  # noqa: F401 - fixtures used by pytest
    FakeProvider,
    _run_turn,
    _start,
    client,
    published_bot,
    stub_embedder,
    tenant,
)

CANARY = "CANARY-budget-reservation-question"


def _budget(migrated_db: str, tenant_id: str, units: int) -> None:
    """Set the tenant's monthly budget directly (the owner connection, as tests do)."""
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "UPDATE tenants SET settings = coalesce(settings, '{}'::jsonb)"
            " || jsonb_build_object('monthly_token_budget', %s) WHERE id = %s",
            (units, tenant_id),
        )
        conn.commit()


def _reservations(migrated_db: str, tenant_id: str) -> list[tuple]:
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        return conn.execute(
            "SELECT reserved_units FROM usage_reservations WHERE tenant_id = %s",
            (tenant_id,),
        ).fetchall()


def _usage_total(migrated_db: str, tenant_id: str) -> int:
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        return conn.execute(
            "SELECT coalesce(sum(units), 0) FROM usage_records"
            " WHERE tenant_id = %s AND kind = 'chat'",
            (tenant_id,),
        ).fetchone()[0]


# --- reservation is atomic under concurrency --------------------------------


def test_two_concurrent_turns_cannot_both_pass_a_budget_that_affords_one(
    client, tenant, published_bot, migrated_db
) -> None:
    """The defect X-38460aa62a names: a read-then-spend check lets both turns in.

    The first turn signals from inside its provider — after its claim has been
    committed — and waits there while the second turn runs. With one turn's maximum
    cost as the whole budget, the second must be refused ``budget_exceeded`` before
    its provider is called. A ``check_budget`` that merely read the ledger would let
    both through, because neither has recorded usage yet.
    """
    tenant_id = tenant["tenant_id"]
    # One turn's worst case is prompt tokens + MAX_OUTPUT_TOKENS; afford exactly one.
    _budget(migrated_db, tenant_id, controls.MAX_OUTPUT_TOKENS + 1500)

    entered = threading.Event()
    release = threading.Event()

    class BlockingProvider(FakeProvider):
        def stream(self, messages, *, model, max_tokens=1024):
            entered.set()
            release.wait(timeout=10)
            return FakeProvider.stream(self, messages, model=model, max_tokens=max_tokens)

    first = _start(client, published_bot["bot_id"])
    first_result: dict = {}

    def run_first() -> None:
        first_result["events"] = _run_turn(
            client,
            tenant_id=tenant_id,
            conversation_id=first,
            question="How long does standard shipping take?",
            provider=BlockingProvider(reply="3-5 days."),
        )

    t = threading.Thread(target=run_first)
    t.start()
    assert entered.wait(timeout=15), "the first turn never reached its provider"
    try:
        # The first turn is inside its provider: its claim must be committed and
        # visible to a second session, not still in an uncommitted transaction.
        claims = _reservations(migrated_db, tenant_id)
        assert len(claims) == 1 and claims[0][0] > 0, claims

        second_provider = FakeProvider(reply="1-2 days.")
        second = _start(client, published_bot["bot_id"])
        second_events = _run_turn(
            client,
            tenant_id=tenant_id,
            conversation_id=second,
            question="How long does expedited shipping take?",
            provider=second_provider,
        )
        assert second_events[0][0] == "error", second_events
        assert second_events[0][1]["code"] == "budget_exceeded", second_events
        assert second_provider.requests == [], "a refused turn must not call the provider"
    finally:
        release.set()
        t.join(timeout=30)

    assert first_result["events"][-1][0] == "final", first_result["events"]
    assert _reservations(migrated_db, tenant_id) == [], (
        "a settled turn must release its reservation"
    )


def test_a_refused_reserve_leaves_no_claim_and_a_granted_one_commits(
    migrated_db: str, tenant_ids: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """``reserve_budget`` in isolation: the boundary bits are exact, not approximate."""
    from app.db.session import tenant_session

    tenant_a, _ = tenant_ids
    _budget(migrated_db, str(tenant_a), 2000)

    with tenant_session(tenant_a) as session:
        claimed = controls.reserve_budget(
            session, tenant_id=tenant_a, conversation_id=None, estimated_units=1200
        )
        session.commit()

    with tenant_session(tenant_a) as session:
        # 1200 of 2000 is claimed, so another 1200 does not fit while the first lives.
        with pytest.raises(controls.BudgetExceeded) as exc:
            controls.reserve_budget(
                session, tenant_id=tenant_a, conversation_id=None, estimated_units=1200
            )
        assert exc.value.used == 1200
        assert exc.value.budget == 2000
    assert len(_reservations(migrated_db, str(tenant_a))) == 1

    with tenant_session(tenant_a) as session:
        controls.release_budget(session, tenant_id=tenant_a, reservation_id=claimed)
        session.commit()
    with tenant_session(tenant_a) as session:
        again = controls.reserve_budget(
            session, tenant_id=tenant_a, conversation_id=None, estimated_units=1200
        )
        session.commit()
    assert again is not None


def test_stale_reservations_are_dropped_and_do_not_hold_the_budget(
    migrated_db: str, tenant_ids: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """Crash recovery: a claim that outlived the TTL neither counts nor survives."""
    from app.db.session import tenant_session

    tenant_a, _ = tenant_ids
    _budget(migrated_db, str(tenant_a), 2000)
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "INSERT INTO usage_reservations (tenant_id, reserved_units, created_at)"
            " VALUES (%s, 2000, now() - make_interval(secs => %s))",
            (str(tenant_a), controls.RESERVATION_TTL_SECONDS + 60),
        )
        conn.commit()

    with tenant_session(tenant_a) as session:
        reserved = controls.reserve_budget(
            session, tenant_id=tenant_a, conversation_id=None, estimated_units=1000
        )
        session.commit()

    assert reserved is not None, "an expired claim must not block a new turn"
    rows = _reservations(migrated_db, str(tenant_a))
    assert len(rows) == 1, "the stale row is purged, not merely ignored"
    assert rows[0][0] == 1000


# --- disconnect records usage -----------------------------------------------


def test_aclosed_stream_records_usage_and_releases_the_reservation(
    client, tenant, published_bot, migrated_db
) -> None:
    """X-22400c70ab: GeneratorExit at the token yield must still settle the turn.

    Drive ``turn_events`` directly, pull one token, then ``aclose()`` — what an SSE
    disconnect does. The provider reports no usage frame, so the estimator is used;
    the ledger must hold a row and the reservation must be gone.
    """
    from app.db.session import tenant_session

    tenant_id = tenant["tenant_id"]
    conversation_id = _start(client, published_bot["bot_id"])
    before = _usage_total(migrated_db, tenant_id)

    class SlowProvider(FakeProvider):
        async def _chunks(self):
            for word in self.reply.split(" "):
                yield CompletionChunk(text=word + " ")

    async def scenario() -> list:
        with tenant_session(uuid.UUID(tenant_id)) as session:
            generator = conversation.turn_events(
                session,
                tenant_id=uuid.UUID(tenant_id),
                conversation_id=uuid.UUID(conversation_id),
                question="How long does standard shipping take?",
                embedder=HashingEmbedder(dimension=1024),
                provider=SlowProvider(reply="Standard shipping takes 3-5 days."),
            )
            events = []
            async for event, payload in generator:
                events.append((event, payload))
                if event == conversation.EVENT_TOKEN:
                    await generator.aclose()
                    break
            return events

    events = asyncio.run(scenario())
    assert events and events[0][0] == conversation.EVENT_TOKEN

    after = _usage_total(migrated_db, tenant_id)
    assert after > before, "an aborted stream must still charge the ledger"
    assert _reservations(migrated_db, tenant_id) == [], (
        "an aborted stream must release its reservation"
    )


def test_an_aborted_stream_that_received_a_usage_frame_stores_it_verbatim(
    client, tenant, published_bot, migrated_db
) -> None:
    """The provider's own counts win over the estimator even on a disconnect."""
    from app.db.session import tenant_session

    tenant_id = tenant["tenant_id"]
    conversation_id = _start(client, published_bot["bot_id"])

    class ReportingThenHang(FakeProvider):
        async def _chunks(self):
            yield CompletionChunk(text="first ")
            yield CompletionChunk(
                text="", prompt_tokens=432, completion_tokens=77
            )
            yield CompletionChunk(text="never reached ")

    async def scenario() -> None:
        with tenant_session(uuid.UUID(tenant_id)) as session:
            generator = conversation.turn_events(
                session,
                tenant_id=uuid.UUID(tenant_id),
                conversation_id=uuid.UUID(conversation_id),
                question="How long does standard shipping take?",
                embedder=HashingEmbedder(dimension=1024),
                provider=ReportingThenHang(),
            )
            async for event, payload in generator:
                if event == conversation.EVENT_TOKEN and payload["text"] == "never reached ":
                    await generator.aclose()
                    break

    asyncio.run(scenario())

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        units = conn.execute(
            "SELECT units FROM usage_records"
            " WHERE tenant_id = %s AND kind = 'chat' ORDER BY created_at DESC LIMIT 1",
            (tenant_id,),
        ).fetchone()
    assert units is not None and units[0] == 432 + 77, units


def test_normal_turn_is_unchanged_and_never_leaves_a_reservation(
    client, tenant, published_bot, migrated_db
) -> None:
    """The happy path records once, releases the claim, and returns the same `final`."""
    tenant_id = tenant["tenant_id"]
    conversation_id = _start(client, published_bot["bot_id"])
    before = _usage_total(migrated_db, tenant_id)

    events = _run_turn(
        client,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        question="How long does standard shipping take?",
        provider=FakeProvider(reply="3-5 days."),
    )
    final = [p for e, p in events if e == conversation.EVENT_FINAL][-1]
    assert final["degraded"] is False
    assert final["usage"]["prompt_tokens"] > 0
    assert final["usage"]["completion_tokens"] > 0
    assert _reservations(migrated_db, tenant_id) == []
    assert _usage_total(migrated_db, tenant_id) - before == (
        final["usage"]["prompt_tokens"] + final["usage"]["completion_tokens"]
    ), "the reservation must not be counted twice"


def test_a_degraded_turn_releases_the_reservation_and_records_no_usage(
    client, tenant, published_bot, migrated_db
) -> None:
    """A provider that fails before any token must not leak the claim."""
    tenant_id = tenant["tenant_id"]
    conversation_id = _start(client, published_bot["bot_id"])
    before = _usage_total(migrated_db, tenant_id)

    failed = FakeProvider()
    failed.fail = True
    events = _run_turn(
        client,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        question="How long does standard shipping take?",
        provider=failed,
    )
    assert events[-1][1]["degraded"] is True
    assert _reservations(migrated_db, tenant_id) == []
    assert _usage_total(migrated_db, tenant_id) == before


def test_a_failed_settle_write_does_not_break_the_aborted_stream(
    client, tenant, published_bot, migrated_db, monkeypatch
) -> None:
    """The write in the finally must never raise into a closing consumer."""
    from app.db.session import tenant_session

    tenant_id = tenant["tenant_id"]
    conversation_id = _start(client, published_bot["bot_id"])

    def explode(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(conversation, "_settle_aborted_turn", explode)

    async def scenario() -> None:
        with tenant_session(uuid.UUID(tenant_id)) as session:
            generator = conversation.turn_events(
                session,
                tenant_id=uuid.UUID(tenant_id),
                conversation_id=uuid.UUID(conversation_id),
                question="How long does standard shipping take?",
                embedder=HashingEmbedder(dimension=1024),
                provider=FakeProvider(reply="3-5 days."),
            )
            async for event, _payload in generator:
                if event == conversation.EVENT_TOKEN:
                    await generator.aclose()
                    break

    asyncio.run(scenario())  # no exception escapes aclose()


# --- RLS and schema ----------------------------------------------------------


def test_usage_reservations_is_tenant_isolated(
    migrated_db: str, tenant_ids: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """The new table has the same fail-closed RLS policy as every tenant table."""
    tenant_a, tenant_b = tenant_ids
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "INSERT INTO usage_reservations (tenant_id, reserved_units)"
            " VALUES (%s, 500), (%s, 600)",
            (str(tenant_a), str(tenant_b)),
        )
        conn.commit()

    with psycopg.connect(app_dsn(migrated_db)) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_a),))
        rows = conn.execute(
            "SELECT tenant_id, reserved_units FROM usage_reservations"
        ).fetchall()
    assert rows == [(tenant_a, 500)], rows

    with psycopg.connect(app_dsn(migrated_db)) as conn:
        total = conn.execute("SELECT count(*) FROM usage_reservations").fetchone()[0]
    assert total == 0, "rows visible without a tenant context"

    with psycopg.connect(app_dsn(migrated_db)) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_a),))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO usage_reservations (tenant_id, reserved_units)"
                " VALUES (%s, 100)",
                (str(tenant_b),),
            )
        conn.rollback()


def test_usage_reservations_has_rls_enabled_and_forced(migrated_db: str) -> None:
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        enabled, forced = conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE relname = 'usage_reservations' AND relkind = 'r'"
        ).fetchone()
    assert enabled and forced
