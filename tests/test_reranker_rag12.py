"""RAG-12: the wired reranker.

Covers four things the ruling separates, and keeps them separate here too:

* the embed service's ``/rerank`` endpoint (sigmoid, ordering, guards) — R3 = A;
* ``RemoteReranker`` (short timeout, HTTP errors propagate, length check);
* ``apply_rerank`` ordering and the R2 = A rule that the cosine ``score`` is preserved
  while the cross-encoder value lands in ``rerank_score``;
* the factory default (R4 = off) — a tenant without ``retrieval.rerank`` gets no
  reranker, and the stage stays a pass-through.

The endpoint tests do not import torch: they exercise the *pure* sigmoid and the
ordering logic against a stand-in model, because the real cross-encoder is 100 MB and
the CI image does not carry it. The container probe that proves the real model is a
live check recorded in the registry row, not a unit test.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path

import httpx
import pytest

from app.retrieval.hybrid import RankedChunk
from app.retrieval.rerank import (
    NoopReranker,
    RemoteReranker,
    apply_rerank,
    default_reranker,
    reranker_from_settings,
)

SERVICE_PATH = Path(__file__).resolve().parents[1] / "backend" / "embed" / "service.py"


@pytest.fixture(scope="module")
def service():
    """Import ``backend/embed/service.py`` under a private module name.

    No torch: the fixture stubs the model so this file loads in the API test image. The
    real cross-encoder is verified by the live container probe recorded in the registry.
    """
    spec = importlib.util.spec_from_file_location("eva_embed_service_rerank", SERVICE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["eva_embed_service_rerank"] = module
    spec.loader.exec_module(module)
    return module


def _chunk(text: str, score: float = 0.5) -> RankedChunk:
    return RankedChunk(uuid.uuid4(), uuid.uuid4(), text, score, {})


# --- embed service: sigmoid + ordering (the pure halves) ---------------------

def test_sigmoid_maps_logits_into_the_unit_interval(service) -> None:
    _sigmoid = service._sigmoid

    # The measured real logits from the ruling's probe.
    assert _sigmoid(-2.3243045806884766) == pytest.approx(0.0891, abs=1e-3)
    assert _sigmoid(-10.527194023132324) < 1e-3
    # A positive logit maps above 0.5; the model rarely emits one but the contract must
    # hold for any input a future model produces.
    assert _sigmoid(0.0) == pytest.approx(0.5)
    assert _sigmoid(5.0) > 0.99


def test_sigmoid_does_not_overflow_on_extreme_logits(service) -> None:
    _sigmoid = service._sigmoid

    # math.exp(1000) is inf; the clamp must keep the result finite and in [0, 1].
    assert _sigmoid(1000.0) == pytest.approx(1.0)
    assert _sigmoid(-1000.0) == pytest.approx(0.0, abs=1e-12)


def test_rerank_endpoint_orders_by_sigmoid_score_and_sizes_the_response(monkeypatch, service) -> None:
    """The endpoint returns one score per text, in input order, and a model name."""
    class FakeModel:
        def predict(self, pairs, show_progress_bar=False):
            assert show_progress_bar is False
            # High relevance first, low second: the caller must map by position.
            return [-1.0, -9.0]

    monkeypatch.setattr(service, "_load_reranker", lambda: FakeModel())
    response = service.rerank(
        service.RerankRequest(question="q", texts=["good", "bad"])
    )
    assert response.model == service.RERANK_MODEL_NAME
    assert len(response.scores) == 2
    assert response.scores[0] > response.scores[1]
    assert all(0.0 <= s <= 1.0 for s in response.scores)


def test_rerank_endpoint_rejects_a_blank_text(monkeypatch, service) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(service, "_load_reranker", lambda: object())
    with pytest.raises(HTTPException):
        service.rerank(service.RerankRequest(question="q", texts=["  "]))


def test_rerank_endpoint_caps_the_number_of_texts(service) -> None:
    with pytest.raises(Exception):
        service.RerankRequest(question="q", texts=["x"] * (service.MAX_RERANK_TEXTS + 1))


# --- RemoteReranker ----------------------------------------------------------

def test_remote_reranker_posts_and_returns_floats(monkeypatch) -> None:
    calls = {}

    def fake_post(url, json, timeout):
        calls["url"] = url
        calls["json"] = json
        calls["timeout"] = timeout
        return httpx.Response(200, json={"model": "m", "scores": [0.9, 0.1]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    reranker = RemoteReranker("http://embed:8080/", timeout=1.5)
    scores = reranker.score("question?", ["a", "b"])
    assert scores == [0.9, 0.1]
    assert calls["url"] == "http://embed:8080/rerank"
    assert calls["json"] == {"question": "question?", "texts": ["a", "b"]}
    assert calls["timeout"] == 1.5


def test_remote_reranker_empty_texts_skips_the_network(monkeypatch) -> None:
    def boom(*a, **k):
        raise AssertionError("must not call the network for zero texts")

    monkeypatch.setattr(httpx, "post", boom)
    assert RemoteReranker("http://embed:8080").score("q", []) == []


def test_remote_reranker_raises_on_http_error(monkeypatch) -> None:
    def fake_post(url, json, timeout):
        return httpx.Response(500, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(httpx.HTTPStatusError):
        RemoteReranker("http://embed:8080").score("q", ["a"])


def test_remote_reranker_raises_on_a_length_mismatch(monkeypatch) -> None:
    def fake_post(url, json, timeout):
        return httpx.Response(200, json={"model": "m", "scores": [0.5]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(ValueError):
        RemoteReranker("http://embed:8080").score("q", ["a", "b"])


def test_remote_reranker_propagates_a_timeout(monkeypatch) -> None:
    def fake_post(url, json, timeout):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(httpx.ReadTimeout):
        RemoteReranker("http://embed:8080").score("q", ["a"])


# --- apply_rerank: ordering, R2 preservation, degradation --------------------

class _Scorer:
    def __init__(self, mapping: dict[str, float]) -> None:
        self._mapping = mapping

    def score(self, question, texts):
        return [self._mapping[t] for t in texts]


def test_apply_rerank_orders_by_rerank_score_and_preserves_cosine() -> None:
    """R2 = A: order changes, ``score`` (the cosine) does not."""
    a = _chunk("a", score=0.72)
    b = _chunk("b", score=0.41)
    c = _chunk("c", score=0.55)
    ordered, reranked = apply_rerank(
        _Scorer({"a": 0.10, "b": 0.90, "c": 0.50}), "q", [a, b, c], keep=3,
    )
    assert reranked is True
    assert [chunk.text for chunk in ordered] == ["b", "c", "a"]
    # The cosine survives in the original field; the cross-encoder value is separate.
    assert {chunk.text: chunk.score for chunk in ordered} == {"a": 0.72, "b": 0.41, "c": 0.55}
    assert {chunk.text: chunk.rerank_score for chunk in ordered} == {
        "a": 0.10, "b": 0.90, "c": 0.50,
    }


def test_apply_rerank_off_keeps_the_fused_order_and_sets_no_score() -> None:
    a, b = _chunk("a", 0.5), _chunk("b", 0.5)
    ordered, reranked = apply_rerank(
        _Scorer({"a": 0.0, "b": 1.0}), "q", [a, b], keep=2, on=False,
    )
    assert reranked is False
    assert [c.text for c in ordered] == ["a", "b"]
    assert all(c.rerank_score is None for c in ordered)


def test_apply_rerank_without_a_reranker_is_a_pass_through() -> None:
    a, b = _chunk("a"), _chunk("b")
    ordered, reranked = apply_rerank(None, "q", [a, b], keep=2)
    assert reranked is False
    assert [c.text for c in ordered] == ["a", "b"]


def test_apply_rerank_degrades_on_a_reranker_exception() -> None:
    class Broken:
        def score(self, question, texts):
            raise RuntimeError("model crashed")

    a, b = _chunk("a"), _chunk("b")
    ordered, reranked = apply_rerank(Broken(), "q", [a, b], keep=2)
    assert reranked is False
    assert [c.text for c in ordered] == ["a", "b"]


def test_apply_rerank_degrades_on_a_short_score_list() -> None:
    a, b = _chunk("a"), _chunk("b")
    ordered, reranked = apply_rerank(_Scorer({"a": 0.9}), "q", [a, b], keep=2)
    assert reranked is False
    assert [c.text for c in ordered] == ["a", "b"]


def test_apply_rerank_keeps_only_top_keep() -> None:
    chunks = [_chunk(f"t{i}", 0.5) for i in range(5)]
    scorer = _Scorer({f"t{i}": float(i) for i in range(5)})
    ordered, reranked = apply_rerank(scorer, "q", chunks, keep=2)
    assert reranked is True
    assert [c.text for c in ordered] == ["t4", "t3"]


def test_apply_rerank_tie_breaks_on_chunk_id_for_a_stable_order() -> None:
    # Two chunks with the same rerank score: order must be by chunk id, not insertion,
    # so two identical runs produce identical output.
    a = RankedChunk(uuid.UUID(int=0), uuid.uuid4(), "a", 0.5, {})
    b = RankedChunk(uuid.UUID(int=1), uuid.uuid4(), "b", 0.5, {})
    ordered, _ = apply_rerank(_Scorer({"a": 0.5, "b": 0.5}), "q", [b, a], keep=2)
    assert [c.text for c in ordered] == ["a", "b"]


# --- factory: R4 = off ------------------------------------------------------

def test_factory_is_off_by_default() -> None:
    """R4 = off: no setting means no reranker, regardless of a configured URL."""
    assert reranker_from_settings("http://embed:8080", None) is None
    assert reranker_from_settings("http://embed:8080", {}) is None
    assert reranker_from_settings("http://embed:8080", {"rerank": False}) is None


def test_factory_returns_a_remote_reranker_only_when_opted_in() -> None:
    reranker = reranker_from_settings("http://embed:8080", {"rerank": True})
    assert isinstance(reranker, RemoteReranker)


def test_factory_returns_none_when_rerank_is_on_but_url_is_unset() -> None:
    """Rerank on with no embed URL cannot reach the model: fail closed to the fused order."""
    assert reranker_from_settings(None, {"rerank": True}) is None
    assert reranker_from_settings("", {"rerank": True}) is None


def test_default_reranker_reads_the_embedding_url(monkeypatch) -> None:
    monkeypatch.setattr("app.config.EMBEDDING_QUERY_URL", "http://embed:8080", raising=False)
    assert isinstance(default_reranker({"rerank": True}), RemoteReranker)
    assert default_reranker({"rerank": False}) is None


def test_noop_reranker_must_not_be_called() -> None:
    with pytest.raises(NotImplementedError):
        NoopReranker().score("q", ["a"])
