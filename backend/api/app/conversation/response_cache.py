"""Shared exact-match response cache (M8 / CONV-16, CONV-17).

Replaces the in-process dictionary in ``controls.py`` with a store every API worker
shares: Redis. The rules below are the operator's brief (``docs/RESPONSE-CACHE-BRIEF.md``
§4.1–4.4, §4.7, §4.10); each is a decision, not a detail.

* **Exact match only.** The key is a digest of the *normalised* question, never its
  text, so a key cannot leak what a visitor asked. Paraphrase matching is a separate,
  unbuilt design (``docs/SEMANTIC-CACHE-DESIGN.md``).

* **Scope is the whole answer's identity.** An entry is valid only for one
  (tenant, bot, active knowledge set, policy fingerprint, model) — dropping any part
  would let a publish, a settings save, a model change or a second bot serve a stale
  answer. The fingerprint (§4.3) is belt-and-braces over the fields that shape an
  answer but are not otherwise in the key.

* **Redis down is a miss, never an error.** A response cache outage must cost a cache
  hit, not a turn. Every operation is wrapped and degrades; nothing here raises into
  the caller. OPS-19's query cache is the pattern this follows.

* **The caps are enforced here, not in Redis.** The Redis container has no memory limit
  and never evicts, and it also carries the ingestion queue; an unbounded cache could
  take ingestion down. The application bounds both the per-tenant and the global count.

Index bookkeeping, stated so the tests can hold it (§4.4 rules 1–5): a per-tenant
sorted set and one global sorted set both hold entry *names* ordered by write time.
Caps trim the oldest names, reading them before deleting because a range-trim reports
only a count — OPS-19's first version trimmed first and deleted nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

# Bumped whenever the key layout or the stored shape changes; old entries then become
# unreachable and expire on their own.
CACHE_VERSION = "v2"

# Bumped whenever a change can alter an answer that is not already part of the key:
# the prompt builder, suggestion generation, normalisation, the embedding or reranker
# model. It exists because a model can change inside the embed service with none of the
# key's other parts moving (§4.3).
ANSWER_CONTEXT_VERSION = 1

DEFAULT_TTL_SECONDS = 24 * 60 * 60  # 24 hours, with jitter on each write (§4.4)
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days
TTL_JITTER = 0.1  # each lifetime is multiplied by 1 ± 0.1

DEFAULT_PER_TENANT_ENTRIES = 256
DEFAULT_GLOBAL_ENTRIES = 10_000

MAX_OBJECT_BYTES = 16 * 1024  # a stored object larger than this is not written

CLIENT_TIMEOUT_SECONDS = 0.15  # connect and socket, as OPS-19 uses (§4.7)

_KEY_PREFIX = "eva:rc"
_GLOBAL_INDEX = f"{_KEY_PREFIX}:__idx:__all"

_WHITESPACE = re.compile(r"\s+")
_TRAILING = re.compile(r"[.!?]+$")


def _tenant_index(tenant_id: str | UUID) -> str:
    return f"{_KEY_PREFIX}:__idx:{tenant_id}"


def _as_str(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def normalise(question: str) -> str:
    """Fold only what cannot change the answer (§4.2).

    NFKC (so full-width ``？`` and ``…`` become their ASCII forms), case-folding,
    collapsed whitespace, and trailing ``. ? !`` removed. Every other character is
    kept — ``$30`` is not ``30%``, ``3.5 mm`` is not ``35 mm``, ``C++`` is not
    ``C#`` — and there is no stemming or synonym expansion, because one answer for two
    questions that retrieve different chunks is a correctness bug traded for a hit.
    """
    text = unicodedata.normalize("NFKC", question)
    text = text.casefold()
    text = _WHITESPACE.sub(" ", text).strip()
    text = _TRAILING.sub("", text)
    return text.strip()


@dataclass(frozen=True)
class CacheScope:
    """Everything that makes an answer valid, except the question itself (§4.1)."""

    tenant_id: UUID
    bot_id: UUID
    knowledge_set_id: UUID | None
    fingerprint: str
    model: str
    question: str


def policy_fingerprint(
    *,
    bot_name: str,
    bot_instructions: str,
    confidence_threshold: float,
    suggestion_settings: Any,
    tenant_settings: Any,
) -> str:
    """SHA-256 over the canonical serialisation of the fields that shape an answer.

    The whole tenant-settings object is hashed rather than a chosen subset: a settings
    save costs a few misses, whereas a relevant field left out of the list makes an
    answer stale and silently wrong. Every input is already loaded by
    ``conversation_context()``.
    """
    payload = {
        "answer_context_version": ANSWER_CONTEXT_VERSION,
        "bot_name": bot_name,
        "bot_instructions": bot_instructions,
        "confidence_threshold": float(confidence_threshold),
        "suggestion_settings": suggestion_settings,
        "tenant_settings": tenant_settings,
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ResponseCache:
    """Shared exact response cache over Redis (M8 / CONV-16).

    A ``None`` client disables the whole thing: every call is a miss or a no-op, which
    is the correct behaviour when Redis is not configured or unreachable.
    """

    def __init__(
        self,
        url: str | None,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        per_tenant_entries: int = DEFAULT_PER_TENANT_ENTRIES,
        global_entries: int = DEFAULT_GLOBAL_ENTRIES,
        client: Any = None,
        socket_timeout: float = CLIENT_TIMEOUT_SECONDS,
    ) -> None:
        self.ttl_seconds = _clamp_ttl(ttl_seconds)
        self.per_tenant_entries = max(1, int(per_tenant_entries))
        self.global_entries = max(self.per_tenant_entries, int(global_entries))
        self._client = client
        if self._client is None and url:
            try:
                import redis

                self._client = redis.Redis.from_url(
                    url,
                    socket_connect_timeout=socket_timeout,
                    socket_timeout=socket_timeout,
                )
            except Exception:  # noqa: BLE001 - a cache must not break the app
                logger.warning("redis response cache unavailable at import", exc_info=True)
                self._client = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    # --- key -------------------------------------------------------------

    def key(self, scope: CacheScope) -> str:
        """The full entry name. The question contributes only its digest."""
        digest = hashlib.sha256(normalise(scope.question).encode()).hexdigest()
        set_part = str(scope.knowledge_set_id) if scope.knowledge_set_id else "none"
        return (
            f"{_KEY_PREFIX}:{CACHE_VERSION}:{scope.tenant_id}:{scope.bot_id}:"
            f"{set_part}:{scope.fingerprint}:{scope.model}:{digest}"
        )

    # --- read / write ----------------------------------------------------

    def lookup(self, scope: CacheScope) -> tuple[str, dict | None]:
        """Read one entry, returning ``(outcome, entry)`` (§4.9).

        ``outcome`` is ``hit``, ``miss`` or ``error`` so the caller can raise the
        lookup counter and carry the result onto its log line and span. ``get`` is a
        thin wrapper for callers that only want the entry.
        """
        if self._client is None or not normalise(scope.question):
            return "miss", None
        name = self.key(scope)
        try:
            payload = self._client.get(name)
        except Exception:  # noqa: BLE001 - degrade to a miss
            logger.debug("redis response cache GET failed", exc_info=True)
            return "error", None
        if payload is None:
            return "miss", None
        entry = _decode_entry(payload)
        if entry is None:
            self._delete_quietly(name, scope.tenant_id)
            return "miss", None
        return "hit", entry

    def get(self, scope: CacheScope) -> dict | None:
        """Return the stored payload, or ``None`` on a miss, an error or corruption.

        A corrupt or incomplete object is deleted so the next write replaces it; a
        Redis error is a miss, never an exception (§4.4, §4.7).
        """
        return self.lookup(scope)[1]

    def put(self, scope: CacheScope, payload: dict) -> tuple[str, str]:
        """Store one answer under the full scope, enforcing sizes and caps (§4.4).

        Returns ``(result, reason)`` for the write counter (§4.9): ``stored`` with an
        empty reason, ``skipped`` with ``too large``/``disabled``, or ``error`` after a
        Redis failure. Never raises.
        """
        if self._client is None or not normalise(scope.question):
            return "skipped", "disabled"
        stored = {
            "answer": payload.get("answer"),
            "citations": payload.get("citations", []),
            "suggestions": payload.get("suggestions", []),
            "confidence": payload.get("confidence"),
            "model": payload.get("model", scope.model),
            "version": CACHE_VERSION,
            "stored_at": _now(),
        }
        try:
            body = json.dumps(stored, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            logger.debug("response cache payload is not serialisable; skipping")
            return "error", ""
        if len(body.encode()) > MAX_OBJECT_BYTES:
            return "skipped", "too large"
        name = self.key(scope)
        tenant_index = _tenant_index(scope.tenant_id)
        ttl = _jittered_ttl(self.ttl_seconds)
        try:
            pipe = self._client.pipeline()
            pipe.set(name, body, ex=ttl)
            pipe.zadd(tenant_index, {name: _now()})
            pipe.zadd(_GLOBAL_INDEX, {name: _now()})
            pipe.execute()
        except Exception:  # noqa: BLE001 - a failed cache write is not a failed turn
            logger.debug("redis response cache SET failed", exc_info=True)
            return "error", ""
        self._prune_expired(tenant_index)
        self._evict(tenant_index, self.per_tenant_entries)
        self._evict(_GLOBAL_INDEX, self.global_entries)
        return "stored", ""

    def index_size(self) -> int:
        """The global index's cardinality — the upper-bound entry gauge (§4.4 rule 5)."""
        if self._client is None:
            return 0
        try:
            return int(self._client.zcard(_GLOBAL_INDEX))
        except Exception:  # noqa: BLE001 - a scrape must not fail on the cache
            return 0

    def purge_tenant(self, tenant_id: UUID) -> int:
        """Drop every entry and index name of one tenant, and nothing of another.

        Called on publish, rollback and admin erasure (§4.10). Correctness does not
        depend on it — a changed key makes old entries unreachable — but it reclaims
        memory and, on erasure, removes an answer that may echo personal data.
        """
        if self._client is None:
            return 0
        tenant_index = _tenant_index(tenant_id)
        try:
            names = [_as_str(n) for n in self._client.zrange(tenant_index, 0, -1)]
            pipe = self._client.pipeline()
            if names:
                pipe.delete(*names)
            for name in names:
                pipe.zrem(_GLOBAL_INDEX, name)
            pipe.delete(tenant_index)
            pipe.execute()
            return len(names)
        except Exception:  # noqa: BLE001
            logger.debug("redis response cache purge failed", exc_info=True)
            return 0

    # --- internals -------------------------------------------------------

    def _prune_expired(self, tenant_index: str) -> None:
        """Drop index names whose entry has expired (Redis removed it) (§4.4 rule 4).

        An expired entry may stay named in the index until the next write or purge for
        that tenant; this is that moment. Without it the index — and so the gauge —
        would only ever grow.
        """
        try:
            names = [_as_str(n) for n in self._client.zrange(tenant_index, 0, -1)]
            dead = [n for n in names if not self._client.exists(n)]
            if not dead:
                return
            pipe = self._client.pipeline()
            for name in dead:
                pipe.zrem(tenant_index, name)
                pipe.zrem(_GLOBAL_INDEX, name)
            pipe.execute()
        except Exception:  # noqa: BLE001
            logger.debug("redis response cache prune failed", exc_info=True)

    def _evict(self, index: str, cap: int) -> None:
        """Trim one index to ``cap`` by deleting its oldest entries.

        The names to remove are read *before* the index is trimmed, and each is also
        removed from the other index, so an eviction never leaves a dangling name.
        """
        try:
            names = [_as_str(n) for n in self._client.zrange(index, 0, -1)]
            if len(names) <= cap:
                return
            excess = names[: len(names) - cap]
            pipe = self._client.pipeline()
            pipe.delete(*excess)
            for name in excess:
                pipe.zrem(index, name)
                other = self._sibling_index(index, name)
                if other is not None:
                    pipe.zrem(other, name)
            pipe.execute()
        except Exception:  # noqa: BLE001
            logger.debug("redis response cache eviction failed", exc_info=True)

    @staticmethod
    def _sibling_index(index: str, name: str) -> str | None:
        """The index the evicted name must also be removed from."""
        if index == _GLOBAL_INDEX:
            parts = name.split(":")
            # eva:rc:<version>:<tenant>:<bot>:<set>:<fp>:<model>:<digest>
            return _tenant_index(parts[3]) if len(parts) > 3 else None
        return _GLOBAL_INDEX

    def _delete_quietly(self, name: str, tenant_id: UUID) -> None:
        try:
            pipe = self._client.pipeline()
            pipe.delete(name)
            pipe.zrem(_tenant_index(tenant_id), name)
            pipe.zrem(_GLOBAL_INDEX, name)
            pipe.execute()
        except Exception:  # noqa: BLE001
            pass


def _decode_entry(payload: Any) -> dict | None:
    """Parse a stored object; ``None`` if it is corrupt, incomplete or the wrong version."""
    try:
        data = json.loads(_as_str(payload))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != CACHE_VERSION:
        return None
    if not isinstance(data.get("answer"), str):
        return None
    if not isinstance(data.get("citations"), list):
        return None
    if not isinstance(data.get("suggestions"), list):
        return None
    if not isinstance(data.get("model"), str):
        return None
    confidence = data.get("confidence")
    if confidence is not None and not isinstance(confidence, (int, float)):
        return None
    if not isinstance(data.get("stored_at"), (int, float)):
        return None
    return data


def _clamp_ttl(seconds: int) -> int:
    return max(MIN_TTL_SECONDS, min(MAX_TTL_SECONDS, int(seconds)))


def _jittered_ttl(base: int) -> int:
    return max(1, int(round(base * random.uniform(1 - TTL_JITTER, 1 + TTL_JITTER))))


def _now() -> float:
    import time

    return time.time()
