"""OPS-19: the shared Redis query cache and its wiring into embed_query.

The in-process tier is covered by the existing embedding tests; these are the
properties that only exist once the cache is shared across workers.
"""

from __future__ import annotations

import uuid

import asyncio

import pytest

from app.retrieval import embedding
from app.retrieval.redis_query_cache import (
    RedisQueryCache,
    decode_vector,
    encode_vector,
)


class FakeRedis:
    """Minimal in-memory stand-in for the parts of redis-py this cache uses.

    Deliberately small: the cache's own logic is what is under test, and a fake that
    reimplements Redis would make the test assert the fake.
    """

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    # --- key/value -----------------------------------------------------------
    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        return True

    def delete(self, *keys):
        n = 0
        for k in keys:
            if isinstance(k, bytes):
                k = k.decode()
            n += 1 if self.store.pop(k, None) is not None else 0
            self.zsets.get("", {}).pop(k, None)
        return n

    def exists(self, key):
        if isinstance(key, bytes):
            key = key.decode()
        return 1 if key in self.store else 0

    # --- sorted sets ---------------------------------------------------------
    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def zrange(self, key, start, end):
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        if end == -1:
            end = len(items) - 1
        return [k.encode() for k, _ in items[start : end + 1]]

    def zremrangebyrank(self, key, start, end):
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        if end < 0:
            end = len(items) + end
        drop = [k for k, _ in items[start : end + 1]]
        for k in drop:
            self.zsets.get(key, {}).pop(k, None)
        return len(drop)

    def zrem(self, key, member):
        if isinstance(member, bytes):
            member = member.decode()
        return 1 if self.zsets.get(key, {}).pop(member, None) is not None else 0

    def pipeline(self):
        return FakePipeline(self)


class FakePipeline:
    def __init__(self, fake: FakeRedis) -> None:
        self.fake = fake
        self.ops: list[tuple] = []

    def set(self, *a, **kw):
        self.ops.append(("set", a, kw)); return self

    def zadd(self, *a, **kw):
        self.ops.append(("zadd", a, kw)); return self

    def zremrangebyrank(self, *a):
        self.ops.append(("zremrangebyrank", a, {})); return self

    def zrem(self, *a):
        self.ops.append(("zrem", a, {})); return self

    def delete(self, *a):
        self.ops.append(("delete", a, {})); return self

    def execute(self):
        out = []
        for name, a, kw in self.ops:
            out.append(getattr(self.fake, name)(*a, **kw))
        return out


TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _vec(seed: float, dim: int = 8) -> list[float]:
    return [seed + i * 0.1 for i in range(dim)]


def test_vector_round_trip_is_exact_float32():
    vec = _vec(1.0)
    assert decode_vector(encode_vector(vec, 8), 8) == pytest.approx(vec, rel=1e-6)


def test_encode_rejects_a_dimension_mismatch():
    with pytest.raises(ValueError):
        encode_vector([1.0] * 4, 8)


def test_decode_rejects_wrong_length_and_nan():
    assert decode_vector(b"\x00" * 5, 8) is None  # truncated
    import struct

    nan = struct.pack("<8f", *([float("nan")] * 8))
    assert decode_vector(nan, 8) is None


def test_a_tenant_never_reads_another_tenants_vector():
    """The whole point of keeping tenant_id in the key."""
    fake = FakeRedis()
    cache = RedisQueryCache(None, client=fake)
    vec = _vec(2.0)
    cache.put(TENANT_A, "bge-m3", 8, "deadbeef", vec)

    assert cache.get(TENANT_B, "bge-m3", 8, "deadbeef") is None
    assert cache.get(TENANT_A, "bge-m3", 8, "deadbeef") == pytest.approx(vec, rel=1e-6)


def test_model_and_dimension_are_part_of_the_key():
    """A model change is a new vector space (ARCHITECTURE 16.1)."""
    fake = FakeRedis()
    cache = RedisQueryCache(None, client=fake)
    cache.put(TENANT_A, "bge-m3", 8, "digest", _vec(3.0))

    assert cache.get(TENANT_A, "other-model", 8, "digest") is None
    assert cache.get(TENANT_A, "bge-m3", 16, "digest") is None


def test_per_tenant_budget_evicts_only_that_tenant():
    fake = FakeRedis()
    cache = RedisQueryCache(None, client=fake, per_tenant_entries=2)

    for i in range(4):
        cache.put(TENANT_A, "m", 8, f"a{i}", _vec(float(i)))
    cache.put(TENANT_B, "m", 8, "b0", _vec(9.0))

    # A is trimmed to 2 of its 4 (the two most recent survive)
    assert cache.get(TENANT_A, "m", 8, "a0") is None
    assert cache.get(TENANT_A, "m", 8, "a3") is not None
    # B is untouched by A's churn: this is the multi-tenant property
    assert cache.get(TENANT_B, "m", 8, "b0") is not None


def test_redis_errors_degrade_to_a_miss_and_never_raise():
    class Broken:
        def get(self, *a, **kw):
            raise ConnectionError("redis down")

        def pipeline(self):
            raise ConnectionError("redis down")

    cache = RedisQueryCache(None, client=Broken())
    assert cache.get(TENANT_A, "m", 8, "x") is None
    cache.put(TENANT_A, "m", 8, "x", _vec(1.0))  # must not raise
    assert cache.errors >= 1


def test_disabled_tier_is_a_no_op():
    cache = RedisQueryCache(None)
    assert cache.enabled is False
    assert cache.get(TENANT_A, "m", 8, "x") is None
    cache.put(TENANT_A, "m", 8, "x", _vec(1.0))


def test_embed_query_reads_the_shared_tier_before_embedding(monkeypatch):
    asyncio.run(_shared_tier_case(monkeypatch))


async def _shared_tier_case(monkeypatch):
    """The wiring: a shared hit must skip the embed call entirely."""
    calls = {"embed": 0}

    class CountingProvider:
        key = "bge-m3"
        dimension = 8

        def embed(self, texts):
            calls["embed"] += 1
            return [_vec(5.0)]

    fake = FakeRedis()
    shared = RedisQueryCache(None, client=fake)
    monkeypatch.setattr(embedding, "_shared_cache", shared)
    monkeypatch.setattr(embedding, "_query_cache", embedding.QueryEmbeddingCache())

    provider = CountingProvider()
    text = "how long does shipping take"

    # First call: both tiers miss, embed runs once, both tiers are written.
    first = await embedding.embed_query(provider, tenant_id=TENANT_A, text=text)
    assert calls["embed"] == 1

    # Second call on the same text: in-process hit, still one embed.
    await embedding.embed_query(provider, tenant_id=TENANT_A, text=text)
    assert calls["embed"] == 1

    # A fresh worker (empty in-process tier) must hit the shared tier.
    monkeypatch.setattr(embedding, "_query_cache", embedding.QueryEmbeddingCache())
    second = await embedding.embed_query(provider, tenant_id=TENANT_A, text=text)
    assert calls["embed"] == 1, "a shared hit must not re-embed"
    assert second == pytest.approx(first, rel=1e-6)


def test_embed_query_does_not_share_vectors_across_tenants(monkeypatch):
    asyncio.run(_tenant_isolation_case(monkeypatch))


async def _tenant_isolation_case(monkeypatch):
    calls = {"embed": 0}

    class CountingProvider:
        key = "bge-m3"
        dimension = 8

        def embed(self, texts):
            calls["embed"] += 1
            return [_vec(5.0)]

    fake = FakeRedis()
    monkeypatch.setattr(embedding, "_shared_cache", RedisQueryCache(None, client=fake))
    monkeypatch.setattr(embedding, "_query_cache", embedding.QueryEmbeddingCache())

    provider = CountingProvider()
    text = "how long does shipping take"
    await embedding.embed_query(provider, tenant_id=TENANT_A, text=text)
    await embedding.embed_query(provider, tenant_id=TENANT_B, text=text)

    assert calls["embed"] == 2, "tenant B must pay for its own embed, not read A's vector"
