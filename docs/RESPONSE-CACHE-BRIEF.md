# EVA — M8 response cache: revised development brief

**Status:** revision 2, approved by Atif Naqvi on 2026-12-11 (revision 1 was approved the same day; revision 2 is the version in force). The decisions in §2 stand, with one widening marked at decision 7. Revision 2 adds an answer-side personal-data screen (§4.6), a version constant covering model changes (§4.3), explicit Redis timeouts and calls off the event loop (§4.7), a purge on admin erasure (§4.10), precise expiry and index rules (§4.4), a data-safety statement (§4.11) and known limitations (§13).
**For:** the EVA build loop (OpenHands on `netcup-vm`), which follows the repo charter in `AGENTS.md`.
**Prepared by:** Talos, from the repository at `1f582c0`, the conversation code, the live database and the running Redis.

This brief is the operator's ruling for this work. It is deliberately narrower than a full response-cache design: §5 lists what is not built and why.

---

## 0. What this brief does and does not authorise

- It authorises the three work packages in §7, on the branch named in §10.
- It does **not** authorise a deploy. The loop stops when CI is green. Rebuilding the API container and checking the live site is a separate step, done by Talos on the operator's go.
- The gate constitution in `AGENTS.md` still applies in full. Anything this brief seems to ask for that would need a new dependency, a schema or API change, or an edit to a locked document is a `HALT(ruling)`, not something to work around.

---

## 1. Goal and non-goals

**Goal.** Make the response cache EVA already has safe to share between API processes and safe to keep for a day, so that a repeated first-turn question skips the LLM calls.

**Non-goals for this handover.** Paraphrase matching (the semantic layer), a retrieval cache, request coalescing, cache warming, per-tenant settings or statistics, dashboards, new database tables, and any change to retrieval, the confidence floor, rate limits or budgets.

---

## 2. Decisions already made — do not re-open

| # | Decision |
|---|---|
| 1 | Exact-match only is built now. The semantic layer is a design note (§12) and is not built in this handover. |
| 2 | An entry lives **24 hours** by default, with jitter. |
| 3 | The 24-hour lifetime is a ruling recorded in `docs/PLAN.md`. The locked `docs/ARCHITECTURE.md` is not edited. |
| 4 | The cache lookup stays where it is today: after retrieval and after the decline branch. |
| 5 | Question normalisation folds case, whitespace and trailing `.`, `?`, `!` only. All other punctuation is kept. |
| 6 | Caps: **256 entries per tenant** and **10,000 entries overall**. |
| 7 | Never-store rules are added for: preview requests, turns whose question **or answer** contains an email or phone number (widened in revision 2), and answers served by a provider other than the first-choice provider. |
| 8 | The off switch is an environment variable. There is no per-tenant setting in this handover. |
| 9 | Registry rows go in a new milestone section, **M8**, with four rows (§7, WP-53). |
| 10 | Delivery is the existing canvas loop conversation on the VM, one pulse per work package. |
| 11 | The work lands on the feature branch `m8-response-cache`. The loop stops when CI is green. Talos rebuilds the API container and checks the live site on the operator's go. |

---

## 3. What exists today (verified at `1f582c0`)

- `backend/api/app/conversation/controls.py` holds the cache: `normalise()`, `ResponseCache` (`key`, `get`, `put`, `invalidate_tenant`, `clear`), the module-level instance and the accessor `cache()`. Constants: `CACHE_TTL_SECONDS = 300`, `CACHE_MAX_ENTRIES = 512`. It is a dictionary in the memory of one API process.
- `backend/api/app/conversation/service.py`, function `_turn_events`, uses it twice:
  - lookup: `cached = None if history else controls.cache().get(tenant_id, question)`. This sits after retrieval and after the decline branch. A hit stores the assistant message, yields one token event with the whole answer, then a final event with `cached: True` and `usage: {}`.
  - write: `controls.cache().put(...)` after a successful, non-degraded answer.
- `backend/api/app/knowledge/router.py` calls `controls.cache().invalidate_tenant(...)` in the publish route and the rollback route.
- The current key is `(tenant id, hash of normalised question)` and nothing else. The current normalisation replaces every non-word character with a space.
- Knowledge is published as immutable **knowledge sets**. `point_at` in `backend/api/app/knowledge/service.py` is the only code that changes `bots.active_knowledge_set_id`, and both publish and rollback go through it. Set membership is insert-only. There is no document-delete route.
- `conversation_context()` loads the bot's name, instructions, confidence threshold and suggestion settings, and the tenant settings, in one query. It does not load `bots.active_knowledge_set_id`.
- `backend/api/app/retrieval/redis_query_cache.py` is the shared query cache (OPS-19) and the pattern to follow: tenant-scoped keys, a per-tenant index, client timeouts, and every Redis failure treated as a miss. Its client timeout default is **0.15 seconds**.
- `tests/test_provider_resilience.py` holds the eight existing cache tests. `tests/test_redis_query_cache.py` holds `FakeRedis`, an in-memory stand-in for the parts of the Redis client the caches use.
- Redis serves the API and the ingestion worker from the same database. At measurement it had no memory limit (`maxmemory 0`), the policy `noeviction`, no append-only file, periodic snapshots, 1.56 MB in use and 4 keys, inside a container limited to 256 MB.
- The Redis client in the API image is version 5.3.1. It is installed as a dependency of `arq` and is not pinned directly in `backend/api/requirements.txt`.
- Data-subject erasure is `DELETE /conversations/{id}` in `backend/api/app/conversation/erasure.py`, and it requires an admin (`RequireAdmin`). A visitor cannot call it.
- A backup is the database dump plus the vault directory (`docs/ops/RUNBOOK.md`, "What a backup contains"). **Redis is not part of a backup.**
- Visitor feedback is `POST /messages/{message_id}/feedback` in the widget router, with a rating of `up` or `down`. Any visitor can call it.

---

## 4. Design

### 4.1 Entry key

One exact-match entry is addressed by all of these together:

| Part | Source |
|---|---|
| cache version | a constant in code, starting at `v2`; raised whenever the key or the stored shape changes |
| tenant id | authenticated context, as today |
| bot id | `context["bot_id"]` |
| active knowledge set id | `bots.active_knowledge_set_id`, added as one more selected column in `conversation_context()` |
| policy fingerprint | §4.3 |
| model | `chosen_model` |
| question digest | SHA-256 of the normalised question (§4.2) |

Key names use a new prefix `eva:rc:` so they cannot collide with the query cache's `eva:emb:` keys. Keys carry a digest of the question, never its text.

A bot with no active knowledge set declines before the lookup is reached, so no lookup and no write happen for it.

### 4.2 Question normalisation

Apply, in order: Unicode NFKC normalisation, case folding, whitespace runs collapsed to one space, trimming, then removal of trailing `.` `?` `!` (ASCII and the common full-width and ellipsis forms) and trimming again.

Keep every other character, including `$`, `%`, `.`, `,`, `-`, `/`, `#`, `+` and apostrophes. Do not stem, expand synonyms or remove words. A question that is empty after normalisation is not looked up and not stored.

Evidence: on 1,448 real first-turn questions this stricter rule found the same repeats as the current rule, with none lost (§6).

### 4.3 Policy fingerprint

A SHA-256 digest over a canonical serialisation (sorted keys) of exactly these, all already loaded by `conversation_context()`:

- bot name, bot instructions, confidence threshold, suggestion settings;
- the whole tenant settings object;
- a code constant `ANSWER_CONTEXT_VERSION`, starting at `1`.

`ANSWER_CONTEXT_VERSION` must be raised for any change that can alter an answer and is not already in the key: the prompt builder, suggestion generation, question normalisation, the embedding model, the reranker model, or a comparable change. It exists because a model can change inside the embedding service without any of the key's other parts changing.

Hashing the whole settings object is deliberate: a settings save costs a few misses, and no answer can go stale because a relevant field was left out of the list.

### 4.4 Storage, stored content, lifetime, caps

- Redis is the only store. The in-process dictionary is removed. With Redis unavailable there is no response caching, and turns run exactly as they do on a miss.
- Stored content is one JSON object: `answer`, `citations`, `suggestions`, `confidence`, `model`, `stored_at` and the cache version.
- On read, a missing field, wrong types or a different cache version mean the entry is deleted quietly and treated as a miss.
- Lifetime is 24 hours by default. Each write multiplies it by a random factor between 0.9 and 1.1.
- A stored object larger than 16 KiB is not written.
- The caps in decision 6 are enforced by the application. Each tenant has an index of its own entry names, and a global index holds every entry name, both ordered by write time. When a cap is exceeded the oldest entries are removed. **Read the names to remove before trimming the index.** OPS-19's first version trimmed first and therefore never deleted anything.
The rules for entries and indexes, stated so they can actually hold:

1. Nothing is served past its lifetime; Redis enforces that on read.
2. After any write, each index holds at most its cap entries.
3. When an entry is evicted, or found corrupt on read, its name is removed from the indexes.
4. When an entry expires, its name may stay in the index until the next write or purge for that tenant, and is removed then. An index may therefore name expired entries in between.
5. The entry gauge in §4.9 is an index size and so an **upper bound** on live entries, not an exact count.

Why the overall cap matters: the Redis container has no memory limit of its own and never evicts, and it also carries the ingestion queue. An unbounded cache could take ingestion down.

### 4.5 Where the lookup happens

Unchanged. The order inside a turn stays: context, status and idle checks, injection check, budget check, visitor message stored, handover trigger, history loaded, retrieval, decline branch, **cache lookup**, generation, **cache write**.

So every hit has already passed retrieval and the confidence check for this question under the current knowledge set. The lookup and the write each take the full scope from §4.1 instead of `(tenant id, question)`.

A lookup happens only when the conversation has no history, as today.

### 4.6 Never stored

- Declines, handovers and degraded answers (existing rule).
- Follow-up turns (existing rule: first turn only).
- A dashboard preview request. The preview route has its own retrieval path and must perform no cache read and no cache write.
- A turn whose **question or answer** contains an email address or a phone number. Use a conservative pattern: an email pattern, and 7 or more consecutive digits allowing spaces, dashes, brackets and a leading plus. A long order number will also match; that only means the turn is not cached. The answer is screened as well as the question because the answer is what gets stored.
- An answer served by a provider other than the first in the fallback chain. When the provider passed to the turn is a `FallbackChain`, the first choice is its first provider. If that cannot be determined without new plumbing, `HALT(ruling)`.
- An oversized object (§4.4).

These rules block storing only. The visitor still gets the normal answer.

### 4.7 Failure handling

- Any Redis error on lookup, write or purge is caught, counted and logged at debug level. It never raises into a turn.
- The client sets a connect timeout and a socket timeout of **150 ms**, the value the query cache uses. A dead or slow cache must cost a miss, not a stalled turn.
- Inside the async turn generator, the lookup and the write run through `asyncio.to_thread`, so a slow Redis cannot block the event loop for other visitors. OPS-14 is the defect this prevents.
- The purge calls in the publish, rollback and erasure routes are ordinary synchronous routes; the framework already runs those in a threadpool.
- The write happens after the answer is complete.

### 4.8 Off switch and configuration

Environment variables, read the way OPS-19 reads its own, with values validated the first time they are used:

| Variable | Default | Rule |
|---|---|---|
| `RESPONSE_CACHE_SHARED` | on | `off`, `0`, `false` and `no` disable all reads and writes |
| `RESPONSE_CACHE_TTL_SECONDS` | 86400 | clamped to 60 seconds up to 7 days |
| `RESPONSE_CACHE_PER_TENANT_ENTRIES` | 256 | at least 1 |
| `RESPONSE_CACHE_GLOBAL_ENTRIES` | 10000 | at least the per-tenant value |

### 4.9 Metrics and logs

Add these to the existing metrics module, following its `collect()` and `render()` functions. No tenant label on any of them.

- A counter of lookups with a `result` label: hit, miss, bypass, error.
- A counter of writes with a `result` label: stored, skipped, error. Skipped carries a `reason` label: personal data, fallback provider, too large, disabled.
- A gauge of indexed entries, an upper bound on live entries (§4.4 rule 5).

The metrics endpoint stays loopback-only. No new alert is added.

Each turn's structured log and its retrieval span record whether the turn was a hit, a miss or a bypass, and the lookup's duration in milliseconds. Question text is never logged, as today.

### 4.10 Publish, rollback, erasure and tenant purge

- The publish and rollback routes keep calling the tenant purge, which now removes the tenant's entries in Redis for every process.
- The admin erasure route (`DELETE /conversations/{id}`) also purges the tenant's entries. An entry can echo personal data from a visitor's question, and entries are not linked to a visitor, so a tenant-wide purge is the only safe action. It is coarse on purpose, and it is admin-only, so no stranger can use it to flush a tenant's cache.
- The scheduled retention purge needs no hook: its window is days or months and an entry lives at most about a day.
- Correctness does not depend on any of these calls. A change of active knowledge set, or any change in the policy fingerprint, makes the old entries unreachable by key. This must be tested with the purge out of the way (§8).
- There is no admin purge route in this handover. Adding one is an API change and needs a ruling.

### 4.11 Data safety

This is the statement the implementation must be able to keep making, and WP-53's tests are its evidence.

- An entry's answer is generated only from the tenant's **published** knowledge: content the tenant has chosen to show its visitors. It is not generated from other visitors' conversations.
- The question text is never stored, only its digest. No visitor identifier, session id, page address or contact detail is stored by the cache.
- Entries live only in Redis on the VM and expire within about a day. Redis is not part of a backup, so a cached answer never enters a backup archive.
- Redis writes periodic snapshots to its own container disk. A copy of an entry can persist there until the next snapshot; this is recorded in the runbook rather than fixed by changing Redis configuration.
- A tenant's entries can never be read for another tenant, because the tenant id is part of every key and no code path reads by question alone. SEC-17's tests are the proof.
- A publish, a rollback or an admin erasure purges the tenant's entries, and a knowledge-set or settings change makes them unreachable even if a purge fails.


---

## 5. What is deliberately not built, and why

| Not built | Why |
|---|---|
| A second cache alongside the existing one | The existing cache (CONV-15) already skips the LLM call; this work makes it shared and longer-lived |
| An invalidation worker, an event outbox, document-to-answer maps | Knowledge sets are already immutable, and the key in §4.1 already covers every change |
| Extra scoping by visitor, permission or locale | EVA has none: visitors are anonymous, the bot is read-only and the product is English-only |
| Matching paraphrased questions (the semantic layer) | §12 |
| A cache of retrieval results | Retrieval took about 10 ms at the median in a probe, and a repeated question already skips the embedding lookup through the query cache |
| Merging identical simultaneous requests, distributed locks, cache warming | No measured problem to solve |
| Moving the lookup ahead of retrieval | Decision 4: it would skip the confidence check on every hit for a saving of tens of milliseconds |
| Dashboard screens, per-tenant settings and per-tenant statistics | Deferred: the metrics interface stays without a screen, and decision 8 keeps the switch at the environment level |
| An OpenTelemetry tracing integration | It would be a new dependency; EVA has its own spans and metrics |
| A new alert for a cache failure | A cache failure costs a miss, not availability; the counter in §4.9 is enough |
| Keeping entries in Postgres instead of Redis | It would need a schema change and would put cache writes on the database's hot path, which has already been a bottleneck. Isolation is instead proven by tests, entries expire within a day, and nothing enters a backup |
| Invalidating an entry on a visitor's thumbs-down | The feedback endpoint is public, so it would hand a stranger a way to flush entries and spend the tenant's money. The runbook purge is the remedy for a reported bad answer |
| New database tables | That would be a schema change under the frozen schema |

---

## 6. Evidence behind the decisions

All of it was measured read-only on 2026-12-11.

**Repeat questions.** 1,545 visitor messages from 16 November to 10 December, of which 1,448 were a conversation's first turn.

| Window | First-turn questions that repeat |
|---|---|
| 5 minutes (today's cache) | 12.2% |
| 1 hour | 20.4% |
| 24 hours | 24.1% |
| 7 days | 24.4% |

**Caution on that data.** 97.7% of the first turns belong to tenants named "Pub", and 1,295 of them fall on 18–20 November. That looks like load-test traffic, so the repeat rate for real customers is unknown. After the deploy, the hit counter will show the real rate.

**Normalisation.** The stricter rule of §4.2 lost 0 of the repeats on the same 1,448 questions.

**What a hit saves.** Across 45 answers that carry latency figures, the averages were 437 prompt tokens and 61 completion tokens, and the median LLM time was about 1 second. A hit also skips the separate call that generates suggestions when those are on. Recorded cost is 0 because no prices are configured, so savings are in tokens.

**Bots.** The database holds 122 bots for 122 tenants, one bot per tenant. Scoping the key by bot costs nothing on this data and protects a tenant that adds a second bot with different knowledge.

---

## 7. Work packages

One pulse runs one package. A package is done when its "Done when" holds, its tests pass in the full suite, the work is committed with `wp-<id>: ...` and explicit `git add <files>`, and the commit is pushed to `m8-response-cache`.

### WP-51 — the cache module (no change to a turn yet)

**Do.**
- Create `backend/api/app/conversation/response_cache.py` with the cache class for §4.1 to §4.4, §4.7 and §4.10 (purge), plus `normalise()` for §4.2. Keep `controls.cache()` as the accessor the rest of the code uses.
- Write `tests/test_response_cache.py` using `FakeRedis`, extended only as far as the commands used here.

**Done when.** The tests in §8 marked WP-51 pass, and no existing test changes.

### WP-52 — wiring into the turn

**Do.**
- Replace the in-process cache behind `controls.cache()`.
- Add `b.active_knowledge_set_id` to the `conversation_context()` query.
- Give the lookup and the write the full scope, with the fingerprint of §4.3.
- Add the never-store rules of §4.6, the failure handling of §4.7, and the off switch and configuration of §4.8.
- Add the purge call to the admin erasure route (§4.10).
- Update the module docstring in `controls.py`, which describes the in-process design.
- Adapt the eight existing cache tests where behaviour changed by decision: the normalisation test and the expiry-and-eviction test. The other six keep their meaning; their calls may need the new signatures. The turn-level tests need the accessor patched to an instance over `FakeRedis`, because the test suite has no Redis service. Do not add a Redis service to CI.

**Done when.** The tests in §8 marked WP-52 pass, the full suite passes, and the eight existing cache tests pass in their adapted form.

### WP-53 — proofs, metrics, documents

**Do.**
- Write the isolation and freshness suite (§8, WP-53) and the metrics tests.
- Add the metrics and log fields of §4.9.
- Documents:
  - `docs/FEATURES.md`: a new section `## M8 — Response cache` with the four rows below, and the summary counts updated the way the §8.53 reconciliation updated them;
  - `docs/PLAN.md`: the next free numbered section (grep for existing `8.5x` headings first) recording the decisions in §2 as rulings, with the operator's approval date, and the evidence in §6;
  - `docs/RETRIEVAL.md`: the next free numbered section describing the response cache's contract, placed after the query cache section, which already refers to the response cache;
  - `docs/ops/RUNBOOK.md`: a short section covering the off switch, what a Redis failure looks like, that a publish or an admin erasure clears a tenant's entries, where entries live and that they are not in a backup, the snapshot note in §4.11, and the exact commands to purge one tenant's entries by hand when a bad answer is reported;
  - `docs/HANDOVER.md`: a one-line pointer;
  - `docs/SEMANTIC-CACHE-DESIGN.md`: the text of §12, copied as written, with its "not to be built" status line;
  - `AGENTS.md`: the loop-state block, as the charter asks at the end of each package.

**The four registry rows** (check that none of these IDs exists before using them):

| ID | Feature |
|---|---|
| CONV-16 | Shared exact response cache in Redis, scoped by tenant, bot, knowledge set, policy fingerprint and model; 24-hour lifetime; capped |
| CONV-17 | Stricter question normalisation and the never-store rules |
| SEC-17 | Isolation and freshness proof suite |
| OPS-20 | Cache metrics, off switch and runbook note |

**Done when.** The §8 tests marked WP-53 pass, the full suite and the eval gate pass, the guardrail tests that read documents pass, the six documents and the registry rows are updated, and CI is green on the pushed commit.

---

## 8. Required tests

Every new guard is verified by breaking what it guards, seeing the test fail, and restoring. Say in the report which breakage each guard was checked with.

**WP-51**
- Normalisation: case, whitespace and a trailing `?` fold to one key.
- Normalisation: `$30` and `30%`, `3.5 mm` and `35 mm`, and `C++` and `C#` never share a key.
- Normalisation: `refund` and `return` never share a key (no stemming or synonyms).
- Scope: any one of tenant, bot, knowledge set, fingerprint or model differing gives a different key.
- Fingerprint: changing any one of bot name, bot instructions, threshold, suggestion settings or tenant settings changes it; raising `ANSWER_CONTEXT_VERSION` changes it.
- A corrupt or incomplete stored object is deleted and treated as a miss.
- An object over 16 KiB is not stored.
- Lifetime: every written lifetime lies between 0.9 and 1.1 times the configured one; a configured lifetime outside the allowed range is clamped.
- Per-tenant cap holds after more writes than the cap.
- Overall cap holds after more writes than the cap.
- Removing one tenant's oldest entries never removes another tenant's entry.
- After any write, no index holds more than its cap entries.
- A name whose entry has expired or been evicted is gone after the next write or purge; an index may name expired entries in between (§4.4 rules 2 to 4).
- Purge removes every entry and index entry of that tenant and nothing of another tenant.
- A raising client makes lookup, write and purge return as a miss or a no-op, and raises nothing.

**WP-52**
- The same first-turn question in a second conversation is served from the cache, with the stored citations and suggestions and `cached: true` in the final event.
- Fidelity: the cached answer is exactly the stored answer, citations and suggestions, including unicode and markdown.
- Two turns for the same question written one after the other leave one consistent entry that reads back correctly.
- A cached turn stores the assistant message and records no LLM usage, so a tenant's budget is not charged.
- A turn with history never looks the cache up (existing test, kept).
- A declined, a handover and a degraded turn are never stored (existing tests, kept; add the decline if it is missing).
- The preview route performs no cache read and no cache write.
- A question containing an email, and one containing a phone number, are answered normally and not stored.
- A clean question whose answer contains an email or a phone number is not stored.
- Erasing a conversation purges that tenant's entries and leaves another tenant's entries alone.
- An answer served by the second provider in the chain is not stored; the same question answered by the first provider afterwards is stored.
- With the switch off, there is no read and no write, and the turn is normal.

**WP-53**
- Two tenants asking the identical question: the second tenant's answer is generated fresh, and its cache holds its own entry only.
- Two bots in one tenant with different knowledge: the same question on each bot never returns the other bot's answer.
- Freshness with the purge out of the way: an entry written under one knowledge set is not served after the bot's active set has been changed in the database directly, and the visitor gets a newly generated answer.
- The same for each of: a change to bot instructions, a change to the confidence threshold, and a change to the model.
- Publish clears the tenant's entries in Redis.
- Redis failing on lookup: the visitor still receives a normal grounded answer.
- Each lookup outcome and each write outcome raises its counter, and the entry gauge matches the index size it reads.

---

## 9. Rails

- No new dependency, and no change to any requirements file. If one seems needed, `HALT(ruling)`.
- No schema change and no migration. No new API route or request field.
- Do not edit `docs/ARCHITECTURE.md` or `docs/STACK.md`; a test checks their checksums.
- Do not change `compose.yaml`, and do not set or change a Redis memory limit or eviction policy. The caps are enforced by the application.
- No semantic or similarity matching of any kind. No retrieval cache.
- No change to retrieval, the confidence floor, rate limits or budgets.
- Do not rebuild, restart or deploy anything. Do not `pip install` into a container.
- Commit only to `m8-response-cache`. Never to `master`. No force-push, no `git add -A`.
- Back-up files stay outside the repo; a guardrail test rejects machine paths.
- When adding a numbered section to a document, grep for the existing numbers first.
- In `docs/FEATURES.md`, status cells can begin with bold markers, so a plain search for "done" misses rows; read the table header first.
- Do not re-record `tests/eval/baseline.json` or edit `tests/eval/golden_v1.json`.
- The product is English-only; add no language handling.
- Report any touch to a path not listed in §7. "Outside-scope touches: none" is the expected result.

---

## 10. Handover protocol

1. The approved brief is committed on `m8-response-cache` as `docs/RESPONSE-CACHE-BRIEF.md`, as the first commit on that branch.
2. WP-51, WP-52 and WP-53 are sent to the canvas loop conversation `f957aa16-2204-4904-a8f6-d1a8bac369ea`, one pulse each, in order, each after the previous package is reported done.
3. CI runs on every push to every branch, so no pull request is needed for the verdict. Talos reads the CI verdict for each pushed commit from the gateway and reports it.
4. The loop stops after WP-53 with CI green.
5. On the operator's go, Talos rebuilds the API image and recreates the API container, then checks on the live site: the same first-turn question asked twice gives `cached: true` on the second turn; the key is present under `eva:rc:`; Redis memory is in line with the caps; the counters appear on the loopback metrics endpoint; a publish makes the next ask a fresh answer; and all seven services are healthy.
6. Merging to `master` happens only on the operator's word.

---

## 11. Report at the end of each package

Follow the charter's report format (files changed, tests run and passed, registry rows moved, outside-scope touches, commit hashes, open questions or halts), and add this table, one row per requirement of this brief:

| Requirement | Status | Evidence |
|---|---|---|
| (each item from §4 and §8) | pass, fail, deferred or not applicable | test name, or commit and what was measured |

For WP-53 the table covers the whole brief, including the items this handover defers, marked deferred with §12 or §5 as the reason.

---

## 12. Design note: the semantic layer — not to be built in this handover

**Status:** design only. Not approved for build. No code, test or configuration for it belongs in the three work packages.

**What it would do.** Reuse an answer when a visitor words a question differently from the way it was asked before.

**Why it is not built now.**
- A similarity score decides whether a new wording means the same as a stored one. That cannot be done reliably by similarity alone: "How do I reset my password?" and "How do I reset my password without access to my email?" are nearly identical in wording and different in meaning.
- A semantic hit would be served without retrieval, so the confidence check, which is EVA's main control against unsupported answers, would not run for that turn.
- A labelled set of same-meaning and near-miss question pairs is needed to set and prove the similarity threshold. None exists.

**What the build in this handover leaves ready.** Every cache entry is already scoped to tenant, bot, knowledge set, policy fingerprint and model. A semantic layer needs only to add the question's embedding to each entry.

**The design that tenants' labelled questions make possible.** A tenant can add question-and-answer pairs, and EVA stores each pair as one chunk.
- Only questions the tenant has written can be matched. A visitor's wording is never an anchor for another visitor.
- For each labelled question in the active knowledge set, an answer is generated once.
- A visitor question receives that answer only if two things hold: its similarity to the labelled question is above a threshold set per question type, and it contains no number, product name or negation that the labelled question lacks.
- Whether the tenant reviews the generated answers before they can be served is an open design question.

**What must be true before any semantic answer is served.**
1. An operator ruling, because the locked architecture describes response caching only for identical normalised questions.
2. A labelled evaluation set: labelled questions plus altered copies (a changed number, an added condition, a negation), each marked same-meaning or not, with a measured false-match rate at the chosen threshold.
3. A first period in measurement-only mode, which records would-be matches and serves nothing, as was done for the reranker.

**Until then**, a paraphrase is handled the way it is today: normal retrieval, the confidence check, and a fresh grounded answer.

---

## 13. Known limitations

These are accepted, not hidden. Each says what would change it.

- **One visitor can influence what later visitors are served.** Sharing one answer per question is the point of the cache, so a visitor who gets the model to produce a poor answer to a common question can affect others for up to a day. The limits in place: the injection check runs before the turn; only clean, grounded, non-degraded answers are stored; retrieval and the confidence check run before every hit; entries expire within about a day; a publish or an admin erasure purges them. The remedy for a reported bad answer is the runbook's purge commands. A shorter lifetime is the lever if this ever bites.
- **A bad answer is repeated consistently.** The cache trades variety for consistency: a wrong answer is served to everyone who asks that way until it expires or is purged.
- **No per-turn "cached" marker in the database.** A cached answer is stored as an ordinary assistant message with no token counts. Hit and miss rates come only from the metrics counters. Adding a marker would be a schema change and is out of scope.
- **The entry gauge is an upper bound**, because expired entries are pruned from the index lazily (§4.4).
- **The personal-data screen is a pattern, not a guarantee.** A name or an address in a question is not caught. The 24-hour lifetime, the answer-side screen and the erasure purge are the compensating controls.
- **The caps are starting values**, sized on an estimate of 1–3 KB per answer. The live check after deploy reports the real figure.
- **Real-customer repeat rates are unknown** until the hit counter has real traffic (§6).

---

## 14. Pulse texts

Send one pulse per package. Each names this file as its authority, because the loop follows the newest pulse only.

**WP-51**

```
WP-51 [M8] — response cache module.
Authority for this turn: docs/RESPONSE-CACHE-BRIEF.md, approved by the operator on 2026-12-11. Read all of it; build only §7 WP-51, to §4.1–4.4, §4.7 and §4.10, with the tests in §8 marked WP-51. §9 lists the rails.
Repo: /home/ubuntu/work/eva. Confirm you are on branch m8-response-cache; if not, HALT(ruling).
This package changes no turn: the cache behind controls.cache() is replaced in WP-52.
Constraints: no new dependency; no schema or API change; no change to compose.yaml or Redis settings; no deploy, rebuild or pip install; commit only on m8-response-cache with explicit git add.
Report: files changed, tests run and passed, how each new guard was broken and seen to fail, outside-scope touches, commit hash, open questions or HALT(ruling).
```

**WP-52**

```
WP-52 [M8] — wire the shared response cache into the turn.
Authority for this turn: docs/RESPONSE-CACHE-BRIEF.md, approved by the operator on 2026-12-11. Build only §7 WP-52: §4.1 scope at the lookup and the write, §4.3 fingerprint, §4.5 unchanged position, §4.6 never-store rules (both the question and the answer are screened), §4.7 failure handling (150 ms timeouts and asyncio.to_thread), §4.8 switch and configuration, the erasure purge in §4.10, and the tests in §8 marked WP-52. The suite has no Redis service: patch the accessor to an instance over FakeRedis; do not add a Redis service to CI. §9 lists the rails.
Repo: /home/ubuntu/work/eva, branch m8-response-cache; if not on it, HALT(ruling).
If the first-choice provider cannot be identified without new plumbing, HALT(ruling) rather than adding it.
Constraints as for WP-51: no new dependency, no schema or API change, no semantic matching, no change to retrieval or the confidence floor, no deploy.
Report: files changed, full-suite counts, which existing cache tests changed and why, how each new guard was broken and seen to fail, outside-scope touches, commit hash, open questions or HALT(ruling).
```

**WP-53**

```
WP-53 [M8] — proofs, metrics and documents.
Authority for this turn: docs/RESPONSE-CACHE-BRIEF.md, approved by the operator on 2026-12-11. Build only §7 WP-53: the isolation and freshness suite and the metrics tests (§8, WP-53), the metrics and log fields (§4.9, including the lookup duration on the span), the documents listed in §7 and the four registry rows there, plus the runbook section that names the purge commands and the snapshot note in §4.11. Copy §12 into docs/SEMANTIC-CACHE-DESIGN.md as written; build none of it. Grep for existing section numbers before adding one. §9 lists the rails.
Repo: /home/ubuntu/work/eva, branch m8-response-cache; if not on it, HALT(ruling).
Constraints as before, plus: do not edit docs/ARCHITECTURE.md or docs/STACK.md; do not re-record tests/eval/baseline.json; no deploy.
Finish with the full report the charter asks for and the requirement table in §11 covering the whole brief. Then stop: do not start further work, and do not merge to master.
```
