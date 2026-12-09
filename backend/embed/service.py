"""Embedding service: one BGE-M3 instance, shared by ingestion and query.

Why a separate process instead of embedding inline:

* BGE-M3 is ~3.2 GiB resident (measured, PLAN 8.2). Giving it to the API and the
  worker separately would mean two copies — 6.4 GiB — for one model.
* Query embedding must use the *same* model as ingestion, or the vectors live in
  different spaces and ranking silently breaks. Pointing both at one service makes
  that impossible to get wrong.

The interface is deliberately tiny: ``POST /embed {"texts": [...]}`` returns
``{"model": ..., "dimension": ..., "vectors": [[...]]}``. Callers verify the model
key, so a misconfigured client fails loudly instead of comparing incomparable
vectors.
"""

import logging
import math
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MODEL_NAME = os.environ.get("EMBEDDING_MODEL_NAME", "BAAI/bge-m3")
MODEL_KEY = os.environ.get("EMBEDDING_MODEL_KEY", "bge-m3")
BATCH_SIZE = int(os.environ.get("EMBEDDING_BATCH_SIZE", "8"))
MAX_BATCH = int(os.environ.get("EMBEDDING_MAX_BATCH", "64"))

# OPS-17. compose caps this container at 2.0 CPUs, but torch defaults its OpenMP pool
# to the *host* core count (8 here) and runs every inference on 8 threads over 2 cores
# — measured ~12x slower than pinning to the cap (PLAN 8.52). This constant is the
# fallback when the cgroup limit cannot be read; the effective limit is read from the
# cgroup at load time so the pinning follows the cap if it changes.
EMBED_CPU_THREADS = int(os.environ.get("EMBED_CPU_THREADS", "2"))


def _effective_cpu_limit(cgroup_root: str = "/sys/fs/cgroup") -> int:
    """The container's CPU quota, in whole cores, or ``EMBED_CPU_THREADS`` if unreadable.

    cgroup v2 exposes ``cpu.max`` as ``"<quota> <period>"`` (``"max"`` = no limit);
    v1 exposes the quota and period in two files. Both are read here rather than calling
    a helper library, because the pinning has to work before any dependency is imported.
    ``cgroup_root`` is a seam for tests; production always uses the default.
    """
    root = Path(cgroup_root)
    try:
        fields = (root / "cpu.max").read_text().split()
        if len(fields) >= 2 and fields[0] != "max":
            quota, period = int(fields[0]), int(fields[1])
            if quota > 0 and period > 0:
                return max(1, math.ceil(quota / period))
    except (FileNotFoundError, ValueError, NotADirectoryError):
        pass
    try:
        quota = int((root / "cpu" / "cpu.cfs_quota_us").read_text())
        period = int((root / "cpu" / "cpu.cfs_period_us").read_text())
        if quota > 0 and period > 0:
            return max(1, math.ceil(quota / period))
    except (FileNotFoundError, ValueError, NotADirectoryError):
        pass
    return EMBED_CPU_THREADS


def _configure_threads(torch_module=None) -> int:
    """Pin torch's intra-op threads to the container's own CPU limit (OPS-17).

    Returns the thread count it set, so a caller (or a probe) can assert it. The
    inter-op call may be made only once per process and raises ``RuntimeError`` on a
    second attempt; that is expected — the first call is the one that matters — so it
    is swallowed. ``set_num_threads`` is safe to call repeatedly.
    """
    target = min(os.cpu_count() or 1, _effective_cpu_limit())
    if torch_module is None:  # pragma: no cover - exercised in the container, not CI
        import torch as torch_module
    torch_module.set_num_threads(target)
    try:
        torch_module.set_num_interop_threads(1)
    except RuntimeError:
        pass  # already configured earlier in this process
    return target


# Earliest safe point: configure before the lifespan loads the encoder, so the first
# forward pass does not run on 8 threads against 2 cores. Import-guarded because the
# API test image carries no torch and imports this module only to exercise its shape.
try:
    import torch as _torch

    _configure_threads(_torch)
except ImportError:  # pragma: no cover - the test image has no torch
    _torch = None

# RAG-12 (R3 = A). The reranker is a self-hosted cross-encoder served from this same
# process, because torch and sentence-transformers already live here and a new
# container would be a new dependency and sub-processor for a ~90 MB CPU model. It is
# loaded lazily on the first /rerank call, never at startup: a deployment that never
# enables reranking must not pay its load time on every boot.
RERANK_MODEL_NAME = os.environ.get(
    "RERANK_MODEL_NAME", "cross-encoder/ms-marco-MiniLM-L-6-v2"
)
MAX_RERANK_TEXTS = int(os.environ.get("RERANK_MAX_TEXTS", "64"))

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Load eagerly: the first client request should not pay the ~30 s load.
    _load()
    yield


app = FastAPI(title="EVA embeddings", version="0.1.0", lifespan=lifespan)

_model = None
# Encoding is CPU-bound; a lock keeps concurrent requests from thrashing cores and
# inflating memory beyond the container budget.
_lock = threading.Lock()


class EmbedRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=MAX_BATCH)


class EmbedResponse(BaseModel):
    model: str
    dimension: int
    vectors: list[list[float]]


def _load():
    global _model
    if _model is None:
        # OPS-17: pin intra-op threads to the CPU cap before the encoder's first pass.
        # Idempotent with the module-level call; explicit here so encoder load owns it.
        _configure_threads(_torch)
        from sentence_transformers import SentenceTransformer

        logger.info("loading %s", MODEL_NAME)
        _model = SentenceTransformer(MODEL_NAME, device="cpu")
        logger.info("loaded %s (%d dims)", MODEL_NAME, _model.get_sentence_embedding_dimension())
    return _model


@app.get("/health")
def health() -> dict[str, object]:
    return {"status": "ok", "model": MODEL_KEY, "loaded": _model is not None}


@app.post("/embed", response_model=EmbedResponse)
def embed(request: EmbedRequest) -> EmbedResponse:
    if any(not t.strip() for t in request.texts):
        raise HTTPException(status_code=422, detail="texts must not be blank")
    model = _load()
    with _lock:
        vectors = model.encode(
            request.texts,
            batch_size=BATCH_SIZE,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
    return EmbedResponse(
        model=MODEL_KEY,
        dimension=int(model.get_sentence_embedding_dimension()),
        vectors=[v.tolist() for v in vectors],
    )


# --- reranking (RAG-12, R3 = A) ----------------------------------------------
#
# A cross-encoder scores ``(question, text)`` jointly and returns a raw logit per pair.
# ``Reranker.score`` contracts for a value in [0, 1], so the logits are passed through a
# sigmoid here, not in the client: the [0, 1] meaning belongs next to the model that
# produces it, and a future model whose native output is already probabilistic can
# change this one function without the API client knowing.
#
# The model is guarded by its own lock, distinct from the encoder's: rerank and embed
# are separate models and serializing them against each other would make a reranked
# turn wait on an unrelated ingest. The embed lock exists because one encoder shares
# 2 vCPU; the same reasoning applies per-model, so the lock is per-model too.

_reranker = None
_rerank_lock = threading.Lock()


class RerankRequest(BaseModel):
    question: str = Field(min_length=1)
    texts: list[str] = Field(min_length=1, max_length=MAX_RERANK_TEXTS)


class RerankResponse(BaseModel):
    model: str
    scores: list[float]


def _load_reranker():
    global _reranker
    if _reranker is None:
        # OPS-17: pin the intra-op pool before the cross-encoder's first forward pass.
        # The module-level call already set it; repeating here is idempotent and keeps
        # the pinning local to the model it protects.
        _configure_threads(_torch)
        from sentence_transformers import CrossEncoder

        logger.info("loading reranker %s", RERANK_MODEL_NAME)
        _reranker = CrossEncoder(RERANK_MODEL_NAME, device="cpu")
        logger.info("loaded reranker %s", RERANK_MODEL_NAME)
    return _reranker


def _sigmoid(value: float) -> float:
    # Clamp the exponent so an extreme logit cannot overflow to inf/NaN; the model's
    # observed range is roughly [-11, 0] but nothing in the contract bounds it.
    return 1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, value))))


@app.post("/rerank", response_model=RerankResponse)
def rerank(request: RerankRequest) -> RerankResponse:
    if any(not t.strip() for t in request.texts):
        raise HTTPException(status_code=422, detail="texts must not be blank")
    if not request.question.strip():
        raise HTTPException(status_code=422, detail="question must not be blank")
    model = _load_reranker()
    pairs = [(request.question, text) for text in request.texts]
    with _rerank_lock:
        logits = model.predict(pairs, show_progress_bar=False)
    return RerankResponse(
        model=RERANK_MODEL_NAME,
        scores=[_sigmoid(float(value)) for value in logits],
    )
