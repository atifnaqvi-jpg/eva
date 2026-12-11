# Retrieval: fusion order and decline contract

This document is the normative description of how EVA turns a question into
ranked chunks, and when it refuses to answer at all. It exists because the fusion
order is a series of small, individually reasonable choices that are nearly
impossible to reconstruct from code later — and because getting the order wrong
produces answers that look fine while being ranked by accident.

Written before the WP-09 implementation, deliberately. Where this document and
the code disagree, this document is wrong only if it is amended first.

Sources: ARCHITECTURE §10.3 (retrieval), §10.4 (grounding), §10.5 (versioning);
R19 (handover), R18 (knowledge priority — a weighted boost, see §7).

---

## 1. The pipeline

```
question
  → [1] embed (one batch, via the embed service)
  → [2] dense candidates   (pgvector HNSW, cosine)   ─┐  each list is already
  → [3] sparse candidates  (tsvector FTS, ts_rank_cd) ─┘  tenant+version filtered
  → [4] RRF merge                       (k = 60)
  → [5] source priority boost           (R18 weighted, §7)
  → [6] rerank top-20 → top-5           (optional, OFF by default; see §6)
  → [7] confidence floor                → DECLINE below threshold
  → [8] citations
```

Every stage is pure and deterministic given its inputs, so the fusion order can be
tested without a model and replayed from a fixture.

## 2. Filtering — the invariant that is never optional

Dense and sparse retrieval both run inside **one** SQL statement each, and both
carry the same two predicates:

```sql
WHERE tenant_id = :tenant_id
  AND document_version_id = ANY(:version_ids)
```

`version_ids` is resolved **by the caller** from the bot's
`active_knowledge_set_id` pointer: the ids are the members of the bot's live
knowledge set (`knowledge_sets` + `knowledge_set_members`, RAG-11 / HALT-07
OPTION 2). A set normally holds several versions — one per published document —
which is what makes the knowledge base multi-document. There is no code path that
searches without `version_ids`: an empty list returns no rows rather than falling
back to "everything", and the store raises on an empty list instead of silently
widening the query.

Two consequences worth stating because they are the point:

- **A draft version is unreachable through the published path.** A set that is not
  the bot's pointer is a draft, and a member that is still ingesting is filtered
  out by `status IN ('ready','published')`. Drafts are only visible to the owner's
  preview endpoint, which passes draft ids explicitly.
- **Cross-tenant leakage is structurally impossible**, not merely discouraged.
  RLS enforces it, and the explicit predicate keeps the query plan honest (the
  HNSW index is only usable when the tenant predicate is present).

## 3. Dense retrieval

pgvector HNSW, cosine distance, `ORDER BY embedding <=> :query`.

`LIMIT :candidates` (default 20 per list, configurable, hard-capped at 100). Chunks
with a `NULL` embedding are excluded — they exist between parse and embed, and
scoring them as zero would rank noise.

Score reported to callers is **similarity** (`1 - distance`), in `[0, 1]` for
cosine on unit vectors. Distance is what the index orders by; similarity is what
humans and thresholds reason about. Both are computed in one place so they cannot
drift apart.

## 4. Sparse retrieval

PostgreSQL full-text search on `chunks.fts`, which is a generated
`to_tsvector('english', text)` column with a GIN index. Ranking uses
`ts_rank_cd`.

Chosen over an external BM25 engine because it is the same table, the same
transaction and the same RLS policies — no second source of truth, no sync lag, no
new service. `ts_rank_cd` is not identical to BM25, but RRF (§5) only consumes
*ranks*, so the difference in score scale is irrelevant; only ordering quality
matters.

Query construction: the question is passed through `websearch_to_tsquery`, which
tolerates quoted phrases, `or`, and stray punctuation from real user input without
raising. An empty tsquery (stopword-only question) yields an empty sparse list,
which RRF handles as a one-list fusion.

## 5. Fusion — Reciprocal Rank Fusion

```
RRF(d) = Σ over lists L containing d of  1 / (k + rank_L(d))        k = 60
```

Properties, and why this rather than score normalisation:

- **Scale-free.** Cosine similarity and `ts_rank_cd` live on incomparable scales;
  RRF only uses rank position, so no calibration step exists to get wrong.
- **Consensus-seeking.** A chunk ranked highly by both retrievers outranks one
  ranked highly by either alone.
- **Rank-1 heavy.** The `k` constant bounds the advantage of a single top hit, so
  a fluke exact match cannot dominate a document that both lists agree on.

`k = 60` is the value from the original RRF paper and the common default; it is
config, not a tuned constant, and changing it is an eval-visible change.

Tie-break, fully specified because it must be deterministic: **equal RRF score →
higher dense rank wins → then lower `chunks.ordinal` → then lower `chunks.id`
lexicographically.** Without a total order, two runs over identical rows can return
different orders and flaky evals get blamed on the model.

RRF is computed in Python, not SQL. The candidate sets are at most a few hundred
rows, and keeping fusion out of SQL keeps it testable without a database.

## 6. Rerank

Optional, **OFF by default**, per-tenant configurable (RAG-06 for the seam, RAG-12 for the
wired implementation; R4). Input: the fused top-20. Output: top-5.

**Status: wired but disabled (RAG-12).** The stage is a real cross-encoder served from the
existing `embed` service, but the golden-set measurement did not justify turning it on: the
baseline already scores recall@5 = 1.0 and MRR = 1.0 with the hashing embedder the CI gate
uses, and a rerun on the real `bge-m3` embedder showed the reranker adding **> 2 s** at p95
while recall@5 stayed flat and MRR fell slightly. R4 keeps `settings.retrieval.rerank`
defaulting to **false**; a tenant opts in, and enablement is a measurement's decision, not a
preference. When off, `apply_rerank` is a pass-through and the response says
`reranked: false`.

A reranker is a cross-encoder or an LLM scoring `(question, chunk)` jointly. It is
the main lever on answer quality once recall is adequate, and it is the one stage
that can be turned off to trade quality for latency and cost.

**Failure policy: a rerank error is not a retrieval failure.** Timeout, provider
error or malformed response → log, keep the RRF order, and mark the response
`reranked: false`. Silently degrading to RRF is strictly better than failing a
customer's question, and the flag makes the degradation visible to the eval
harness so it cannot become invisible drift. `RemoteReranker` uses a short (2 s)
timeout and lets HTTP errors and timeouts propagate to `apply_rerank`, which is the
only place that degrades — the client does not swallow them.

**The model is `cross-encoder/ms-marco-MiniLM-L-6-v2`** (R3), run inside the `embed`
container so no tenant text leaves the box. `RERANK_MODEL` is **not** an env var in code —
the model name is the module constant `RERANK_MODEL_NAME` in `backend/embed/service.py`,
overridable with `RERANK_MODEL_NAME` if ever needed. A prior revision of this section named
`RERANK_MODEL` as if it existed; it does not.

## 7. Knowledge priority (R18) — a weighted boost on the fused score

R18 ranks uploads > crawl > FAQ. §10.3 ranks purely by similarity. HALT-03 asked
which wins and was **ruled OPTION B** (PLAN §8.24 RULINGS, 2026-11-17): similarity still decides, and a
per-source multiplier adjusts the **fused score** so that at equal relevance an
upload outranks a crawl, without letting a stale upload outrank a direct answer.

```
fused(d)   = RRF(d)                    §5
boosted(d) = fused(d) × weight(source(d))
```

Defaults, and they are config rather than constants: `upload ×1.15`,
`faq ×1.10`, `crawl ×1.00`. A tenant overrides them under
`tenants.settings.retrieval.source_weights`; out-of-band values are clamped to
`[0.5, 2.0]` and unknown source kinds are ignored, because a typo must not create a
tier the pipeline cannot reason about. This is `retrieval/priority.py`.

Three properties are deliberate:

- **The boost multiplies the ordering score, never the similarity.** `score` stays
  the dense similarity that §8's floor is defined against. A boost applied to
  `score` would let source kind clear the confidence floor, converting a ranking
  preference into a confidence claim the evidence does not support.
- **Placement is between §5 and §6.** With reranking on, priority decides which
  candidates enter the top-20 window; the reranker then rescores on relevance and
  owns the final order. With reranking off, priority owns the order. A tie-break
  (option C) would have been erased by RRF here, which is why it was not chosen.
- **Strong relevance still wins.** Default weights top out at ×1.15, so a crawl
  chunk ranked clearly higher keeps its place. If a tuned weight ever inverts that,
  the eval gate (§10, G6) is the proof and a regression there is a gate failure.

`reciprocal_rank_fusion` itself stays blind to source kind: fusion has one ranking
rule, and the priority stage is where R18 lives. Two tests pin the halves — a
boost that stops boosting, and a boost that becomes hard tiering — and both fail
when the behaviour is broken.


## 8. Confidence floor — where the product refuses

The floor is the primary hallucination control (§10.3.5, §10.4, R19). It is a
**product decision expressed as configuration**, not an emergent property.

Default: `confidence_threshold = 0.55` on the bot row (already the schema default).

Evaluation input: the **dense cosine similarity** of the best chunk, in `[0, 1]` (R2). The
floor reads `RankedChunk.score`, which stays the cosine after reranking; the reranker's
value lives in `rerank_score` and orders the list but never decides confidence. Mixing a
logit-derived score into a cosine threshold is the category error this separation avoids —
reordering only, no threshold recalibration.

Behaviour:

- `best_score < threshold` → **DECLINE**. The pipeline returns no answer. The
  caller receives a refusal with the handover affordance (R19: email notification +
  contact form). It must not "answer softly" or return the best chunk anyway.
- No candidates at all → DECLINE, with a distinct reason. A knowledge base with
  nothing relevant and one that is empty are different operator problems and are
  logged differently.

The exact threshold, the score scale it is compared against, and the decline reason
are all returned in the response envelope. A refusal that cannot be explained to
the operator is an outage nobody can debug.

## 9. Cost, latency and privacy notes

- One embed call per question (batch size 1), one dense query, one sparse query,
  plus an optional rerank. Rerank dominates latency when enabled.
- Tenant text reaches the embed service (self-hosted, Ruling 2 — no egress).
  A hosted reranker **would** be egress and needs a ruling before becoming the
  default.
- Every stage records its candidate count and timing so a slow or empty stage is
  visible in logs without re-running with debug tracing.

## 10. What is tested, and what cannot be

Tested without a model or a network:
- RRF arithmetic, including the total-order tie-break.
- Empty-list handling for either retriever.
- Decline below the floor, and the distinct no-candidates decline.
- Cross-tenant candidate leakage (tenant B's chunks must never appear for A).
- Draft-version unreachability through the published path.
- Rerank failure degrading to RRF order rather than raising.
- Source priority: the boost reorders at equal relevance, leaves `score` untouched,
  and loses to a clearly higher-ranked chunk (§7, `test_knowledge_priority.py`).

Not visible to in-process tests, and therefore verified against the live stack in
the M2 gate report instead of being implied by green unit tests:
- HNSW index selection and behaviour at real row counts.
- Real `ts_rank_cd` ordering on real English text.
- Model-dependent score scale, and therefore threshold calibration.


## 11. The query-embedding cache (OPS-19)

Two tiers, cheapest first:

```
question
  → in-process dict        (per worker, 128 entries, ~0 ms)
  → Redis                  (shared by every worker, per-tenant budget, ~1 ms)
  → POST /embed            (~286 ms at 4 CPUs, OPS-18)
```

The in-process tier is the original `QueryEmbeddingCache` and is unchanged. Redis is a
second tier behind the same interface; a shared hit repopulates the local tier so a
repeat on the same worker costs a dict lookup.

**Key shape.** `eva:emb:{tenant_id}:{model_key}:{dimension}:{sha256(text)}`.

`tenant_id` stays in the key even though a vector is a pure function of `(model, text)`
and cross-tenant sharing would therefore be *technically* safe. It is refused on purpose:
a shared hit would be observable evidence that another tenant asked the same question, and
a support question can itself be sensitive. Every other part of the system treats
cross-tenant inference as a defect — RLS is `FORCE`-enabled on the tenant tables — and a
cache must not be the exception.

`model_key` and `dimension` are in the key for the reason ARCHITECTURE 16.1 gives: a model
change is a new vector space, and a hit across spaces would return a plausible vector that
ranks nothing.

**Budget is per tenant.** A single global LRU lets one heavy tenant evict every other
tenant's entries, so every tenant's hit rate tends toward zero. Each tenant therefore has
its own index (`eva:emb:{tenant}:__index`, a zset scored by write time) and its own entry
cap. `EMBEDDING_QUERY_CACHE_PER_TENANT` (default 128) sets it.

**Eviction reads names before trimming.** `zremrangebyrank` returns only a count, so the
evicted keys must be read from the index *before* the trim, then deleted. Reading after the
trim finds nothing and deletes nothing: the index reports the right size while the entries
accumulate. That was a real defect in the first implementation, caught by
`test_per_tenant_budget_evicts_only_that_tenant` and confirmed live (budget 5, 8 writes,
index 5, all five entries still present after the fix).

**Redis is an optimisation, never a dependency.** Every read and write is wrapped and
degrades to a miss. The embed call sits on the customer turn's critical path; a side-car
outage must cost latency, not availability. A failed *write* is also swallowed — the turn
already has its vector.

**Invalidation.** None is required on publish. Unlike the response cache (CONV-15), whose
entries are derived from the knowledge set and must be dropped when it changes, a query
vector is derived from the *question*. `controls.cache().invalidate_tenant()` has no
counterpart here by design.

**What it is worth.** With 71% of live questions unique, the ceiling is roughly 29% of
turns skipping one embed. That is compute saved on a self-hosted, unmetered model — not
provider spend. The response cache is the tier that saves money; this one saves CPU.

## 12. The response cache (CONV-16, brief §4)

The query cache above skips an *embedding*; the response cache skips the whole turn —
retrieval and the provider call — when the same question is asked again and the answer can
still be trusted. It is exact-match only: two questions share an entry only when their
normalised text is identical. No similarity matching, no retrieval cache, no semantic reuse.

**What is stored.** The rendered answer, its citations and its suggestions, never the
visitor's question text (only a sha256 of it) and never any visitor identifier, session id,
page address or contact detail. An entry holds nothing that a publish would make false and
nothing a visitor would recognise as theirs.

**The key is the correctness mechanism.** An entry name is

```
eva:rc:{version}:{tenant}:{bot}:{knowledge_set}:{fingerprint}:{model}:{sha256(normalised question)}
```

Changing the tenant, the bot, the active knowledge set, the policy fingerprint (bot name,
instructions, confidence threshold, suggestion settings, tenant settings, or
`ANSWER_CONTEXT_VERSION`) or the model produces a **different key**, so the old entry is
unreachable — *with or without* a purge. The purge (publish, rollback, admin erasure) is a
memory action; correctness never depends on it.

**Normalisation is deliberately narrow.** Case, whitespace and a trailing `?` fold to one
key. `$30` and `30%`, `3.5 mm` and `35 mm`, `C++` and `C#`, and `refund` and `return` never
do — no stemming, no synonyms. A question that folds wrongly would answer the wrong thing.

**Never stored.** A question or an answer containing an email or a phone number; an answer
from the fallback provider; an object over 16 KiB; a declined, handover or degraded turn.
These are the cases where a cached answer would be either personal data or a degradation
frozen in place.

**Lifetime and caps.** Entries live `RESPONSE_CACHE_TTL_SECONDS` (default 86400, clamped
60 s–7 d). Each tenant holds at most `RESPONSE_CACHE_PER_TENANT_ENTRIES` (256) and the whole
instance at most `RESPONSE_CACHE_GLOBAL_ENTRIES` (10000); eviction never crosses a tenant.

**Failure is a miss.** A Redis error on lookup or write costs a hit, never the turn: the
visitor still gets a normal grounded answer. The switch `RESPONSE_CACHE_SHARED=off` disables
all reads and writes and leaves the turn unchanged.

**Observability.** `eva_response_cache_lookups_total{result}` (hit/miss/bypass/error) and
`eva_response_cache_writes_total{result,reason}`; gauge `eva_response_cache_entries`. Each
turn's log line and `conversation.turn` span carry `cache.result` and `cache.lookup_ms`. No
tenant label on any metric; the question text is never logged.

The semantic alternative — reusing an answer for a *reworded* question — is design-only and
lives in `docs/SEMANTIC-CACHE-DESIGN.md`, marked not to be built.
