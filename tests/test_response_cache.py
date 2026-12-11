"""M8 / WP-51: the shared response cache module (CONV-16, CONV-17).

Authority: ``docs/RESPONSE-CACHE-BRIEF.md`` §4.1–4.4, §4.7, §4.10 and the WP-51 list in
§8. These tests cover the module in isolation — the turn is unchanged in this package,
so nothing here drives a conversation.

``FakeRedis`` stands in for the parts of redis-py the cache uses and records the ``ex``
argument of each write, which the lifetime test needs. It is deliberately small: a fake
that reimplemented Redis would make these tests assert the fake.
"""

from __future__ import annotations

import json
import uuid

import pytest

from app.conversation import response_cache as rc
from app.conversation.response_cache import CacheScope, ResponseCache, normalise

TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
BOT_1 = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
BOT_2 = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
SET_1 = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
SET_2 = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")


class FakeRedis:
    """In-memory stand-in for the commands the response cache issues."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.expires: dict[str, int] = {}

    # key/value
    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        if ex is not None:
            self.expires[key] = ex
        return True

    def delete(self, *keys):
        n = 0
        for k in keys:
            k = k.decode() if isinstance(k, bytes) else k
            # Redis DEL removes a key of any type: a string entry or a sorted-set index.
            n += 1 if self.store.pop(k, None) is not None else 0
            self.expires.pop(k, None)
            if self.zsets.pop(k, None) is not None:
                n += 1
        return n

    def exists(self, key):
        key = key.decode() if isinstance(key, bytes) else key
        return 1 if key in self.store else 0

    # sorted sets
    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(
            {_s(k): v for k, v in mapping.items()}
        )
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
        return 1 if self.zsets.get(key, {}).pop(_s(member), None) is not None else 0

    def zcard(self, key):
        return len(self.zsets.get(key, {}))

    def pipeline(self):
        return FakePipeline(self)


def _s(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


class FakePipeline:
    def __init__(self, fake: FakeRedis) -> None:
        self.fake = fake
        self.ops: list[tuple] = []

    def _q(self, name, a, kw):
        self.ops.append((name, a, kw))
        return self

    def set(self, *a, **kw):
        return self._q("set", a, kw)

    def zadd(self, *a, **kw):
        return self._q("zadd", a, kw)

    def zrem(self, *a):
        return self._q("zrem", a, {})

    def zremrangebyrank(self, *a):
        return self._q("zremrangebyrank", a, {})

    def delete(self, *a):
        return self._q("delete", a, {})

    def execute(self):
        return [getattr(self.fake, n)(*a, **kw) for n, a, kw in self.ops]


def _cache(**kw) -> ResponseCache:
    return ResponseCache(None, client=FakeRedis(), **kw)


def _scope(
    *,
    tenant=TENANT_A,
    bot=BOT_1,
    kset=SET_1,
    fingerprint="fp",
    model="deepseek-v4-pro",
    question="how long is shipping?",
) -> CacheScope:
    return CacheScope(
        tenant_id=tenant,
        bot_id=bot,
        knowledge_set_id=kset,
        fingerprint=fingerprint,
        model=model,
        question=question,
    )


def _payload(answer="Shipping takes 3-5 days.") -> dict:
    return {
        "answer": answer,
        "citations": [{"document_id": "d1", "page": 1}],
        "suggestions": ["Returns?", "Warranty?"],
        "confidence": 0.91,
        "model": "deepseek-v4-pro",
    }


# --- normalisation (§4.2) ----------------------------------------------------

def test_case_whitespace_and_trailing_question_fold_to_one_key():
    c = _cache()
    a = c.key(_scope(question="How long is shipping?"))
    b = c.key(_scope(question="  how   LONG  is   shipping  "))
    assert a == b
    assert normalise("How long is shipping?") == "how long is shipping"


def test_punctuation_that_changes_meaning_is_kept():
    c = _cache()
    # $30 vs 30%, 3.5 mm vs 35 mm, C++ vs C# — none may collide.
    assert c.key(_scope(question="$30")) != c.key(_scope(question="30%"))
    assert c.key(_scope(question="3.5 mm")) != c.key(_scope(question="35 mm"))
    assert c.key(_scope(question="C++")) != c.key(_scope(question="C#"))


def test_no_stemming_or_synonyms():
    c = _cache()
    assert c.key(_scope(question="refund")) != c.key(_scope(question="return"))


def test_empty_after_normalisation_is_never_addressed():
    c = _cache()
    # A question that normalises to empty is not looked up and not stored.
    assert c.get(_scope(question="   ?!  ")) is None
    c.put(_scope(question=" ?! "), _payload())
    assert c._client.store == {}


# --- scope (§4.1) ------------------------------------------------------------

@pytest.mark.parametrize(
    "override",
    [
        {"tenant": TENANT_B},
        {"bot": BOT_2},
        {"kset": SET_2},
        {"kset": None},
        {"fingerprint": "other"},
        {"model": "other-model"},
    ],
)
def test_each_scope_part_changes_the_key(override):
    c = _cache()
    assert c.key(_scope()) != c.key(_scope(**override))


# --- fingerprint (§4.3) ------------------------------------------------------

def test_fingerprint_changes_with_each_answer_shaping_field():
    base = dict(
        bot_name="Acme",
        bot_instructions="Be brief.",
        confidence_threshold=0.55,
        suggestion_settings={"on": True},
        tenant_settings={"handover": {"email": "a@b.c"}},
    )
    ref = rc.policy_fingerprint(**base)
    for field, value in [
        ("bot_name", "Acme2"),
        ("bot_instructions", "Be verbose."),
        ("confidence_threshold", 0.6),
        ("suggestion_settings", {"on": False}),
        ("tenant_settings", {"handover": {"email": "x@y.z"}}),
    ]:
        changed = dict(base)
        changed[field] = value
        assert rc.policy_fingerprint(**changed) != ref, field


def test_raising_answer_context_version_changes_the_fingerprint(monkeypatch):
    base = dict(
        bot_name="Acme",
        bot_instructions="Be brief.",
        confidence_threshold=0.55,
        suggestion_settings={},
        tenant_settings={},
    )
    ref = rc.policy_fingerprint(**base)
    monkeypatch.setattr(rc, "ANSWER_CONTEXT_VERSION", rc.ANSWER_CONTEXT_VERSION + 1)
    assert rc.policy_fingerprint(**base) != ref


# --- read / write, corruption (§4.4) -----------------------------------------

def test_round_trip_returns_the_stored_object():
    c = _cache()
    c.put(_scope(), _payload())
    got = c.get(_scope())
    assert got["answer"] == "Shipping takes 3-5 days."
    assert got["citations"] == [{"document_id": "d1", "page": 1}]
    assert got["suggestions"] == ["Returns?", "Warranty?"]
    assert got["confidence"] == 0.91


def test_a_different_scope_is_a_miss():
    c = _cache()
    c.put(_scope(), _payload())
    assert c.get(_scope(tenant=TENANT_B)) is None


def test_corrupt_object_is_deleted_and_treated_as_a_miss():
    c = _cache()
    c.put(_scope(), _payload())
    name = c.key(_scope())
    c._client.store[name] = b"{not json"
    assert c.get(_scope()) is None
    assert name not in c._client.store  # deleted on read


def test_incomplete_object_is_a_miss():
    c = _cache()
    name = c.key(_scope())
    # Missing 'model' and wrong version.
    c._client.store[name] = json.dumps(
        {"answer": "x", "citations": [], "suggestions": [], "confidence": 0.5,
         "stored_at": 1.0, "version": "v1"}
    ).encode()
    assert c.get(_scope()) is None


def test_wrong_cache_version_alone_is_a_miss():
    """Every other field is valid; only the version differs. Raising the constant is
    how a key/shape change retires old entries, so the version must be checked on its
    own and not merely be masked by another missing field."""
    c = _cache()
    obj = {
        "answer": "x", "citations": [], "suggestions": [], "confidence": 0.5,
        "model": "m", "stored_at": 1.0, "version": "v1",
    }
    c._client.store[c.key(_scope())] = json.dumps(obj).encode()
    assert c.get(_scope()) is None


def test_object_over_16_kib_is_not_stored():
    c = _cache()
    c.put(_scope(), _payload(answer="x" * (16 * 1024 + 100)))
    assert c.get(_scope()) is None
    assert c._client.store == {}


# --- lifetime (§4.4) ---------------------------------------------------------

def test_written_lifetime_is_within_jitter_band():
    c = _cache(ttl_seconds=1000, per_tenant_entries=1000, global_entries=1000)
    # distinct questions so each write is a separate key (same key would overwrite)
    for i in range(30):
        c.put(_scope(question=f"question {i}"), _payload())
    # every recorded expiry within ±10% of the configured 1000 s
    assert len(c._client.expires) == 30
    for ex in c._client.expires.values():
        assert 900 <= ex <= 1100
    # and the lifetime is actually jittered — a fixed value sits in band but is not
    # jitter, which is what defeats synchronized expiry.
    assert len(set(c._client.expires.values())) > 1


def test_configured_lifetime_is_clamped():
    assert _cache(ttl_seconds=1).ttl_seconds == rc.MIN_TTL_SECONDS
    assert _cache(ttl_seconds=10**9).ttl_seconds == rc.MAX_TTL_SECONDS


# --- caps and indexes (§4.4) -------------------------------------------------

def test_per_tenant_cap_holds_after_more_writes_than_the_cap():
    c = _cache(per_tenant_entries=3, global_entries=100)
    for i in range(6):
        c.put(_scope(question=f"question {i}"), _payload(f"a{i}"))
    idx = rc._tenant_index(TENANT_A)
    assert c._client.zcard(idx) <= 3
    # the three most recent survive
    assert c.get(_scope(question="question 5")) is not None
    assert c.get(_scope(question="question 0")) is None


def test_overall_cap_holds_after_more_writes_than_the_cap():
    # §4.8 enforces global >= per-tenant, so make the per-tenant cap the smaller of
    # the two; the global trim is then the one under test, across six tenants.
    c = _cache(per_tenant_entries=1, global_entries=3)
    tenants = [uuid.uuid4() for _ in range(6)]
    for i, t in enumerate(tenants):
        c.put(_scope(tenant=t, question=f"q {i}"), _payload(f"a{i}"))
    assert c._client.zcard(rc._GLOBAL_INDEX) <= 3


def test_evicting_one_tenant_never_touches_another():
    c = _cache(per_tenant_entries=2, global_entries=100)
    for i in range(5):
        c.put(_scope(tenant=TENANT_A, question=f"a{i}"), _payload(f"a{i}"))
    c.put(_scope(tenant=TENANT_B, question="b0"), _payload("b0"))
    assert c.get(_scope(tenant=TENANT_B, question="b0")) is not None


def test_no_index_exceeds_its_cap_after_any_write():
    c = _cache(per_tenant_entries=2, global_entries=4)
    for i in range(8):
        c.put(_scope(tenant=TENANT_A if i % 2 else TENANT_B, question=f"q{i}"), _payload())
    assert c._client.zcard(rc._tenant_index(TENANT_A)) <= 2
    assert c._client.zcard(rc._tenant_index(TENANT_B)) <= 2
    assert c._client.zcard(rc._GLOBAL_INDEX) <= 4


def test_expired_name_is_pruned_from_the_index_on_the_next_write():
    """§4.4 rules 2–4: an index may name an expired entry until the next write."""
    c = _cache(per_tenant_entries=100, global_entries=100)
    c.put(_scope(question="first"), _payload())
    name = c.key(_scope(question="first"))
    idx = rc._tenant_index(TENANT_A)
    assert name in [_s(n) for n in c._client.zrange(idx, 0, -1)]

    # Simulate Redis expiring the entry (name lingers in the index).
    del c._client.store[name]
    assert name in [_s(n) for n in c._client.zrange(idx, 0, -1)]

    # Next write for this tenant prunes it.
    c.put(_scope(question="second"), _payload())
    assert name not in [_s(n) for n in c._client.zrange(idx, 0, -1)]
    assert name not in [_s(n) for n in c._client.zrange(rc._GLOBAL_INDEX, 0, -1)]


def test_evicted_name_is_removed_from_both_indexes():
    c = _cache(per_tenant_entries=2, global_entries=100)
    for i in range(5):
        c.put(_scope(question=f"q{i}"), _payload())
    oldest = c.key(_scope(question="q0"))
    assert oldest not in [_s(n) for n in c._client.zrange(rc._tenant_index(TENANT_A), 0, -1)]
    assert oldest not in [_s(n) for n in c._client.zrange(rc._GLOBAL_INDEX, 0, -1)]


# --- purge (§4.10) -----------------------------------------------------------

def test_purge_removes_tenant_names_from_the_global_index_too():
    """Purge must clear A's names from *both* indexes; leaving them in the global one
    would let the global cap count ghost names and never trim them."""
    c = _cache()
    for i in range(3):
        c.put(_scope(tenant=TENANT_A, question=f"a{i}"), _payload(f"a{i}"))
    c.put(_scope(tenant=TENANT_B, question="b0"), _payload("b0"))
    a_names_before = [n for n in c._client.zrange(rc._GLOBAL_INDEX, 0, -1) if str(TENANT_A) in _s(n)]
    assert len(a_names_before) == 3

    c.purge_tenant(TENANT_A)

    assert not any(str(TENANT_A) in _s(n) for n in c._client.zrange(rc._GLOBAL_INDEX, 0, -1))
    assert any(str(TENANT_B) in _s(n) for n in c._client.zrange(rc._GLOBAL_INDEX, 0, -1))


def test_purge_removes_one_tenant_and_leaves_another():
    c = _cache()
    for i in range(3):
        c.put(_scope(tenant=TENANT_A, question=f"a{i}"), _payload(f"a{i}"))
    c.put(_scope(tenant=TENANT_B, question="b0"), _payload("b0"))

    removed = c.purge_tenant(TENANT_A)

    assert removed == 3
    assert c.get(_scope(tenant=TENANT_A, question="a0")) is None
    assert c.get(_scope(tenant=TENANT_B, question="b0")) is not None
    assert c._client.zcard(rc._tenant_index(TENANT_A)) == 0
    # B's name survives in the global index
    assert any(
        str(TENANT_B) in _s(n) for n in c._client.zrange(rc._GLOBAL_INDEX, 0, -1)
    )


# --- failure handling (§4.7) -------------------------------------------------

def test_a_raising_client_returns_a_miss_and_raises_nothing():
    class Broken:
        def get(self, *a, **kw):
            raise ConnectionError("redis down")

        def pipeline(self):
            raise ConnectionError("redis down")

    c = ResponseCache(None, client=Broken())
    assert c.get(_scope()) is None
    c.put(_scope(), _payload())  # must not raise
    assert c.purge_tenant(TENANT_A) == 0  # must not raise


def test_disabled_cache_is_a_no_op():
    c = ResponseCache(None)
    assert c.enabled is False
    assert c.get(_scope()) is None
    c.put(_scope(), _payload())
    assert c.purge_tenant(TENANT_A) == 0
