# RULINGS — OPS-16 and RAG-12 (operator, 2026-12-09)

These four answers are recorded verbatim from the operator's structured reply. They close
every blocking question in `docs/PLAN-METRICS-RERANK.md`. Do not re-ask them.

| # | Question | Ruling | Meaning for the work |
|---|---|---|---|
| **R1** | Where is `/metrics` reachable? | **A — loopback-only listener** | A dedicated Caddy listener on `127.0.0.1:8081` proxying ONLY `/metrics` and `/health` to `api:8000`. The public `:80` block must NOT gain a `/metrics` handle. ufw must not be widened. |
| **R2** | What does the floor compare after reranking? | **A — cosine stays; rerank orders only** | `RankedChunk.score` keeps cosine similarity. The reranker's output goes in a NEW field `rerank_score`. The floor still reads `score`. Reordering only. No threshold recalibration. |
| **R3** | Which reranker? | **A — self-hosted cross-encoder** | `cross-encoder/ms-marco-MiniLM-L-6-v2`, served from the EXISTING `embed` service (torch 2.15.0+cpu and sentence-transformers 6.3.0 are already installed there). No new container. No egress. No new sub-processor. |
| **R4** | On by default? | **OFF until measured** | Default off. `settings.retrieval.rerank=true` opts a tenant in. Enablement is decided by the golden-set measurement in the plan, not by preference. |

## Verified facts the loop must not re-discover

* The model is **already cached** in the `embed` container (pre-fetched 2026-12-09).
* Sanity scores on the live container, CPU, 2 pairs: **146 ms** total.
  `("What are your shipping timings?", "Standard shipping takes 3 to 5 business days.")` → **−2.3243**
  `("What are your shipping timings?", "Support is open Monday to Friday.")` → **−10.5272**
  Raw values are logits; they must be passed through a sigmoid to satisfy
  `Reranker.score`'s [0, 1] contract. A higher score is more relevant.
* `apply_rerank` currently overwrites `score`. Per R2 that changes: it must preserve the
  incoming cosine in `score` and write its own value to `rerank_score`.
* `tests/eval/run_eval.py` already accepts `reranker=` and sets
  `rerank_enabled = reranker is not None`, so the measurement harness needs no
  restructuring — it needs a real reranker instance.
* Golden set: 4 documents, 10 chunks, 60 cases. CI baseline (hashing embedder):
  recall@5 0.7778, MRR 0.6489, correct-refusal 0.6, answer-rate 0.8889.
