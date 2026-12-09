"""Reranker interface (RAG-06 seam, RAG-12 the wired implementation).

A reranker scores ``(question, chunk)`` jointly and reorders the fused candidates.
Per RETRIEVAL.md 6, a rerank failure degrades to the RRF order and never fails the
request; the response says ``reranked: false`` so the degradation is visible to the
eval harness instead of becoming silent drift.

R2 (= A). The reranker reorders; it does not re-decide confidence. ``RankedChunk.score``
stays the dense cosine similarity the floor is defined against, and the cross-encoder's
value goes in ``rerank_score``. Mixing a logit-derived score into a cosine floor is the
category error ``hybrid.py`` already refuses on the sparse path.
"""

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

from app.retrieval.hybrid import RankedChunk

logger = logging.getLogger(__name__)


@runtime_checkable
class Reranker(Protocol):
    def score(self, question: str, texts: list[str]) -> list[float]:
        """Relevance in [0, 1], one per text, same order as the input."""
        ...


class NoopReranker:
    """Rerank disabled for this tenant: keep the fused order."""

    def score(self, question: str, texts: list[str]) -> list[float]:
        raise NotImplementedError("NoopReranker must not be called")


class RemoteReranker:
    """Client for the ``/rerank`` endpoint of the shared ``embed`` service (RAG-12).

    R3 (= A) is self-hosted: the cross-encoder runs in the existing embed container, so
    no tenant text leaves the box and no sub-processor is added. This client is the same
    shape as ``RemoteEmbedder``: a blocking HTTP call the caller is responsible for
    offloading, and it lets timeouts and HTTP errors propagate — ``apply_rerank``
    catches them and degrades, which is the only place that policy belongs.
    """

    def __init__(self, url: str, *, timeout: float = 2.0) -> None:
        # Short by design: reranking is an optimisation on top of a fused list that is
        # already good enough to answer from. A two-second wait for a score that would
        # only have reordered them is worse than the fused order, so past the budget
        # the endpoint times out and apply_rerank degrades.
        self._url = url.rstrip("/")
        self._timeout = timeout

    def score(self, question: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        import httpx

        response = httpx.post(
            f"{self._url}/rerank",
            json={"question": question, "texts": texts},
            timeout=self._timeout,
        )
        response.raise_for_status()
        scores = response.json()["scores"]
        if len(scores) != len(texts):
            raise ValueError(
                f"reranker returned {len(scores)} scores for {len(texts)} texts"
            )
        return [float(s) for s in scores]


def reranker_from_settings(url: str | None, retrieval: dict | None) -> Reranker | None:
    """The reranker a turn should use, per ``tenants.settings.retrieval`` (R4 = off).

    Returns ``None`` unless the tenant opted in with ``rerank: true``. Default off is
    deliberate (R4): the stage is built and wired, but enablement is a golden-set
    measurement's decision, not a preference. A tenant with rerank on and no embed URL
    configured is also ``None`` — the endpoint cannot be reached, and failing closed to
    the fused order is the same answer ``apply_rerank`` gives on a timeout.
    """
    settings = retrieval or {}
    if not settings.get("rerank") or not url:
        return None
    return RemoteReranker(url)


def default_reranker(retrieval: dict | None) -> Reranker | None:
    """``reranker_from_settings`` against the deployment's embed service URL.

    One factory for the turn loop and the draft preview, so the two agree on whether a
    tenant has reranking at all. The URL is the embed service's, because R3 puts the
    cross-encoder there — there is no separate rerank host to configure.
    """
    from app.config import EMBEDDING_QUERY_URL

    return reranker_from_settings(EMBEDDING_QUERY_URL, retrieval)


def apply_rerank(
    reranker: Reranker | None,
    question: str,
    chunks: list[RankedChunk],
    *,
    keep: int,
    on: bool = True,
) -> tuple[list[RankedChunk], bool]:
    """Rerank ``chunks`` and keep the best ``keep``. Returns (chunks, reranked).

    Never raises: an exception or a malformed score list downgrades to the fused
    order, which is a worse ranking but a working product.

    R2 (= A): the score the reranker produces orders the list and lands in
    ``rerank_score``; ``score`` (the cosine) is copied through unchanged, so the floor
    downstream still reads similarity. The order is by ``rerank_score`` descending with
    the chunk id as a stable tie-break (the RRF tie-break), so identical inputs produce
    an identical order.
    """
    if not on or reranker is None or not chunks:
        return chunks[:keep], False

    try:
        scores = reranker.score(question, [c.text for c in chunks])
    except Exception:  # noqa: BLE001 - any reranker failure degrades, never fails
        logger.warning("rerank failed; falling back to fused order", exc_info=True)
        return chunks[:keep], False

    if len(scores) != len(chunks):
        logger.warning(
            "rerank returned %d scores for %d chunks; ignoring it",
            len(scores), len(chunks),
        )
        return chunks[:keep], False

    rescored = [
        RankedChunk(
            chunk_id=c.chunk_id,
            document_version_id=c.document_version_id,
            text=c.text,
            score=c.score,  # R2: the cosine floor value is preserved
            metadata=c.metadata,
            dense_score=c.dense_score,
            sparse_score=c.sparse_score,
            rrf_score=c.rrf_score,
            source_kind=c.source_kind,
            priority_weight=c.priority_weight,
            rerank_score=float(scored),
        )
        for c, scored in zip(chunks, scores, strict=True)
    ]
    rescored.sort(key=lambda c: (-(c.rerank_score or 0.0), str(c.chunk_id)))
    return rescored[:keep], True
