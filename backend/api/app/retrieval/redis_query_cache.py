"""Shared (Redis) query-embedding cache — OPS-19.

The in-process ``QueryEmbeddingCache`` is correct but per worker: with two API
workers each keeps its own 128 entries, so a question asked on worker A is a miss
on worker B and the effective hit rate roughly halves. This module adds a second
tier in Redis so every worker sees the same entries.

Design constraints, each of which is a decision rather than a detail:

* **Tenant-scoped keys, always.** A vector is a pure function of (model, text), so
  sharing across tenants would be *technically* safe — and wrong. A cache hit would
  then be observable evidence that another tenant asked the same question, and a
  support question can itself be sensitive. ``tenant_id`` stays in the key.

* **Per-tenant budget, not a global LRU.** A single global entry cap lets one heavy
  tenant evict every other tenant's entries, collapsing the hit rate to ~0 for
  everyone. The cap is therefore applied per tenant prefix, by trimming each
  tenant's own index set.

* **Redis down is a miss, never an error.** The embed call is on the critical path
  of a customer turn; a side-car outage must cost latency, not availability. Every
  Redis operation is wrapped and degrades to ``None`` — and a Redis *write* failure
  must not fail a turn whose embedding already succeeded.

* **The in-process tier stays.** It costs nothing and turns a repeat question into a
  dict lookup instead of a Redis round trip. Redis is the shared tier behind it.

Vector encoding: float32 little-endian, 1024 dims = 4 KiB per entry. JSON would be
~4x larger and slower to parse for no benefit; a dtype tag is stored alongside so a
future model change cannot decode one model's bytes as another's.
"""

from __future__ import annotations

import logging
import math
import struct
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

# Default per-tenant entry budget. 128 matches the in-process tier's default so the
# two tiers are sized alike; a deployment may raise it for a tenant with more
# repeat traffic.
DEFAULT_PER_TENANT_ENTRIES = 128


def _key_prefix(tenant_id: str | UUID) -> str:
    return f"eva:emb:{tenant_id}"


def _entry_key(tenant_id: str | UUID, model_key: str, dimension: int, digest: str) -> str:
    return f"{_key_prefix(tenant_id)}:{model_key}:{int(dimension)}:{digest}"


def _index_key(tenant_id: str | UUID) -> str:
    """Per-tenant set of entry keys, used only to enforce the per-tenant budget."""
    return f"{_key_prefix(tenant_id)}:__index"


def encode_vector(vector: list[float], dimension: int) -> bytes:
    """float32 little-endian. Raises on a dimension mismatch rather than truncating."""
    if len(vector) != dimension:
        raise ValueError(f"vector has {len(vector)} dims, expected {dimension}")
    return struct.pack(f"<{dimension}f", *vector)


def decode_vector(payload: bytes, dimension: int) -> list[float] | None:
    """Return the vector, or ``None`` if the bytes are not the expected shape.

    A corrupt or foreign entry is a miss, not an exception: the caller then embeds,
    which is always correct.
    """
    expected = dimension * 4
    if len(payload) != expected:
        return None
    values = struct.unpack(f"<{dimension}f", payload)
    if any(math.isnan(v) or math.isinf(v) for v in values):
        return None
    return list(values)


class RedisQueryCache:
    """Second-tier query-vector cache shared by all API workers (OPS-19).

    Construct once per process; ``get``/``put`` are called on the turn path and must
    never raise. A ``None`` client disables the tier entirely, which is the correct
    behaviour when Redis is not configured.
    """

    def __init__(
        self,
        url: str | None,
        *,
        per_tenant_entries: int = DEFAULT_PER_TENANT_ENTRIES,
        ttl_seconds: int = 24 * 60 * 60,
        client: Any = None,
        socket_timeout: float = 0.15,
    ) -> None:
        self.per_tenant_entries = max(1, int(per_tenant_entries))
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.hits = 0
        self.misses = 0
        self.errors = 0
        self._client = client
        if self._client is None and url:
            try:
                import redis

                self._client = redis.Redis.from_url(
                    url,
                    socket_connect_timeout=socket_timeout,
                    socket_timeout=socket_timeout,
                )
            except Exception:  # noqa: BLE001 - a cache tier must not break the app
                logger.warning("redis query cache unavailable at import", exc_info=True)
                self._client = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def get(
        self,
        tenant_id: str | UUID,
        model_key: str,
        dimension: int,
        digest: str,
    ) -> list[float] | None:
        """Exact-hit lookup. A miss, an error and a corrupt entry are all ``None``."""
        if self._client is None:
            return None
        key = _entry_key(tenant_id, model_key, dimension, digest)
        try:
            payload = self._client.get(key)
        except Exception:  # noqa: BLE001 - degrade to embed, never fail the turn
            self.errors += 1
            logger.debug("redis query cache GET failed", exc_info=True)
            return None
        if payload is None:
            self.misses += 1
            return None
        vector = decode_vector(payload, dimension)
        if vector is None:
            # Corrupt or wrong-shape: drop it so the next write replaces it.
            self._delete_quietly(key, tenant_id)
            self.misses += 1
            return None
        self.hits += 1
        return vector

    def put(
        self,
        tenant_id: str | UUID,
        model_key: str,
        dimension: int,
        digest: str,
        vector: list[float],
    ) -> None:
        """Store a vector and enforce this tenant's own entry budget."""
        if self._client is None:
            return
        try:
            payload = encode_vector(vector, dimension)
        except ValueError:
            logger.warning("refusing to cache a %d-dim vector for a %d-dim store",
                           len(vector), dimension)
            return
        key = _entry_key(tenant_id, model_key, dimension, digest)
        index = _index_key(tenant_id)
        try:
            pipe = self._client.pipeline()
            pipe.set(key, payload, ex=self.ttl_seconds)
            pipe.zadd(index, {key: _now()})
            pipe.execute()
        except Exception:  # noqa: BLE001 - a failed cache write is not a failed turn
            self.errors += 1
            logger.debug("redis query cache SET failed", exc_info=True)
            return
        self._evict(tenant_id, index)

    def _evict(self, tenant_id: str | UUID, index: str) -> None:
        """Drop this tenant's oldest entries beyond its budget.

        The evicted *names* are read before they are trimmed, because
        ``zremrangebyrank`` reports only a count. Reading the index afterwards — the
        first version of this method — found the index already trimmed and deleted
        nothing, so entries accumulated while the index said otherwise. The test
        ``test_per_tenant_budget_evicts_only_that_tenant`` is what caught it.
        """
        try:
            live = self._client.zrange(index, 0, -1)
            if len(live) <= self.per_tenant_entries:
                return
            excess = live[: len(live) - self.per_tenant_entries]
            pipe = self._client.pipeline()
            pipe.delete(*excess)
            pipe.zremrangebyrank(index, 0, len(excess) - 1)
            pipe.execute()
        except Exception:  # noqa: BLE001
            self.errors += 1
            logger.debug("redis query cache eviction failed", exc_info=True)

    def _delete_quietly(self, key: str, tenant_id: str | UUID) -> None:
        try:
            pipe = self._client.pipeline()
            pipe.delete(key)
            pipe.zrem(_index_key(tenant_id), key)
            pipe.execute()
        except Exception:  # noqa: BLE001
            self.errors += 1

    def stats(self) -> dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "errors": self.errors,
            "enabled": 1 if self.enabled else 0,
        }

    def clear_tenant(self, tenant_id: str | UUID) -> None:
        """Drop one tenant's entries. Not needed on publish (see below), but kept for
        an operator who wants to reclaim memory or reset a tenant."""
        if self._client is None:
            return
        try:
            index = _index_key(tenant_id)
            keys = self._client.zrange(index, 0, -1)
            pipe = self._client.pipeline()
            if keys:
                pipe.delete(*keys)
            pipe.delete(index)
            pipe.execute()
        except Exception:  # noqa: BLE001
            self.errors += 1


def _now() -> float:
    import time

    return time.time()
