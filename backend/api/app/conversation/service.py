"""The conversation turn loop (CONV-01..05, CONV-09, CONV-10).

One visitor question in, an ordered sequence of stream events out, with the
assistant's answer persisted alongside its citations and usage.

The ordering in ``turn_events`` is the product contract:

1. persist the visitor message — before retrieval, so a crash mid-turn still
   leaves the visitor's words in the transcript rather than losing them;
2. retrieve from the *published* pointer only (the pipeline has no other mode);
3. if the floor declined, emit the refusal and stop: **no completion is
   requested**. Asking a model to answer a question the retriever already
   rejected is an invitation to hallucinate;
4. otherwise stream the grounded completion, then persist it **with its
   citations** (CONV-05: a citation-free assistant row cannot be distinguished
   from an ungrounded answer during an incident review);
5. a provider failure degrades to the offline message plus handover, never an
   exception (CONV-13's contract, minus the fallback chain WP-13 adds).

Read-only is structural (CONV-10): nothing here calls anything but the LLM and
the database, and no tool definitions are ever constructed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.config import LLM_DEFAULT_MODEL, SESSION_TIMEOUT_SECONDS
from app.conversation import prompt as prompt_builder
from app.handover import service as handover
from app.conversation import controls
from app.conversation.response_cache import CacheScope, policy_fingerprint
from app.conversation import suggestions as suggestion_engine
from app.conversation.llm import ChatMessage, LlmProvider
from app.conversation.memory import load_history
from app.db import session as db_session
from app.ingestion.tokens import count_tokens
from app.retrieval import pipeline as retrieval
from app.retrieval import embedding
from app.retrieval import rerank
from app.retrieval.embedding import EmbeddingProvider
from app.retrieval.priority import source_weights
from app.observability import logs as obs_logs
from app.observability import metrics as obs_metrics
from app.observability import tracing
from app.security import injection

logger = logging.getLogger(__name__)

UNAVAILABLE_MESSAGE = (
    "I'm having trouble answering right now. I can pass your question to the team "
    "and someone will get back to you."
)

EVENT_TOKEN = "token"
EVENT_FINAL = "final"
EVENT_ERROR = "error"


@dataclass
class TurnResult:
    """Everything the SSE layer and the audit trail need after one turn."""

    visitor_message_id: UUID
    assistant_message_id: UUID | None = None
    declined: bool = False
    decline_reason: str | None = None
    answer: str = ""
    citations: list[dict] = field(default_factory=list)
    confidence: float = 0.0
    threshold: float = 0.0
    model: str | None = None
    usage: dict = field(default_factory=dict)
    degraded: bool = False


def _insert_message(
    session: Session,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    role: str,
    content: str,
    citations: list[dict] | None = None,
    suggestions: list[str] | None = None,
    model: str | None = None,
    latency_ms: int | None = None,
    confidence: float | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> UUID:
    return session.execute(
        text(
            """
            INSERT INTO messages (tenant_id, conversation_id, role, content, citations,
                                  suggestions, model, latency_ms, confidence,
                                  prompt_tokens, completion_tokens)
            VALUES (:tenant_id, :conversation_id, :role, :content,
                    CAST(:citations AS jsonb), CAST(:suggestions AS jsonb), :model,
                    :latency_ms, :confidence, :prompt_tokens, :completion_tokens)
            RETURNING id
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "conversation_id": str(conversation_id),
            "role": role,
            "content": content,
            "citations": json.dumps(citations) if citations else None,
            "suggestions": json.dumps(suggestions) if suggestions else None,
            "model": model,
            "latency_ms": latency_ms,
            "confidence": confidence,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    ).scalar_one()


def _idle_expired(context: dict) -> bool:
    """Has this conversation been idle past the timeout?

    ``last_activity_at`` is a timestamptz and the comparison is done by the database
    at read time, so this is a plain datetime subtraction; a NULL is treated as not
    expired because the column is NOT NULL with a default.
    """
    from datetime import datetime, timezone

    last = context.get("last_activity_at")
    if last is None:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last).total_seconds() > SESSION_TIMEOUT_SECONDS


def _close_idle(session: Session, *, tenant_id: UUID, conversation_id: UUID) -> None:
    session.execute(
        text(
            "UPDATE conversations SET status = 'closed', ended_at = now()"
            " WHERE id = :id AND tenant_id = :tenant_id AND status = 'active'"
        ),
        {"id": str(conversation_id), "tenant_id": str(tenant_id)},
    )
    session.commit()


def _touch(session: Session, *, tenant_id: UUID, conversation_id: UUID) -> None:
    """Advance ``last_activity_at``; CONV-09's timeout reads this column."""
    session.execute(
        text(
            "UPDATE conversations SET last_activity_at = now()"
            " WHERE id = :id AND tenant_id = :tenant_id"
        ),
        {"id": str(conversation_id), "tenant_id": str(tenant_id)},
    )


def conversation_context(
    session: Session, *, tenant_id: UUID, conversation_id: UUID
) -> dict:
    """Conversation status plus the bot settings the turn needs, in one query."""
    row = session.execute(
        text(
            """
            SELECT c.id AS conversation_id, c.status, c.visitor_session_id,
                   c.last_activity_at, b.id AS bot_id, b.name,
                   b.instructions, b.confidence_threshold, b.suggestion_settings,
                   b.active_knowledge_set_id,
                   t.settings AS tenant_settings
              FROM conversations c
              JOIN bots b ON b.id = c.bot_id
              JOIN tenants t ON t.id = c.tenant_id
             WHERE c.id = :conversation_id AND c.tenant_id = :tenant_id
            """
        ),
        {"conversation_id": str(conversation_id), "tenant_id": str(tenant_id)},
    ).mappings().first()
    return dict(row) if row else {}


# --- response cache helpers (M8 / §4.1, §4.3, §4.6) -------------------------

_PII_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# A run that starts with a digit or plus and continues through digits, spaces,
# dashes and brackets; flagged only if it holds 7+ digits. Deliberately generous —
# a long order number also matches, and that only means the turn is not cached.
_PII_PHONE_RUN = re.compile(r"\+?[\d][\d\s\-()]{5,}")


def _has_personal_data(text: str | None) -> bool:
    """True if ``text`` looks like it carries an email or a phone number (§4.6).

    A pattern, not a guarantee (the brief says so): a name or an address is not
    caught. Screening the answer as well as the question is the point — the answer
    is what gets stored.
    """
    if not text:
        return False
    if _PII_EMAIL.search(text):
        return True
    for match in _PII_PHONE_RUN.finditer(text):
        if sum(ch.isdigit() for ch in match.group()) >= 7:
            return True
    return False


def _cache_scope(context: dict, *, tenant_id: UUID, question: str, model: str) -> CacheScope:
    """The full identity of an answer (§4.1): tenant, bot, live set, fingerprint, model."""
    return CacheScope(
        tenant_id=tenant_id,
        bot_id=context["bot_id"],
        knowledge_set_id=context.get("active_knowledge_set_id"),
        fingerprint=policy_fingerprint(
            bot_name=context.get("name") or "",
            bot_instructions=context.get("instructions") or "",
            confidence_threshold=float(context.get("confidence_threshold") or 0.0),
            suggestion_settings=context.get("suggestion_settings"),
            tenant_settings=context.get("tenant_settings"),
        ),
        model=model,
        question=question,
    )


def _first_choice_key(provider: LlmProvider) -> str | None:
    """The first provider in a fallback chain, else the provider's own key (§4.6).

    A ``FallbackChain`` carries a list; a single provider is its own first choice. No
    new plumbing: the chain already holds its ordered providers.
    """
    chain = getattr(provider, "providers", None)
    if chain:
        return chain[0].key
    return getattr(provider, "key", None)


async def _follow_ups(
    provider: LlmProvider,
    *,
    settings: dict,
    model: str,
    question: str,
    answer: str,
    declined: bool,
    history: list | None = None,
) -> list[str]:
    """Dynamic chips for the turn, or the owner's curated list.

    A refusal does not get generated follow-ups: the honest next step after "I
    don't know" is handover or a rephrase, and a model asked to suggest questions
    from an answer it did not give will invent them. The owner's curated chips are
    still useful there, because they are questions the knowledge base can answer.
    """
    # Curated chips must not repeat a question the visitor already asked (or the
    # question just asked). Nothing left means no chips, not the same list again.
    asked = {question.strip().rstrip("?").lower()}
    for message in history or []:
        if message.role == "user":
            asked.add(message.content.strip().rstrip("?").lower())
    proactive = [q for q in settings["proactive"] if q.rstrip("?").lower() not in asked]
    if declined or not settings["dynamic"]:
        return proactive
    # The provider call is blocking; run it off the event loop so tokens already
    # sent to the visitor are not delayed behind a second round trip.
    return await asyncio.to_thread(
        suggestion_engine.generate,
        provider,
        model=model,
        question=question,
        answer=answer,
        fallback=proactive,
        history=history,
    )


async def turn_events(
    session: Session,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    question: str,
    embedder: EmbeddingProvider,
    provider: LlmProvider,
    model: str | None = None,
    reranker=None,
) -> AsyncIterator[tuple[str, dict]]:
    """One turn, wrapped in the ``conversation.turn`` trace span (OPS-02).

    A wrapper rather than instrumentation inside the loop: the turn is what §22
    traces, so its span must cover the generator's whole life including the gaps
    between yields, which is when the visitor is reading. The outcome attributes
    are read from the ``final`` event the loop already emits, so the trace cannot
    disagree with what the visitor was told.
    """
    with tracing.span(
        "conversation.turn",
        **{"tenant.id": str(tenant_id), "conversation.id": str(conversation_id)},
    ) as turn_span:
        inner = _turn_events(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            question=question,
            embedder=embedder,
            provider=provider,
            model=model,
            reranker=reranker,
        )
        try:
            async for event_name, payload in inner:
                if event_name == EVENT_FINAL:
                    tracing.set_attributes(
                        turn_span,
                        **{
                            "turn.declined": bool(payload.get("declined")),
                            "turn.degraded": bool(payload.get("degraded")),
                            "turn.model": payload.get("model"),
                            "turn.confidence": payload.get("confidence"),
                        },
                    )
                elif event_name == EVENT_ERROR:
                    tracing.set_attributes(turn_span, **{"turn.error": payload.get("code")})
                yield event_name, payload
        finally:
            # M8: a disconnect closes this wrapper at a yield. Python's `async for`
            # does not close the iterator it was consuming, so without this the inner
            # generator's finally (which records the aborted turn's usage and drops
            # the budget reservation) would wait for garbage collection instead of
            # running when the visitor leaves.
            await inner.aclose()


async def _turn_events(
    session: Session,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    question: str,
    embedder: EmbeddingProvider,
    provider: LlmProvider,
    model: str | None = None,
    reranker=None,
) -> AsyncIterator[tuple[str, dict]]:
    """Run one turn, yielding ``(event, payload)`` pairs.

    An async generator rather than a function returning a list, so the HTTP layer
    can forward tokens as they arrive. The session is passed in and used
    synchronously: the caller's dependency already supplied a tenant-scoped one,
    and opening a second connection mid-stream would give one turn two RLS
    contexts.
    """
    # OPS-01. Bound here rather than in the two routers that call this, because a
    # turn is the unit an operator debugs: the retrieval and provider lines below
    # belong to this conversation, and a second caller must not be able to forget.
    # `tenant_id` is set as well because the widget path never resolves a session
    # cookie, so `current_user` has not bound it.
    obs_logs.bind(tenant_id=tenant_id, conversation_id=conversation_id)
    context = conversation_context(
        session, tenant_id=tenant_id, conversation_id=conversation_id
    )
    if not context:
        yield EVENT_ERROR, {"code": "conversation_not_found"}
        return
    # CONV-09 idle timeout. Closing on read rather than on a scheduled sweep means
    # there is no window where an expired conversation can still answer; the sweep
    # (if one is added) then only tidies `ended_at` for analytics.
    if _idle_expired(context):
        _close_idle(session, tenant_id=tenant_id, conversation_id=conversation_id)
        yield EVENT_ERROR, {"code": "conversation_expired"}
        return

    if context["status"] != "active":
        # A handed-over or closed conversation must not keep answering: the
        # visitor believes a human is coming (or has left), and an assistant reply
        # in that state is a support contradiction.
        yield EVENT_ERROR, {
            "code": "conversation_not_active", "status": context["status"],
        }
        return

    # SEC-05. A message that is an injection attempt is refused before it is stored
    # or answered. Two deliberate choices:
    #   * it is refused, not silently rewritten — the visitor may be a legitimate
    #     tester, and a rewrite would answer a question they did not ask;
    #   * the refusal offers handover, because a real customer can word something
    #     that trips a pattern ("can you issue a refund") and must not be stonewalled.
    detection = injection.scan_message(question)
    if detection is not None:
        answer = prompt_builder.compose_injection_refusal()
        assistant_id = _insert_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            citations=[],
        )
        session.commit()
        # Recorded, not announced: the pattern name is for the operator's incident
        # review, and telling an attacker which pattern fired is free tuning advice.
        audit.record(
            session,
            tenant_id=tenant_id,
            action="conversation.injection_refused",
            entity_type="conversation",
            entity_id=conversation_id,
            detail={"pattern": detection.pattern},
        )
        session.commit()
        yield EVENT_TOKEN, {"text": answer}
        yield EVENT_FINAL, {
            "message_id": str(assistant_id),
            "visitor_message_id": None,
            "declined": True,
            "reason": "injection_refused",
            "citations": [],
            "suggestions": [],
            "confidence": None,
            "usage": {},
        }
        return

    # CONV-14 / R36: both hard stops run before anything is written or spent.
    try:
        controls.check_budget(session, tenant_id=tenant_id)
    except controls.BudgetExceeded as exc:
        # A budget stop is not an error the visitor caused, so it gets the same
        # offline-plus-handover message as a provider outage rather than a refusal
        # that implies the knowledge base lacked an answer.
        yield EVENT_ERROR, {
            "code": "budget_exceeded",
            "used": exc.used,
            "budget": exc.budget,
        }
        return

    visitor_message_id = _insert_message(
        session,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        role="visitor",
        content=question,
    )
    _touch(session, tenant_id=tenant_id, conversation_id=conversation_id)
    session.commit()

    # HAND-01. A keyword hit is noticed on the visitor's message, before any
    # retrieval or spend: the visitor asked for a person, so answering first would
    # be talking over them, and the lock must land before the AI speaks.
    trigger = handover.evaluate_turn_triggers(
        question=question,
        tenant_settings=context.get("tenant_settings"),
        declined=False,
        decline_reason=None,
    )
    if trigger is not None:
        handover_id = handover.open_handover(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            reason=trigger.reason,
            channel="email",
        )
        answer = prompt_builder.compose_handover_offer()
        assistant_id = _insert_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            citations=[],
        )
        session.commit()
        yield EVENT_TOKEN, {"text": answer}
        yield EVENT_FINAL, {
            "message_id": str(assistant_id),
            "visitor_message_id": str(visitor_message_id),
            "declined": False,
            "handover": {
                "id": str(handover_id),
                "reason": trigger.reason,
                "requires_contact": True,
            },
            "citations": [],
            "suggestions": [],
            "confidence": None,
            "usage": {},
        }
        return

    # More than the prompt window (build_messages itself slices HISTORY_TURNS):
    # the suggestion filter must remember every question the visitor already asked,
    # not only the last three exchanges.
    history = load_history(
        session, tenant_id=tenant_id, conversation_id=conversation_id, limit=100
    )
    # The visitor message was just persisted, so it is now the last history entry;
    # replaying it as well would duplicate the question in the model's view.
    if history and history[-1].content == question:
        history = history[:-1]

    version_ids = retrieval.active_version_ids(session, tenant_id, context["bot_id"])

    settings = suggestion_engine.settings(context["suggestion_settings"])
    chosen_model = model or LLM_DEFAULT_MODEL
    # 2026-12-25. A tenant who saved their own key and picked a provider+model:
    # that chain (and its optional fallback) replaces the platform default for
    # this turn. No selection -> the caller's provider and LLM_DEFAULT_MODEL, as
    # before. ``resolve`` returns None when nothing is configured.
    from app.conversation import tenant_llm as _tenant_llm

    _resolved = _tenant_llm.resolve(
        session, tenant_id, context.get("tenant_settings")
    )
    if _resolved is not None:
        provider, chosen_model = _resolved

    # The embedder is a provider too, so its failures fall under item 5: an outage
    # degrades to offline-plus-handover, never an exception. In practice this is the
    # API image without `torch` (the model lives only in the embedding worker) or the
    # remote embedder being unreachable, and both surface here — on the first turn,
    # after the visitor has already asked a reasonable question. Letting it raise
    # turned every such deployment into a 500 for every visitor.
    retrieval_settings = (context.get("tenant_settings") or {}).get("retrieval") or {}
    config = retrieval.BotRetrievalConfig(
        rerank_enabled=bool(retrieval_settings.get("rerank", False)),
        confidence_threshold=float(context["confidence_threshold"]),
        source_weights=source_weights(context.get("tenant_settings")),
        rerank_in=retrieval.clamp_window(retrieval_settings.get("rerank_in"), retrieval.DEFAULT_RERANK_IN),
        rerank_out=retrieval.clamp_window(retrieval_settings.get("rerank_out"), retrieval.DEFAULT_RERANK_OUT),
    )
    # RAG-12 (R4 = off). The turn loop built no reranker, so the stage was a pass-through
    # and `reranked` was always false. It is now wired through the same factory the draft
    # preview reads, so a preview and a live turn agree on ordering. Default off: the
    # factory returns None unless the tenant opted in, and a None reranker with the flag
    # off is exactly the pass-through behaviour this replaces.
    active_reranker = reranker or rerank.default_reranker(retrieval_settings)
    # OPS-14. Everything needed from the database is already in hand (`context`,
    # `history`, `version_ids` are plain values), so the transaction is closed before
    # the embed round trip. Without this the turn holds a pooled connection for the
    # whole embed — measured at 10-20 s per query once 50 turns are in flight — and
    # 5+10 connections are exhausted by 15 concurrent visitors, after which even
    # `/widget/session` cannot check one out. Measured on the live stack: 15
    # connections `idle in transaction` at exactly the pool size, 24 VUs → 0 finals.
    # `tenant_session`'s `after_begin` hook re-applies the tenant GUC to the next
    # transaction, so the reads below stay scoped after this commit.
    session.commit()
    try:
        with tracing.span("retrieval.search") as retrieval_span:
            # OPS-14. `await`ed, not called: `embedder.embed` is synchronous (the
            # remote client uses `httpx.post`), so calling it here blocked the event
            # loop for the whole embed round trip — every other connection in the
            # process waited, including the health probe. Measured cause of the
            # 50-stream regression in PLAN §8.50. `embed_query` also caches by
            # content hash, so a repeated question costs no HTTP at all.
            question_vector = await embedding.embed_query(
                embedder, tenant_id=tenant_id, text=question
            )
            retrieval_span.set_attribute("retrieval.candidates", len(version_ids))
            result = retrieval.retrieve(
                session, tenant_id, question_vector, question,
                version_ids=version_ids, config=config, reranker=active_reranker,
            )
            retrieval_span.set_attribute("retrieval.declined", result.declined)
            tracing.set_attributes(
                retrieval_span,
                **{
                    "retrieval.reason": result.reason,
                    "retrieval.best_score": result.best_score,
                    "retrieval.reranked": result.reranked,
                    "retrieval.chunks": len(result.chunks),
                },
            )
    except Exception:  # noqa: BLE001 - see above: an embedder outage is not a 500
        logger.exception("retrieval failed (tenant=%s)", tenant_id)
        answer = UNAVAILABLE_MESSAGE
        follow_ups = settings["proactive"]
        assistant_id = _insert_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            citations=[],
            suggestions=follow_ups,
            model=chosen_model,
            confidence=None,
        )
        session.commit()
        yield EVENT_TOKEN, {"text": answer}
        yield EVENT_FINAL, {
            "message_id": str(assistant_id),
            "visitor_message_id": str(visitor_message_id),
            "declined": False,
            "degraded": True,
            "citations": [],
            "suggestions": follow_ups,
            "confidence": None,
            "threshold": config.confidence_threshold,
            "usage": {},
        }
        return

    if result.declined:
        answer = prompt_builder.compose_refusal(reason=result.reason or "")
        follow_ups = await _follow_ups(
            provider,
            settings=settings,
            model=chosen_model,
            question=question,
            answer=answer,
            declined=True,
            history=history,
        )
        assistant_id = _insert_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            citations=[],
            suggestions=follow_ups,
            confidence=result.best_score,
        )
        session.commit()
        yield EVENT_TOKEN, {"text": answer}
        # HAND-01's second trigger. Only when the tenant asked to be told: a small
        # knowledge base would otherwise notify on every unanswerable question.
        handover_trigger = handover.evaluate_turn_triggers(
            question=question,
            tenant_settings=context.get("tenant_settings"),
            declined=True,
            decline_reason=result.reason,
        )
        handover_payload = None
        if handover_trigger is not None:
            handover_payload = {
                "id": str(
                    handover.open_handover(
                        session,
                        tenant_id=tenant_id,
                        conversation_id=conversation_id,
                        reason=handover_trigger.reason,
                        channel="email",
                    )
                ),
                "reason": handover_trigger.reason,
                "requires_contact": True,
            }
        yield EVENT_FINAL, {
            "message_id": str(assistant_id),
            "visitor_message_id": str(visitor_message_id),
            "declined": True,
            "reason": result.reason,
            "handover": handover_payload,
            "citations": [],
            "suggestions": follow_ups,
            "confidence": round(result.best_score, 4),
            "threshold": result.threshold,
            "usage": {},
        }
        return

    # CONV-15 / M8. Only the first turn of a conversation is cacheable: with history
    # present the same question can legitimately need a different answer (a
    # follow-up context), and serving a cached one would ignore what was just said.
    #
    # The lookup takes the full scope (§4.1) — tenant, bot, the knowledge set just
    # retrieved against, the policy fingerprint and the model — so a publish, a
    # settings change or a bot/model change makes an old entry unreachable even if a
    # purge never ran. It runs through `asyncio.to_thread` (§4.7): the Redis call is
    # blocking, and running it on the event loop would stall every other visitor, the
    # OPS-14 defect. A Redis error is a miss, never a raised turn.
    cached: dict | None = None
    cache_scope: CacheScope | None = None
    if not history and controls.cache().enabled:
        cache_scope = _cache_scope(
            context, tenant_id=tenant_id, question=question, model=chosen_model
        )
        # §4.9. Time the lookup, record its outcome on the counter, the turn's log line
        # and the conversation span. A turn that never reaches this block (history, or
        # the switch off) is bound as `bypass` in the else branch; question text is
        # never bound, as today.
        started = time.perf_counter()
        cache_result, cached = await asyncio.to_thread(
            controls.cache().lookup, cache_scope
        )
        cache_lookup_ms = round((time.perf_counter() - started) * 1000, 3)
        obs_metrics.counters().record_cache_lookup(cache_result)
        obs_logs.bind(cache_result=cache_result, cache_lookup_ms=cache_lookup_ms)
        span = tracing._active.get()
        if span is not None:
            tracing.set_attributes(
                span, **{"cache.result": cache_result, "cache.lookup_ms": cache_lookup_ms}
            )
    else:
        obs_logs.bind(cache_result="bypass")
        obs_metrics.counters().record_cache_lookup("bypass")
    if cached is not None:
        assistant_id = _insert_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            role="assistant",
            content=cached["answer"],
            citations=cached["citations"],
            suggestions=cached["suggestions"],
            model=cached.get("model"),
            confidence=cached["confidence"],
        )
        session.commit()
        yield EVENT_TOKEN, {"text": cached["answer"]}
        yield EVENT_FINAL, {
            "message_id": str(assistant_id),
            "visitor_message_id": str(visitor_message_id),
            "declined": False,
            "degraded": False,
            "cached": True,
            "citations": cached["citations"],
            "suggestions": cached["suggestions"],
            "confidence": cached["confidence"],
            "threshold": result.threshold,
            "usage": {},
        }
        return

    citations = retrieval.citations(session, tenant_id, result.chunks)
    messages = prompt_builder.build_messages(
        business_name=context["name"],
        question=question,
        chunks=result.chunks,
        history=history,
        extra_instructions=context["instructions"],
    )
    # M8 / CONV-14. Claim the turn's maximum cost atomically before the provider is
    # called, and commit the claim before streaming. Without the reservation two turns
    # starting together both read the same month-to-date total and both pass a budget
    # that only affords one; with it, a per-tenant advisory lock serialises the
    # check-then-insert and the second turn sees the first's committed claim.
    estimated_prompt_tokens = sum(count_tokens(m.content) for m in messages)
    try:
        reservation_id = controls.reserve_budget(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            estimated_units=estimated_prompt_tokens + controls.MAX_OUTPUT_TOKENS,
        )
    except controls.BudgetExceeded as exc:
        yield EVENT_ERROR, {
            "code": "budget_exceeded",
            "used": exc.used,
            "budget": exc.budget,
        }
        return
    # OPS-14, second half. The prompt is rendered, so nothing below this point needs a
    # connection until the answer is written. Holding the transaction across the
    # provider stream is what made the pool the next bottleneck once the loop was free:
    # 15 concurrent turns sat `idle in transaction` for the whole stream, and the 16th
    # visitor onwards could not check out a connection at all. This commit also ends
    # the transaction that holds the reservation's advisory lock, so the next turn for
    # the same tenant can read the claim.
    session.commit()

    parts: list[str] = []
    first_token_at: float | None = None
    # OPS-12. The provider reports counts in a trailing frame, and the chain stamps
    # which provider answered; both are collected here because a stream cannot return
    # them and the ledger has been structurally zero without them.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    usage_reported = False
    served_by: str | None = None
    error_class: str | None = None
    # OPS-03. §22 asks for "LLM latency ... by provider" and `messages.latency_ms` is
    # the column the dashboard's percentiles read — but no call site ever passed it,
    # so it was NULL on every one of 473 assistant rows (measured). A latency metric
    # derived from it would have been zero by construction, which is OPS-12's defect
    # in a second place. Measured around the provider stream, not the whole turn, so
    # the number is the provider's latency rather than retrieval plus rendering.
    llm_started_at: float | None = None
    llm_latency_ms: int | None = None
    # M8: the generator below can be closed mid-stream (client disconnect raises
    # GeneratorExit at the token yield) or cancelled. The `finally` settles the turn's
    # reservation and records what was spent; `turn_settled` marks the paths that have
    # already done so normally.
    stream = None
    turn_settled = False
    try:
        try:
            with tracing.span(
                "llm.stream",
                **{"llm.model": chosen_model, "llm.provider": getattr(provider, "key", None)},
            ) as llm_span:
                started = time.perf_counter()
                llm_started_at = started
                stream = provider.stream(messages, model=chosen_model)
                async for chunk in stream:
                    if chunk.provider and served_by is None and chunk.text:
                        served_by = chunk.provider
                    if chunk.prompt_tokens is not None or chunk.completion_tokens is not None:
                        prompt_tokens, completion_tokens = (
                            chunk.prompt_tokens, chunk.completion_tokens,
                        )
                        usage_reported = True
                    if chunk.text:
                        if first_token_at is None:
                            # §22 asks for time-to-first-token specifically: it is the
                            # number the visitor feels, and a provider that is fast
                            # overall but slow to start reads as a hung widget.
                            first_token_at = time.perf_counter()
                            llm_span.set_attribute(
                                "llm.time_to_first_token_ms",
                                round((first_token_at - started) * 1000, 3),
                            )
                        parts.append(chunk.text)
                        yield EVENT_TOKEN, {"text": chunk.text}
        except Exception as exc:  # noqa: BLE001 - a provider crash must not break the stream
            # The type, not the message: a provider message is built from up to 300 chars of
            # the response body and can echo the prompt, and this value is persisted.
            error_class = type(exc).__name__
            logger.exception("llm stream failed (tenant=%s)", tenant_id)

        if llm_started_at is not None and parts:
            # Only for a turn that produced text. The degraded branch below is a canned
            # apology written after the failure, so its duration is time-to-failure, not
            # answer latency; including it would make an outage look like a slow provider.
            llm_latency_ms = int((time.perf_counter() - llm_started_at) * 1000)

        if not parts:
            # Either the stream raised or it produced nothing; both are one failure
            # from the visitor's side, so they get one message.
            answer = UNAVAILABLE_MESSAGE
            # No generated chips on the degraded path: the provider just failed, so
            # asking it again for suggestions would be the same broken call twice.
            follow_ups = settings["proactive"]
            assistant_id = _insert_message(
                session,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                role="assistant",
                content=answer,
                citations=citations,
                suggestions=follow_ups,
                model=chosen_model,
                confidence=result.best_score,
            )
            # OPS-12. This *is* the event OPS-04's provider error-rate alert watches, and
            # until now it left no durable trace at all: the log line went to stdout and the
            # path returned. Recorded before the commit so a crash cannot lose it.
            controls.record_provider_outcome(
                session,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                provider=served_by or getattr(provider, "key", None),
                model=chosen_model,
                outcome=controls.OUTCOME_FAILURE,
                error_class=error_class or "EmptyStream",
            )
            controls.release_budget(
                session, tenant_id=tenant_id, reservation_id=reservation_id
            )
            session.commit()
            turn_settled = True
            yield EVENT_TOKEN, {"text": answer}
            yield EVENT_FINAL, {
                "message_id": str(assistant_id),
                "visitor_message_id": str(visitor_message_id),
                "declined": False,
                "degraded": True,
                "citations": citations,
                "suggestions": follow_ups,
                "confidence": round(result.best_score, 4),
                "threshold": result.threshold,
                "usage": {},
            }
            return

        answer = "".join(parts)
        follow_ups = await _follow_ups(
            provider,
            settings=settings,
            model=chosen_model,
            question=question,
            answer=answer,
            declined=False,
            history=history,
        )
        # OPS-12. Real counts when the provider reports them (it does once the request asks
        # for `stream_options.include_usage`); otherwise the repository's own estimator, so
        # the ledger, the budget stop and the analytics totals are approximate rather than
        # structurally zero. The estimate is documented as an estimate — R31's metering was
        # never a billing guarantee, and CONV-14 compares against a budget the tenant sets.
        if prompt_tokens is None:
            prompt_tokens = sum(count_tokens(m.content) for m in messages)
        if completion_tokens is None:
            completion_tokens = count_tokens(answer)
        assistant_id = _insert_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            citations=citations,
            suggestions=follow_ups,
            model=chosen_model,
            confidence=result.best_score,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=llm_latency_ms,
        )
        controls.record_usage(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            model=chosen_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            provider=served_by or getattr(provider, "key", None),
        )
        controls.record_provider_outcome(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            provider=served_by or getattr(provider, "key", None),
            model=chosen_model,
            outcome=controls.OUTCOME_SUCCESS,
        )
        controls.release_budget(
            session, tenant_id=tenant_id, reservation_id=reservation_id
        )
        # M8 / §4.6, §4.7. Cache only a clean, grounded answer that may be shared, and
        # only after it is complete. The write runs off the event loop (`to_thread`) just
        # as the lookup does, so a slow Redis cannot stall other visitors.
        #
        # Never store (§4.6), each blocking only the write and never the answer the
        # visitor already has:
        #   * the question or the answer carries an email or a phone number — the answer
        #     is screened too because the answer is what gets stored;
        #   * the answer came from a provider that is not the first in the chain, so a
        #     fallback answer is not pinned for a day after the first choice recovers.
        # Declines, handovers and degraded turns never reach this point; follow-up turns
        # are excluded above (history present); a preview uses its own path and never
        # calls this module.
        first_choice = _first_choice_key(provider)
        served_first = served_by is None or first_choice is None or served_by == first_choice
        if cache_scope is None:
            write_result, write_reason = "skipped", "disabled"
        elif not served_first:
            write_result, write_reason = "skipped", "fallback provider"
        elif _has_personal_data(question) or _has_personal_data(answer):
            write_result, write_reason = "skipped", "personal data"
        else:
            write_result, write_reason = await asyncio.to_thread(
                controls.cache().put,
                cache_scope,
                {
                    "answer": answer,
                    "citations": citations,
                    "suggestions": follow_ups,
                    "confidence": round(result.best_score, 4),
                    "model": chosen_model,
                },
            )
        obs_metrics.counters().record_cache_write(write_result, write_reason)
        session.commit()
        turn_settled = True
        yield EVENT_FINAL, {
            "message_id": str(assistant_id),
            "visitor_message_id": str(visitor_message_id),
            "declined": False,
            "degraded": False,
            "citations": citations,
            "suggestions": follow_ups,
            "confidence": round(result.best_score, 4),
            "threshold": result.threshold,
            "model": chosen_model,
            # §17.4's contract has carried `usage` on `final` since WP-11 and has always
            # sent `{}`; now the numbers exist, so the field says what the blueprint says
            # it says. `reported` distinguishes the provider's own counts from this
            # repository's estimate, because a consumer charting this deserves to know.
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "reported": usage_reported,
            },
        }

    finally:
        if not turn_settled:
            # The consumer closed or cancelled us mid-stream (an SSE disconnect). The
            # normal post-stream write never ran; record what the turn spent (the
            # provider's own usage frame when it arrived, otherwise the estimator over
            # the prompt and the tokens streamed so far) and drop the reservation in a
            # fresh tenant session, because the request session may be closing. A
            # failed write must never break the response that is already being torn down.
            try:
                _settle_aborted_turn(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    reservation_id=reservation_id,
                    model=chosen_model,
                    provider_name=served_by or getattr(provider, "key", None),
                    messages=messages,
                    parts=parts,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                )
            except Exception:  # noqa: BLE001 - see above
                logger.warning(
                    "could not settle aborted turn (tenant=%s)", tenant_id
                )
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 - closing a dead stream is best effort
                    logger.debug("provider stream close failed", exc_info=True)


def _settle_aborted_turn(
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    reservation_id: UUID,
    model: str | None,
    provider_name: str | None,
    messages: list[ChatMessage],
    parts: list[str],
    prompt_tokens: int | None,
    completion_tokens: int | None,
) -> None:
    """Record usage and release the reservation for a stream that ended before `final` (M8).

    Called from ``_turn_events``'s ``finally`` when the generator is closed mid-stream:
    the visitor disconnected (``GeneratorExit`` at the token yield) or the task was
    cancelled, so the ordinary post-stream write never runs. Opens its own tenant
    session because the request's session may already be tearing down; a provider
    usage frame that arrived is stored verbatim, otherwise the repository's estimator
    covers the prompt and the partial answer.
    """
    if prompt_tokens is None:
        prompt_tokens = sum(count_tokens(m.content) for m in messages)
    if completion_tokens is None:
        completion_tokens = count_tokens("".join(parts))
    with db_session.tenant_session(tenant_id) as fresh:
        controls.record_usage(
            fresh,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            provider=provider_name,
        )
        controls.release_budget(
            fresh, tenant_id=tenant_id, reservation_id=reservation_id
        )
        fresh.commit()


def history_messages(
    session: Session, *, tenant_id: UUID, conversation_id: UUID
) -> list[ChatMessage]:
    """Exposed for tests and the admin transcript view."""
    return load_history(session, tenant_id=tenant_id, conversation_id=conversation_id)
