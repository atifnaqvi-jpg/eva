# Metrics exposure and a wired reranker — work plan (v1, awaiting rulings)

Status: **draft, awaiting operator rulings.** Nothing in this file authorises a build.
Date: 2026-12-09 (authored by Talos).
Scope: closes exactly the two drifts recorded in PLAN §8.51. No other work is in scope.

---

## 0. What this plan is, and what it is not

A reconciliation pass over `docs/FEATURES.md` against the repository (PLAN §8.51) found
all 120 rows `done` and the code behind them present. Two rows were nonetheless not
*usable*:

* **OPS-03** builds `/metrics` in the API and nothing routes to it, so there is nothing
  to scrape. The capability exists inside a container and is invisible outside it.
* **RAG-06** builds the rerank seam and not the reranker. Every caller passes
  `reranker=None`, so the stage is a pass-through and `reranked` is permanently false.

This file turns those two findings into work. It is written to the standing gate
constitution: **no implementation without a signed-off design, and the rulings a design
needs are asked up front** rather than discovered mid-run as halts.

### 0.1 Two findings that constrain this plan

Read before designing, because both have already cost hours:

1. **The rerank seam is not the rerank.** `apply_rerank(None, …)` returns
   `(chunks[:keep], False)`; `pipeline.retrieve` then computes
   `best = max(c.score for c in ranked)` over the *truncated* list. Ranking and
   confidence are therefore reconciled by a truncation (`rerank_in=20`, `rerank_out=5`),
   not by any relevance judgement. Wiring a reranker changes both the order **and** what
   the floor reads, so it is a behaviour change in two places at once.
2. **`tenants.settings.retrieval` is already live.** `bot_config()` reads
   `rerank` and `source_weights` from it, but the admin settings API
   (`UpdateTenantSettingsRequest`) only accepts `handover` and `retention`. So a rerank
   config written to `settings` today is settable only by SQL. A new config key either
   joins a settings block the UI cannot reach, or the settings API is extended — which
   is new scope and must be ruled on.

### 0.2 Evidence base

| Fact | Value | Where verified |
|---|---|---|
| Registry rows | 120, all `done` | `docs/FEATURES.md`, M0 15 / M1 14 / M2 25 / M3 19 / M4 7 / M5 20 / M6 20 |
| Tests collect | 1205 | `pytest --collect-only -q` on the VM |
| Services | 7/7 | `docker compose ps --services` |
| `/metrics` on the API | 200, 11,077 bytes | inside the `api` container |
| `/metrics` publicly | dashboard 404 | `http://127.0.0.1/metrics` via Caddy |
| Reranker instances | protocol + `NoopReranker` only | `app/retrieval/rerank.py` |
| `reranker=` at call sites | always `None` | `conversation/service.py:233,281`, `knowledge/router.py:455`, `tests/eval/run_eval.py:116` |
| Golden set | 4 documents, 10 chunks, 60 cases | `tests/eval/golden_v1.json` |
| Eval baseline (hashing embedder) | recall@5 0.7778, MRR 0.6489, refusals 0.6, answers 0.8889 | `tests/eval/baseline.json` |
| VM budget | 8 cores, 15 GiB | `nproc`, `free -g` |

---

## 1. Work item A — expose `/metrics` (OPS-16)

### 1.1 The defect

`app/main.py:139` includes `obs_metrics.prometheus_router`; the route serves correct
Prometheus exposition text. `caddy/Caddyfile` declares `handle /api/*`,
`handle /widget/*`, `handle /demo/*` and a catch-all to the dashboard — `/metrics`
falls through to the dashboard and returns its 404 page. The docstring at `main.py:134`
states the intent: no `/api/v1` prefix and deliberately unauthenticated so a future
scrape needs only a compose block. The routing half of that intent was never written.

### 1.2 Rulings required (blocking)

**R1 — where is `/metrics` reachable?** This is the whole design decision, and it is
*not* a detail: the endpoint is unauthenticated by design, so the route decides the
trust boundary.

| Option | Meaning | Consequence |
|---|---|---|
| **A — bind-internal only (recommended)** | Caddy answers `/metrics` only on a listener the public host never sees: a separate Caddy site on `127.0.0.1:8081` (or a dedicated port) and the public `:80` block untouched | Scrape runs from the VM. No new unauthenticated surface. Requires the future Prometheus to live on the host or reach it. **Least change, least risk.** |
| B — tailnet-only | Add `handle /metrics` to the `:80` block, plus a Caddy `remote_ip` matcher restricted to the tailnet CIDR, relying on ufw's existing tailnet-only :80 rule | Operator can read metrics from a laptop. Adds an unauthenticated data-bearing endpoint to the existing public tailnet listener. |
| C — public with auth | `handle /metrics` + HTTP basic auth in Caddy, secret in the compose env | Works for external scrapers; adds a secret to manage and a new failure mode (bad auth looks like a scrape outage). |

**Recommended: A.** The stated purpose is to keep a future Prometheus adoption cheap.
That is a local scrape, and there is no requirement anywhere in the repo for off-box
metrics access. B and C buy access nobody has asked for at the price of an
unauthenticated tenant-data-bearing endpoint.

### 1.3 Implementation (assuming R1=A)

1. `caddy/Caddyfile`: a new site block listening on `127.0.0.1:8081`, single
   `handle { reverse_proxy api:8000 }` restricted to `/metrics` and `/health` only —
   **not** a blanket proxy, or the whole admin API becomes reachable unauthenticated on
   that listener.
2. `compose.yaml`: publish `127.0.0.1:8081:8081` on the caddy service. Loopback bind is
   the control; ufw must not be widened.
3. `app/observability/metrics.py`: no change. The existing cardinality bound and
   no-tenant-series rule stay as they are.
4. Prove the negative as well as the positive: the public listener must still 404.

### 1.4 Tests (must exist; the row is a routing fix, so the test is a routing test)

* `tests/test_metrics_exposure.py`
  * Public path returns the dashboard 404 (unchanged) — regression guard so a later
    Caddy edit cannot silently widen the boundary.
  * The internal listener answers `/metrics` with 200 and text the real parser accepts.
  * The internal listener **refuses** `/api/v1/*` — proves it is not a blanket proxy.
  * Prometheus text is validated by a real parser, per the OPS-04 contract, not by
    string prefix.
* Live probe recorded in the registry evidence: `curl` against both listeners with
  status codes and byte counts.

### 1.5 Done definition

* `GET /metrics` on the internal listener → 200, parseable exposition, ≥1 request
  counter present.
* Public `/metrics` unchanged (404).
* `pytest` green; CI `test` + `security` green.
* `docs/FEATURES.md`: new row **OPS-16** with commit sha and the probe evidence.
* `docs/RETRIEVAL.md` unaffected; `docs/ops/RUNBOOK.md` gains the scrape example.

---

## 2. Work item B — a real reranker, wired (RAG-12)

### 2.1 Design contract

The reranker must satisfy four structural properties, all already implied by the
existing code:

1. **Never fails the turn.** `apply_rerank` degrades to the fused order on error and
   reports `reranked: false`. A new reranker inherits this unchanged.
2. **No egress without a ruling.** RETRIEVAL.md §9 is explicit: a hosted reranker sends
   tenant text to a third party and needs a ruling before becoming the default. The
   default therefore **must be self-hosted**, or the design changes the compliance
   posture (the privacy notice currently names no reranker — `tests/test_compliance_docs.py`
   asserts that absence).
3. **No schema change.** `chunks`, `bots` and the knowledge-set tables are frozen by
   ARCHITECTURE §16.1. All rerank configuration goes in `tenants.settings.retrieval`,
   which is free-form JSONB.
4. **The floor stays a similarity comparison.** RETRIEVAL.md §8 compares the floor
   against dense similarity. Today a reranker *overwrites* `c.score` with its own
   relevance score (`apply_rerank` line ~60). Mixing a cross-encoder's logit-derived
   score into a cosine-similarity floor is the same category error the sparse-only path
   already refuses (`hybrid.py` comment on `score = 0.0`). **This is the one place the
   existing design needs a ruling**, not an assumption.

### 2.2 Rulings required (blocking)

**R2 — what the floor compares after reranking.** Choose one; the choice decides whether
this is a retrieval change or a product-behaviour change.

| Option | Mechanism | Consequence |
|---|---|---|
| **A — floor on similarity, rerank orders only (recommended)** | Reranker reorders the top-20 and sets `rerank_score`; `score` keeps cosine similarity and the floor is evaluated over the reranked set | Matches the docstring's stated invariant ("priority orders; it does not make the product more sure"). Confidence stays a semantic-similarity claim. No threshold recalibration. Cost: cannot *raise* confidence when the reranker is more confident than cosine — deliberately so. |
| B — floor on the reranker's score | Floor reads `rerank_score` when reranked | Recalibration required: a cross-encoder's 0.6 and cosine's 0.6 mean different things, so **every bot's threshold becomes wrong on deploy**. Must ship with a golden-set recalibration and a migration note. Higher answer quality, real regression risk. |
| C — two floors | Similarity floor first (unchanged), then a separate rerank-relevance floor | Two knobs, two decline reasons; most honest but the most surface area. |

**Recommended: A.** It keeps the change confined to *ordering* — which is the actual
defect — and leaves the decline contract, the thresholds, and the golden-set baseline
meaningful. B is a legitimate later step with its own measurement plan.

**R3 — reranker implementation.**

| Option | Model | Cost / latency | Notes |
|---|---|---|---|
| **A — self-hosted cross-encoder (recommended)** | `cross-encoder/ms-marco-MiniLM-L6-v2` (~90 MB, CPU) via `sentence-transformers` in the **existing embed service** | ~20–40 ms for 20 pairs on 8 cores; adds ~300 MB resident | No egress, no new process, no compliance change. Score is a sigmoid logit in [0,1], which satisfies `Reranker.score`'s contract exactly. |
| B — separate rerank service | Same model, own container | Same latency, extra service to operate | Cleaner isolation, more ops. |
| C — LLM-as-reranker through the existing provider chain | Reuse `conversation/providers.py` | ~300–1500 ms for 20 pairs; per-turn token cost | Uses installed machinery but is slower, costs tokens, and sends tenant text to Ollama Cloud — **contradicts the no-egress-by-default constraint**. |

**Recommended: A**, hosted in `backend/embed` alongside BGE-M3. It is CPU-cheap, needs no
new service, no schema change, no new sub-processor, and it implements the existing
protocol without modification.

**R4 — when is reranking on?**

* **Default on** per tenant (`settings.retrieval.rerank`, already the code default), or
* **Default off** until the golden-set delta is measured.

**Recommended: default off for the first release**, flipped on after the measurement in
§2.4 proves a non-regression. The registry currently claims "on by default" for a stage
that does nothing; turning a real stage on silently for all tenants is the opposite of
how the rest of this project was built.

### 2.3 Implementation

1. **`backend/embed/service.py`** — add a `RerankerModel` loaded lazily on first rerank
   call (not at startup: the embed service currently pays ~30 s model load eagerly, and
   a reranker should not extend that when rerank is off). New endpoint
   `POST /rerank {"question": str, "texts": [...]}` → `{"scores": [...]}`.
   Concurrency guarded by the same lock used for encoding.
2. **`backend/api/app/retrieval/embedding.py`** (or a new `remote_rerank.py`) —
   `RemoteReranker` implementing the `Reranker` protocol over that endpoint, with a
   short timeout. Timeouts and HTTP errors propagate as exceptions so `apply_rerank`
   degrades; they are not caught here.
3. **`backend/api/app/retrieval/rerank.py`** — `apply_rerank` keeps `score` as cosine
   similarity and stores the reranker output in a new `rerank_score` field on
   `RankedChunk` (R2=A). Ordering and `reranked` flag unchanged in meaning.
   `apply_rerank` still never raises.
4. **Wiring** — the three real call sites currently pass `None`:
   * `conversation/service.py:233,281` — the turn loop gains a reranker factory reading
     `tenants.settings.retrieval`.
   * `knowledge/router.py:455` — draft preview uses the same factory, so preview and
     live agree.
   * `tests/eval/run_eval.py:116` — accepts a real reranker so the delta is measurable.
5. **Settings** — `tenants.settings.retrieval.rerank` honoured as today; a new optional
   `retrieval.rerank_in` / `rerank_out` to expose the window, both clamped to
   [1, MAX_CANDIDATES]. Settings API extension is **out of scope** unless ruled in.

### 2.4 Measurement — required, not optional

The golden set exists precisely so this can be answered with numbers rather than
assertion (60 cases, 4 documents, 10 chunks). Current harness runs with
`reranker=None`, so no measurement of reranking exists.

* `tests/eval/run_eval.py` gains a `--reranker {none,local,remote}` switch.
* Record **before** and **after** on the *real* embedder, not only the hashing one:
  recall@5, MRR, correct-refusal rate, answer rate, and p50/p95 turn latency.
* The hashing-embedder CI baseline (`recall_at_k 0.7778`, `mrr 0.6489`) must not
  regress. It is a regression detector, not a quality claim — `baseline.json` says so.
* **Acceptance:** recall@5 and MRR do not fall; p95 added latency ≤ the ruled budget
  (proposed: **≤150 ms** for 20 pairs on the VM). If the delta is zero or negative, the
  honest outcome is to ship the wiring, leave it off, and record that the measurement
  did not justify enabling it. That is a valid result, not a failure.

### 2.5 Tests

* `RemoteReranker` contract: returns one score per input, same order, in [0,1].
* Degradation: endpoint down, timeout, malformed list, wrong list length → fused order
  preserved, `reranked: false`, no exception escapes.
* **Floor semantics (R2=A):** a chunk with high rerank relevance but cosine below the
  floor still declines; a chunk above the floor cannot be pushed out of the answer by
  the reranker merely lowering its similarity score.
* Determinism: identical inputs produce identical order (RRF tie-break preserved).
* Window clamping: `rerank_in`/`rerank_out` out of range are clamped, not obeyed.
* Preview and live agree on ordering for the same corpus.
* Compliance: no new sub-processor named in the notice, because none is added —
  `tests/test_compliance_docs.py` must stay green unchanged.

### 2.6 Done definition

* Reranker endpoint live and exercised end-to-end through the widget path.
* `reranked: true` appears on a real turn, with `rerank_score` recorded separately from
  `score`.
* A forced reranker failure produces a working answer with `reranked: false`.
* Golden-set before/after recorded in `docs/RETRIEVAL.md` §6 and PLAN §8.52.
* Registry rows **RAG-12** (reranker implementation + wiring) and, if ruled in,
  **ADMN-18** (settings API for the rerank window).
* **RAG-06 status wording corrected** to distinguish seam from capability — see §3.

---

## 3. Documentation corrections (part of this work, not an afterthought)

The reconciliation found the docs were accurate about rows and misleading about
capability. Both work items must leave them more honest than they found them:

1. **RAG-06** — status becomes
   `done (WP-09) — seam and degradation path only; no production reranker wired. Live reranking is RAG-12.`
   The existing evidence text already says this; only the status line changes.
2. **RETRIEVAL.md §6** — add one sentence stating that until RAG-12 lands the stage is a
   pass-through and `reranked` is always false, and that `RERANK_MODEL` does not exist
   in code. Remove or mark the config reference.
3. **RETRIEVAL.md §1** — annotate the pipeline diagram so `[6] rerank` reads
   `(optional; unimplemented until RAG-12)` rather than implying a live stage.
4. **OPS-03** — evidence gains the listener address and the fact that the public path is
   deliberately *not* exposed, with the ruling reference.
5. **New rows OPS-16 and RAG-12** with milestone `M7` (new) so the registry's completed
   M0–M6 are not retroactively edited.

---

## 4. Sequencing and halts

```
OPS-16 (metrics exposure)          ← small, independent, no measurement dependency
RAG-12 (reranker)                  ← blocked on R2, R3, R4
  └─ measurement before enablement ← R4 default-off is the delivery shape
```

**Halts, unchanged from the loop's standing rules:**
* Any ruling-class decision not answered here — stop, do not choose silently.
* A metric regression on the golden set — stop; do not re-record the baseline to pass.
* Reranker requires network egress or a new sub-processor — stop; that is a compliance
  change requiring its own ruling.
* Anything requiring a schema migration — stop; ARCHITECTURE §16.1 makes that a separate
  design, not part of this one.

## 5. What is deliberately out of scope

* Prometheus/Grafana installation. OPS-16 only makes a scrape *possible*.
* Settings UI/API for rerank configuration (needs a ruling; see §0.1).
* Threshold recalibration (only needed if R2=B).
* Tenant-facing rerank analytics beyond the existing `reranked` flag and tracing
  attributes already emitted in `conversation/service.py:480`.
* Any change to the confidence floor's value or the source-priority weights.
