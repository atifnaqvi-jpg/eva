"""Cost and abuse controls: budgets, rate limits, response cache (CONV-14, CONV-15, R36).

Three controls that all answer "how much of this tenant's money can a stranger
spend", but they fail at different timescales and that is why they are separate:

* **Rate limits** (seconds) stop one visitor hammering the widget. Per-visitor-token,
  per-IP and per-tenant, because a single abusive visitor and a botnet are different
  problems: one is a bad actor, the other is a bill, and a script that mints a fresh
  `visitor_session_id` per request defeats the visitor key while sharing one IP.
* **Budgets** (a month) stop a tenant overrunning the plan. The stop is hard — the
  turn is refused with the offline message, not silently downgraded to a cheaper
  model, because a cheaper model changes answer quality and the tenant did not
  agree to that.
* **Response cache** (minutes) is a cost control that is also a quality control:
  the same normalised question within a tenant gets the same answer, so two
  visitors asking "how long is shipping?" do not get two different numbers.

All three answer "how much of this tenant's money can a stranger spend", but they
differ in scope. **Rate limits** and **budgets** are counted in the memory of one
`api` process; that is the honest state for a single container, and the seam for
horizontal scale is these functions. The **response cache** is not process-local: it
lives in Redis so every worker sees one entry and a publish can purge it everywhere
(M8, ``response_cache.py``).

**Fixed-window rate limiting, not sliding.** A fixed window admits up to 2x the
limit across a boundary. For a support widget that is acceptable — the cost of the
edge case is a few extra LLM calls, while a sliding window means storing a timestamp
list per visitor, which grows without bound and needs its own eviction. Named so the
trade is visible rather than accidental.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

# --- rate limiting -----------------------------------------------------------

VISITOR_REQUESTS_PER_MINUTE = 10
TENANT_REQUESTS_PER_MINUTE = 120
# One IP is often a whole office or a mobile carrier NAT, so this is looser than the
# visitor limit: it exists to stop a script minting a new visitor_session_id per
# request, not to police shared addresses.
IP_REQUESTS_PER_MINUTE = 60
USER_REQUESTS_PER_MINUTE = 60
# Pre-authentication limits (M5): login and registration run before there is a
# tenant_id or user_id to key on, so these use their own narrow scopes.
AUTH_IP_REQUESTS_PER_MINUTE = 20
AUTH_EMAIL_REQUESTS_PER_MINUTE = 10

_WINDOW_SECONDS = 60.0


@dataclass
class RateLimiter:
    """Fixed-window counters keyed by (scope, identity, window)."""

    visitor_limit: int = VISITOR_REQUESTS_PER_MINUTE
    tenant_limit: int = TENANT_REQUESTS_PER_MINUTE
    ip_limit: int = IP_REQUESTS_PER_MINUTE
    user_limit: int = USER_REQUESTS_PER_MINUTE
    auth_ip_limit: int = AUTH_IP_REQUESTS_PER_MINUTE
    auth_email_limit: int = AUTH_EMAIL_REQUESTS_PER_MINUTE
    window_seconds: float = _WINDOW_SECONDS
    _counts: dict[tuple[str, str], int] = field(default_factory=dict, repr=False)
    _window_start: dict[tuple[str, str], float] = field(
        default_factory=dict, repr=False
    )
    # A threading lock, not asyncio's: the critical section is a couple of dict
    # operations, and an asyncio lock would bind the limiter to one event loop —
    # the process has several (TestClient, uvicorn) and the counter is shared.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _hit(self, scope: str, identity: str, limit: int, now: float) -> tuple[bool, int]:
        key = (scope, identity)
        started = self._window_start.get(key, 0.0)
        if now - started >= self.window_seconds:
            self._window_start[key] = now
            self._counts[key] = 0
        self._counts[key] = self._counts.get(key, 0) + 1
        count = self._counts[key]
        return count <= limit, max(0, limit - count)

    def check(
        self,
        *,
        tenant_id: UUID,
        visitor_session_id: str | None = None,
        ip: str | None = None,
    ) -> None:
        """Raise ``RateLimited`` if any scope is over its limit (R36, SEC-02).

        Every scope is counted even when an earlier one trips, because a check that
        short-circuits would let one abusive visitor be invisible in the tenant's
        count — and then the first thing the tenant sees is a bill, not an alarm.

        The IP scope is what makes the visitor scope non-gameable: a script can send
        a fresh ``visitor_session_id`` every request, but it cannot shed its address.
        ``visitor_session_id=None`` skips the visitor scope for routes that have no
        visitor identity yet (minting a widget session applies IP and tenant only).
        """
        now = time.monotonic()
        with self._lock:
            tenant_ok, tenant_left = self._hit(
                "tenant", str(tenant_id), self.tenant_limit, now
            )
            visitor_ok, visitor_left = (
                self._hit(
                    "visitor", f"{tenant_id}:{visitor_session_id}",
                    self.visitor_limit, now,
                )
                if visitor_session_id is not None
                else (True, 0)
            )
            ip_ok, ip_left = (
                self._hit("ip", ip, self.ip_limit, now) if ip else (True, 0)
            )
        if not visitor_ok:
            raise RateLimited(
                "visitor_rate_limited",
                retry_after=int(self.window_seconds),
                remaining=visitor_left,
            )
        if ip is not None and not ip_ok:
            raise RateLimited(
                "ip_rate_limited",
                retry_after=int(self.window_seconds),
                remaining=ip_left,
            )
        if not tenant_ok:
            raise RateLimited(
                "tenant_rate_limited",
                retry_after=int(self.window_seconds),
                remaining=tenant_left,
            )

    def check_admin(self, *, user_id: UUID) -> None:
        """Per-user limit for the dashboard's own endpoints (SEC-02).

        Per-user rather than per-tenant: one tenant can have several dashboards
        open, and one owner's runaway script should not lock out their colleague.
        """
        now = time.monotonic()
        with self._lock:
            ok, left = self._hit("user", str(user_id), self.user_limit, now)
        if not ok:
            raise RateLimited(
                "user_rate_limited",
                retry_after=int(self.window_seconds),
                remaining=left,
            )

    def check_auth(self, *, ip: str | None = None, email: str | None = None) -> None:
        """Pre-authentication limits for login and registration (M5).

        There is no tenant or user identity yet, so keying on either would be an
        invented value. The two scopes answer different attacks: ``auth_email``
        throttles password guessing against one account, and ``auth_ip`` throttles a
        script trying many addresses or mass registrations from one host. The email
        is normalised so a different case cannot mint a fresh bucket.

        Both scopes are counted even when one has already tripped, matching
        ``check``: the IP bucket must see the whole burst, not what is left after an
        account bucket stopped it.
        """
        normalized = email.strip().lower() if email else ""
        # An empty/whitespace identity still gets its own bucket. Skipping it let
        # an anonymous caller fire unlimited login attempts with an empty email
        # without ever touching auth_email (only the IP bound applied).
        email_key = normalized or "<empty>"
        now = time.monotonic()
        with self._lock:
            ip_ok, ip_left = (
                self._hit("auth_ip", ip, self.auth_ip_limit, now)
                if ip
                else (True, 0)
            )
            email_ok, email_left = self._hit(
                "auth_email", email_key, self.auth_email_limit, now
            )
        if not email_ok:
            raise RateLimited(
                "auth_email_rate_limited",
                retry_after=int(self.window_seconds),
                remaining=email_left,
            )
        if ip is not None and not ip_ok:
            raise RateLimited(
                "auth_ip_rate_limited",
                retry_after=int(self.window_seconds),
                remaining=ip_left,
            )

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()
            self._window_start.clear()


class RateLimited(Exception):
    def __init__(self, code: str, *, retry_after: int, remaining: int) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.remaining = remaining


_limiter = RateLimiter()


def limiter() -> RateLimiter:
    return _limiter


# --- budgets -----------------------------------------------------------------

DEFAULT_MONTHLY_TOKEN_BUDGET = 1_000_000

# M8. A reservation is a claim on the month's budget taken before the provider is
# called and deleted when the turn settles. It must outlive a slow streaming turn
# (the provider's read timeout is 60 s; a fallback chain can take several), yet a
# process that dies mid-turn must not leak a claim for the rest of the month — the
# check below drops any row older than this TTL, which is the crash recovery.
RESERVATION_TTL_SECONDS = 600
# The provider call's default max_tokens (`LlmProvider.stream`), the max-output
# allowance a reservation holds until the provider's own usage frame is reported.
MAX_OUTPUT_TOKENS = 1024


class BudgetExceeded(Exception):
    def __init__(self, *, used: int, budget: int) -> None:
        super().__init__("monthly_token_budget_exceeded")
        self.used = used
        self.budget = budget


def monthly_token_usage(session: Session, *, tenant_id: UUID) -> int:
    """Tokens charged to this tenant in the current calendar month.

    Read from ``usage_records`` rather than a counter on ``tenants``: the ledger is
    already the source of truth for cost (R31), and a denormalised counter would
    drift the first time a write failed. Reservations in ``usage_reservations`` are
    deliberately not included: this is what the tenant spent, and an alert or a
    report that counted a claim that may still be rolled back would overstate it.
    """
    return int(
        session.execute(
            text(
                """
                SELECT COALESCE(SUM(units), 0)
                  FROM usage_records
                 WHERE tenant_id = :tenant_id
                   AND kind = 'chat'
                   AND created_at >= date_trunc('month', now())
                """
            ),
            {"tenant_id": str(tenant_id)},
        ).scalar_one()
    )


def monthly_budget(session: Session, *, tenant_id: UUID) -> int:
    """Per-tenant budget, defaulting when the tenant has not set one.

    Read from ``tenants.settings`` rather than a new column: the §16.1 schema is
    frozen and this is a policy value, not a structural one. A migration for one
    JSONB key would be churn.
    """
    value = session.execute(
        text(
            "SELECT settings -> 'monthly_token_budget' FROM tenants"
            " WHERE id = :tenant_id"
        ),
        {"tenant_id": str(tenant_id)},
    ).scalar()
    try:
        return int(value) if value is not None else DEFAULT_MONTHLY_TOKEN_BUDGET
    except (TypeError, ValueError):
        return DEFAULT_MONTHLY_TOKEN_BUDGET


def _sum_reservations(session: Session, *, tenant_id: UUID) -> int:
    return int(
        session.execute(
            text(
                """
                SELECT COALESCE(SUM(reserved_units), 0)
                  FROM usage_reservations
                 WHERE tenant_id = :tenant_id
                   AND created_at >= now() - (:ttl * interval '1 second')
                """
            ),
            {"tenant_id": str(tenant_id), "ttl": RESERVATION_TTL_SECONDS},
        ).scalar_one()
    )


def reserve_budget(
    session: Session,
    *,
    tenant_id: UUID,
    conversation_id: UUID | None,
    estimated_units: int,
) -> UUID:
    """Atomically claim ``estimated_units`` of the month's budget (CONV-14, M8).

    The read and the insert that the old ``check_budget`` split are one critical
    section here: a per-tenant advisory lock serialises concurrent turns, then the
    spent total, the live reservations and the claim are read inside it, and only
    a claim that fits the remaining budget is inserted. Two turns starting together
    therefore cannot both pass a budget that only affords one — the second sees the
    first's committed reservation and is refused.

    The caller must commit ``session`` (ending the advisory lock's transaction)
    *before* the provider call: the claim only becomes visible to a concurrent turn
    when it is committed. ``session`` is the caller's tenant-scoped session.

    CRASH RECOVERY: rows older than :data:`RESERVATION_TTL_SECONDS` are ignored by
    the sum and purged here on the next check, so a turn that died between claiming
    and settling cannot hold budget for the rest of the month.
    """
    if estimated_units < 0:
        raise ValueError("estimated_units must be non-negative")
    # The advisory lock is transaction-scoped (unlocked at commit/rollback) and is
    # taken on the caller's session so the check-then-insert cannot interleave with
    # another turn for the same tenant. `hashtextextended` folds the UUID into a
    # bigint key without a global sequence (no extra identity column to coordinate).
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": str(tenant_id)},
    )
    # Stale claims from a crashed process are purged while the lock is held so the
    # purge and the sum see the same rows.
    session.execute(
        text(
            "DELETE FROM usage_reservations"
            " WHERE tenant_id = :tenant_id"
            "   AND created_at < now() - (:ttl * interval '1 second')"
        ),
        {"tenant_id": str(tenant_id), "ttl": RESERVATION_TTL_SECONDS},
    )
    budget = monthly_budget(session, tenant_id=tenant_id)
    spent = monthly_token_usage(session, tenant_id=tenant_id)
    reserved = _sum_reservations(session, tenant_id=tenant_id)
    used = spent + reserved
    if used >= budget or used + estimated_units > budget:
        session.rollback()
        raise BudgetExceeded(used=used, budget=budget)
    reservation_id = session.execute(
        text(
            """
            INSERT INTO usage_reservations
                   (tenant_id, conversation_id, reserved_units)
            VALUES (:tenant_id, :conversation_id, :units)
            RETURNING id
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "conversation_id": str(conversation_id) if conversation_id else None,
            "units": estimated_units,
        },
    ).scalar_one()
    return reservation_id


def release_budget(session: Session, *, tenant_id: UUID, reservation_id: UUID) -> None:
    """Drop a reservation once the turn has settled (usage recorded or failed).

    Idempotent: a missing row (already purged as stale, or a retry) is a no-op.
    """
    session.execute(
        text(
            "DELETE FROM usage_reservations"
            " WHERE id = :id AND tenant_id = :tenant_id"
        ),
        {"id": str(reservation_id), "tenant_id": str(tenant_id)},
    )


def check_budget(session: Session, *, tenant_id: UUID) -> None:
    """Hard stop before the turn spends anything (CONV-14).

    Kept for callers that only want the read-only check (and for the existing tests);
    the turn loop now calls :func:`reserve_budget`, which is the atomic version: it
    also counts in-flight reservations so concurrent turns cannot all slip past a
    budget that only affords one. ``used`` in the raised error is spent plus
    reserved, the number the next turn will actually be compared against.
    """
    budget = monthly_budget(session, tenant_id=tenant_id)
    used = monthly_token_usage(session, tenant_id=tenant_id) + _sum_reservations(
        session, tenant_id=tenant_id
    )
    if used >= budget:
        raise BudgetExceeded(used=used, budget=budget)


def record_usage(
    session: Session,
    *,
    tenant_id: UUID,
    conversation_id: UUID | None,
    model: str | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    provider: str | None = None,
) -> None:
    """Append to the usage ledger (R31). Missing counts are recorded as zero."""
    units = (prompt_tokens or 0) + (completion_tokens or 0)
    session.execute(
        text(
            """
            INSERT INTO usage_records (tenant_id, conversation_id, kind, provider,
                                       model, units)
            VALUES (:tenant_id, :conversation_id, 'chat', :provider, :model, :units)
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "conversation_id": str(conversation_id) if conversation_id else None,
            "provider": provider,
            "model": model,
            "units": units,
        },
    )


# --- provider outcomes (OPS-12) ----------------------------------------------

OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
OUTCOMES = (OUTCOME_SUCCESS, OUTCOME_FAILURE)


def record_provider_outcome(
    session: Session,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    provider: str | None,
    model: str | None,
    outcome: str,
    error_class: str | None = None,
) -> None:
    """One row per turn that attempted a completion (OPS-12, §22).

    This is the numerator and denominator OPS-04's provider error-rate alert needs:
    before it, a provider failure was logged to stdout and then unavailable, so the
    rate had neither a count nor a provider dimension.

    **``error_class`` is a type name, never a message.** ``providers.py`` builds its
    messages from up to 300 characters of the provider's response body, which can echo
    the prompt; this table feeds an alert, not an incident reader who could judge it.
    The caller passes ``type(exc).__name__`` and nothing else.

    ``outcome`` is validated here so a typo fails at the call site with a traceback
    rather than as a violated CHECK constraint after a partially-written turn.
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown provider outcome: {outcome!r}")
    session.execute(
        text(
            """
            INSERT INTO provider_outcomes
                   (tenant_id, conversation_id, provider, model, outcome, error_class)
            VALUES (:tenant_id, :conversation_id, :provider, :model, :outcome,
                    :error_class)
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "conversation_id": str(conversation_id),
            "provider": provider,
            "model": model,
            "outcome": outcome,
            "error_class": error_class,
        },
    )


# --- response cache ----------------------------------------------------------
#
# The cache itself lives in ``response_cache.py`` (M8 / WP-51). This block keeps the
# ``controls.cache()`` accessor the rest of the code calls, and gives it the shared
# Redis instance built from the §4.8 environment switch. The in-process dictionary
# that used to live here is gone: it was per worker, so a repeated question was a
# miss on every worker but the one that answered it, and it could not be purged
# across processes on a publish.
#
# Re-exported here because ``controls`` is the name every caller already imports;
# ``normalise`` follows with it so a caller can ask how a question is keyed without
# reaching into the cache module.

from app.conversation.response_cache import (  # noqa: E402 - grouped with the cache
    CacheScope,
    ResponseCache,
    normalise,
    policy_fingerprint,
)

_cache: ResponseCache | None = None


def cache() -> ResponseCache:
    """The process-wide shared response cache, built once (§4.8).

    Built lazily so importing this module stays cheap and a test can swap the
    instance without touching Redis. ``RESPONSE_CACHE_SHARED`` in its off forms
    disables reads and writes without changing any other behaviour; the instance is
    then enabled=False and every call is a miss.
    """
    global _cache
    if _cache is None:
        import os

        from app.config import REDIS_URL

        enabled = str(os.environ.get("RESPONSE_CACHE_SHARED", "on")).strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )
        ttl = int(os.environ.get("RESPONSE_CACHE_TTL_SECONDS", str(24 * 60 * 60)))
        per_tenant = int(os.environ.get("RESPONSE_CACHE_PER_TENANT_ENTRIES", "256"))
        global_entries = int(os.environ.get("RESPONSE_CACHE_GLOBAL_ENTRIES", "10000"))
        _cache = ResponseCache(
            REDIS_URL if enabled else None,
            ttl_seconds=ttl,
            per_tenant_entries=per_tenant,
            global_entries=global_entries,
        )
    return _cache


def reset_cache() -> None:
    """Drop the built instance so the next ``cache()`` reads the environment afresh.

    For tests and for an operator who changes the switch on a running process; not
    called on any turn path.
    """
    global _cache
    _cache = None


# --- task routing ------------------------------------------------------------

# CONV-12: answer generation wants quality, chips and rewrites want speed. Named
# per task so a tenant's model override can target one task without dragging the
# others with it.
_TASK_MODELS = {
    "answer": "deepseek-v4-pro",
    "suggestions": "deepseek-v4.1-flash",
    "rewrite": "deepseek-v4.1-flash",
    "summary": "deepseek-v4.1-flash",
}


def model_for(task: str, *, override: str | None = None) -> str:
    """Resolve the model string for a task, tenant override winning."""
    if override:
        return override
    try:
        return _TASK_MODELS[task]
    except KeyError:
        raise ValueError(f"unknown llm task {task!r}") from None
