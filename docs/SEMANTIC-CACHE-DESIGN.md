# Semantic cache — design only, not to be built

> **Status:** design only. Not approved for build. No code, test or configuration for it belongs in any work package. This file copies §12 of `docs/RESPONSE-CACHE-BRIEF.md` (revision 2) as written.

## Design note: the semantic layer — not to be built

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


