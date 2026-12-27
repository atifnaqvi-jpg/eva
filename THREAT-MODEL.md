# Threat model: EVA — multi-tenant AI customer-support chatbot platform
<!-- threat-model-format: 1 -->

## System
EVA is a multi-tenant SaaS platform that embeds an AI support chatbot on a tenant's website.
It ships as one Docker Compose stack (`compose.yaml`): a FastAPI backend (`backend/api/`),
a Next.js dashboard (`dashboard/`), a vanilla-TS widget loader plus iframe app
(`backend/api/widget/`), an arq worker (`backend/worker/`), an embedding service
(`backend/embed/`), PostgreSQL+pgvector, Redis, and Caddy as the only ingress
(`caddy/Caddyfile`). One operator runs it on a single host (Netcup VPS,
`docs/ARCHITECTURE.md` §20.1); the repository default serves plain HTTP on :80 for any
Host, and TLS exists only when `EVA_DOMAIN` names a domain. Each tenant operates its own
bot, knowledge base and provider credentials; visitors reach the bot only through the
widget. Not shipped in the product images: `tests/`, `scripts/`, `demo-site/`,
`.github/`, `docs/` — fixtures, seeders and operator tooling; `scripts/ops09_backup.py`
does run on the host under `ops/systemd/eva-backup.service`. `demo-site/` is an untracked
static showcase that `compose.yaml` mounts read-only at `/srv/demo-site` and Caddy serves
at `/demo/live-wire-crew/`; it embeds a live bot public id, so whether it ships is
(assumed).

## Principals
- P1 visitor: an anonymous person on a tenant's website who opens the widget. Controls: the widget session request (bot public id, `Origin` header), message text,
  `visitor_session_id`, `page_url`, handover contact fields, uploaded file bytes, CSAT
  rating. Trusted for: nothing beyond the one tenant's published knowledge.
- P2 tenant operator: a signed-in dashboard user of one tenant. Controls: login credentials, tenant settings, bot config and appearance, knowledge uploads, crawl URLs,
  FAQ text, webhook URLs, BYOK provider keys, retention window, domain entries. Trusted
  for: their own tenant only, at the role their account holds.
- P3 superadmin/platform operator: (assumed) the host operator — the `.env` file, the database owner role (`DATABASE_URL`), the age identity, the backup destination, the
  systemd units. The code has no platform-wide role: `owner` is the ceiling of one
  tenant's RBAC, so platform-wide power is out-of-band host access.
- P4 services: the arq worker, the embedding service, PostgreSQL, Redis, and the external LLM and SMTP providers. Trusted for: the platform's own data path. A provider still
  receives visitor text and tenant knowledge by design.

## Assets
- A1 tenant data isolation: one tenant's conversations, documents, chunks, credentials,
  settings and audit rows must never be readable or writable by another tenant.
- A2 visitor personal data: contact details, message text, page URL and uploaded files.
- A3 tenant secrets and tenant/platform money: BYOK provider keys, webhook signing secrets, per-tenant LLM token budgets and provider spend.
- A4 authentication material: session cookies, session rows, password hashes.
- A5 knowledge integrity: what the assistant serves as the tenant's truth.
- A6 platform secrets: `WIDGET_TOKEN_SECRET`, the age identity, database passwords, SMTP credentials, provider API keys.
- A7 accountability: the append-only audit trail of admin mutations and handovers.
- A8 platform availability: provider capacity, queue depth, database and disk.

## Wanted
- W1 a tenant reads or writes another tenant's data through any route (conversations, documents, chunks, credentials, settings, audit rows). Where: S1, S3, S6, S7. Why:
  cross-tenant leakage is the owners' first priority and the platform's core promise
  (`docs/ARCHITECTURE.md` §16.3, risk register #2 — Critical).
- W2 visitor personal data reaching a principal other than the tenant that received it, or surviving the tenant's own retention window. Where: S1, S3, S6, S11. Why: the
  owners' second priority (GDPR/CCPA posture is a selling point, §19.3).
- W3 a BYOK provider key leaves the age-encrypted vault — returned by an API, written to an audit row or a log line, or readable in plaintext on disk. Where: S4, S5. Why: the
  owners' third priority (§16.2 write-only credential storage).
- W4 session or authentication weakness: session fixation or replay, a cookie usable against another tenant, role escalation, or a password not stored as Argon2id. Where:
  S2, S3. Why: the owners' fourth priority (§19.1 baseline controls).
- W5 a principal crossing a privilege boundary: a viewer or admin performing an owner-only action, a tenant reaching another tenant's admin surface, or an unauthenticated caller
  reaching an admin route. Where: S2, S3, S10. Why: the owners' fifth priority.
- W6 a tenant-supplied URL used to reach internal services or the cloud metadata endpoint
  (SSRF). Where: S5. Why: tenant-controlled outbound URLs are a documented MVP feature —
  webhook management (R44, `docs/ARCHITECTURE.md` §17.5 endpoint table) and website
  crawling (R18, §9.7) — and the BYOK custom LLM base URL lets a tenant point the
  server at any host; the controls that must hold are I23–I27.
- W7 prompt or indirect-injection content changing what the assistant answers or reveals.
  Where: S7. Why: documented class (§19.2).
- W8 (assumed) abuse that spends a tenant's or the platform's LLM budget without the
  tenant's consent, from an unauthenticated or low-privilege caller. Where: S1, S7.

## Not wanted
- N1 Defects in the voice subsystem. Reason: the `VoiceProvider` protocol and the
  `/widget/voice-sessions` route are reserved for V2 and the route returns 501; the product is text-only, so no voice path is reachable. Source: `docs/ARCHITECTURE.md` §15, §17.5 and risk register #3 (scope creep is deferred, an owner ruling is required).
- N2 Defects in the business-connector subsystem. Reason: `app/integrations/connector.py`
  is an empty protocol and registry; the MVP ships zero concrete connectors, and the read/write split exists so a future connector cannot silently gain write access. Source: `docs/ARCHITECTURE.md` §14 and risk register #3.

## Validation
- V1 A cross-tenant finding must name the route, the principal that made the request and
  the handler path to the operation, and must show the row or object actually returned or
  modified across two tenants. The runtime role is subject to RLS, so "the query has no
  tenant predicate" alone is not a finding.
- V2 A BYOK finding must show the plaintext key in an API response, an audit row, a log
  line, or a file outside the vault, and must name the endpoint or sink that produced it.
- V3 A visitor-PII finding must show the identifier or content reaching a principal other
  than the receiving tenant, or surviving the tenant's retention window, and must name the
  row or file it was read from.
- V4 An authentication or authorization finding must name the session or token used, the
  role it carried, and the handler that accepted it without the required check.
- V5 Run `python -m pytest tests/test_tenant_isolation.py tests/test_authz_isolation.py
  tests/test_tenant_session.py tests/test_byok_vault.py tests/test_injection_corpus.py
  tests/test_indirect_injection.py` for the isolation, vault and injection classes;
  `tests/test_metrics_exposure.py tests/test_caddy_routing.py` for ingress;
  `tests/test_rate_limits.py tests/test_retention.py tests/test_erasure.py` for cost and
  retention. Widget and dashboard classes run `node --test 'backend/api/widget/test/*.test.mjs'`
  and `node --test 'dashboard/test/*.test.mjs'` after `npm ci && node build.mjs` in
  `backend/api/widget`.
- V6 A denial-of-service or cost finding counts only when one unauthenticated visitor
  request, or one request from a caller below admin, reaches it. A gap that only the
  operator's own configuration can trigger is not a finding.
- V7 Owners are asked which classes they have already closed as not actionable; those
  answers become `Not wanted` entries.

## Surfaces
### S1 Widget public API (visitor-facing)
- paths: `backend/api/app/widget/router.py`, `backend/api/app/widget/tokens.py`,
  `backend/api/app/widget/domains.py`, `backend/api/app/widget/appearance.py`,
  `backend/api/app/widget/uploads.py`, `backend/api/app/voice/**`, `backend/api/app/integrations/**`
- reached by: P1
- input: bot public id, `Origin` header, bearer widget token, message text,
  `visitor_session_id`, `page_url`, handover contact fields, uploaded bytes, CSAT rating
- invariants:
  - I1 Every route except `POST /widget/session` verifies the HMAC-signed widget token before touching data; an unset or short signing secret fails closed with 503. Enforced: `backend/api/app/widget/router.py` `_verify_token`; `backend/api/app/widget/tokens.py` `_secret`.
  - I2 The tenant is taken from the token, never from the request body or a parameter. Enforced: `backend/api/app/widget/router.py` `create_session`, `start_conversation`.
  - I3 A conversation is usable only when the token's bot id equals the conversation's bot id, so one bot cannot act as a proxy for another in the same tenant. Enforced: `backend/api/app/widget/router.py` `_conversation_for`.
  - I4 The request `Origin` is re-checked against the bot's *verified* domains at every use, and an unverified or empty domain list refuses service. Enforced: `backend/api/app/widget/router.py` `_check_origin`, `_allowed_domains`; `backend/api/app/widget/tokens.py` `origin_matches`.
  - I5 Visitor traffic is rate limited per visitor, per IP and per tenant before any provider spend. Enforced: `backend/api/app/widget/router.py` `_rate_limit`; `backend/api/app/conversation/controls.py` `RateLimiter.check`.
  - I6 Widget appearance values served into a third party's page are allowlisted, not passed through. Enforced: `backend/api/app/widget/appearance.py` `normalise`.
- sinks: `conversations`, `messages`, `visitor_files` and `feedback` rows; the LLM provider call; the retrieval index; the handover email and webhook; the response cache.

### S2 Authentication, sessions and RBAC
- paths: `backend/api/app/auth/**`, `backend/api/app/rbac/policy.py`, `backend/api/app/security/passwords.py`, `backend/api/app/security/argon2.py`
- reached by: P1, P2
- input: email, password, tenant name, session cookie
- invariants:
  - I7 Passwords are stored as Argon2id hashes at the configured cost, never in plaintext or with a weaker algorithm. Enforced: `backend/api/app/security/passwords.py` `hash_password`, `verify_password`.
  - I8 The session cookie is HttpOnly, SameSite=Lax and Secure by default, and a login issues a fresh session row rather than reusing the old one. Enforced: `backend/api/app/auth/router.py` `_set_session_cookie`; `backend/api/app/auth/service.py` `_issue_session`, `login`.
  - I9 Only a digest of the session token is stored, and a revoked or expired session resolves to no identity. Enforced: `backend/api/app/security/passwords.py` `hash_token`; `backend/api/app/auth/service.py` `resolve_session`.
  - I10 Every authenticated request passes one dependency that resolves the identity and the tenant, so no route can authenticate itself differently. Enforced: `backend/api/app/auth/dependencies.py` `current_user`.
  - I11 Role checks are server-side and ordered owner > admin > viewer; an unknown role string is denied. Enforced: `backend/api/app/rbac/policy.py` `require`, `at_least`.
- sinks: `users` and `sessions` rows; the session cookie; the audit log.

### S3 Admin and tenant API (dashboard-facing)
- paths: `backend/api/app/botconfig/**`, `backend/api/app/knowledge/router.py`, `backend/api/app/conversation/router.py`, `backend/api/app/conversation/archive.py`, `backend/api/app/conversation/erasure.py`, `backend/api/app/admin/router.py`, `backend/api/app/analytics/router.py`, `backend/api/app/audit/router.py`, `backend/api/app/settings/router.py`, `backend/api/app/settings/llm_router.py`, `backend/api/app/observability/debug.py`, `backend/api/app/compliance/**`, `backend/api/app/handover/service.py`, `backend/api/app/handover/policy.py`, `backend/api/app/handover/channels.py`, `backend/api/app/handover/transcript.py`, `backend/api/app/analytics/gaps.py`, `backend/api/app/knowledge/queue.py`, `backend/api/app/knowledge/service.py`, `backend/api/app/observability/tracing.py`
- reached by: P2
- input: tenant settings, bot config and appearance JSON, knowledge content and publish targets, conversation ids, retention days, member roles, LLM provider choice
- invariants:
  - I12 The tenant id is taken from the session and injected into the query layer, never read from a body, path or query field. Enforced: `backend/api/app/auth/dependencies.py` `scoped_session`; `backend/api/app/db/session.py` `tenant_session`.
  - I13 Destructive and administrative routes require at least admin, membership management requires admin, and only an owner may appoint another owner. Enforced: `backend/api/app/auth/dependencies.py` `require_role`; `backend/api/app/admin/router.py` `create_user`.
  - I14 Owner-only operational data (per-turn model, latency and token facts) is refused to admins and viewers, and every granted read leaves an audit receipt. Enforced: `backend/api/app/observability/debug.py` `debug_conversation`.
  - I15 Conversation transcript reads and the data-subject export filter on the caller's tenant id as well as the role. Enforced: `backend/api/app/conversation/archive.py` `_load`, `export_conversation`.
  - I16 Tenant configuration mutations append an audit row in the same transaction as the change (bot config, publish/rollback, credentials, tenant settings, webhook creation and deletion, member creation). Enforced: `backend/api/app/audit/service.py` `record`; `backend/api/app/botconfig/router.py` `update_bot`; `backend/api/app/knowledge/router.py` `publish`.
  - I17 The handover email is the only path that carries visitor contact details and transcript text out of the platform: the recipient comes from the tenant's own configured address, the body is rendered as plain text, and a reply is addressed to the visitor only through an explicit `Reply-To`. Enforced: `backend/api/app/handover/policy.py` `settings`; `backend/api/app/handover/transcript.py` `compile_transcript`; `backend/api/app/handover/channels.py` `EmailChannel.send`.
- sinks: tenant rows and settings; the knowledge publish pointer; the audit log; the response cache; the vault; outgoing email and webhooks.

### S4 BYOK vault and secret storage
- paths: `backend/api/app/security/vault.py`, `backend/api/app/settings/router.py`, `backend/api/app/settings/llm_router.py`, `backend/api/app/handover/webhook_router.py`
- reached by: P2
- input: provider name, API key, webhook URL and event list
- invariants:
  - I18 No response model on the credential routes can carry a secret; the key is accepted once, encrypted before the row is written, and never returned. Enforced: `backend/api/app/settings/router.py` `CredentialSummary`, `set_credential`.
  - I19 Provider keys live only as age-encrypted files; the database holds a relative `key_reference`, and the identity file lives outside the repository. Enforced: `backend/api/app/security/vault.py` `put`, `get`, `key_reference`.
  - I20 A vault path is derived from an allowlisted provider name and re-checked for containment inside the vault directory before any filesystem write. Enforced: `backend/api/app/security/vault.py` `_validate_provider`, `_path_for`.
  - I21 The audit trail records only the provider and a last-4 hint, never the key. Enforced: `backend/api/app/settings/router.py` `set_credential`; `backend/api/app/audit/service.py` `record`.
  - I22 A webhook signing secret is generated server-side, stored in the vault, and returned only once in the creation response; no later read returns it. Enforced: `backend/api/app/handover/webhook_router.py` `create_webhook`; `backend/api/app/handover/webhooks.py` `generate_secret`.
- sinks: `api_credentials` and `webhooks` rows; age ciphertext files; the append-only audit log; the outbound LLM request that carries the key.

### S5 Tenant-controlled outbound requests (SSRF class)
- paths: `backend/api/app/handover/webhooks.py`, `backend/api/app/handover/webhook_router.py`, `backend/api/app/settings/llm_router.py`, `backend/api/app/ingestion/crawler.py`
- reached by: P2
- input: webhook URL and event list, custom LLM base URL, crawl start URL
- invariants:
  - I23 A tenant-supplied URL is validated before every send, not only at creation: only http/https, only allowlisted ports, and every resolved address must be public. Enforced: `backend/api/app/handover/webhooks.py` `validate_url`, `deliver`.
  - I24 Redirects are not followed, so a permitted URL cannot redirect into a refused address. Enforced: `backend/api/app/handover/webhooks.py` `deliver` (`_NoRedirect`).
  - I25 Deliveries carry an HMAC over timestamp plus body, so a captured request cannot be replayed with a fresh timestamp. Enforced: `backend/api/app/handover/webhooks.py` `sign`, `verify`.
  - I26 The crawler stays on the configured host, honours robots.txt fail-closed, and is bounded by a page cap and a per-page byte cap. Enforced: `backend/api/app/ingestion/crawler.py` `crawl`, `same_site`, `RobotsCache.allowed`.
  - I27 A custom LLM base URL must be https and passes the same URL guard, unless the operator explicitly disabled the guard. Enforced: `backend/api/app/settings/llm_router.py` `_check_base_url`.
- sinks: outbound HTTP sockets to tenant-chosen hosts; the LLM provider call carrying tenant key and prompts; the DNS resolver.

### S6 File ingestion and visitor uploads
- paths: `backend/api/app/ingestion/**`, `backend/api/app/knowledge/router.py`, `backend/api/app/widget/uploads.py`, `backend/worker/worker/ingest_job.py`
- reached by: P1, P2
- input: uploaded file bytes and filename (owner), raw upload bytes and `filename` query parameter (visitor), crawled HTML
- invariants:
  - I28 The size cap is enforced while the body streams, before the bytes are parsed or stored. Enforced: `backend/api/app/knowledge/router.py` `upload`; `backend/api/app/widget/router.py` `upload_file`; `backend/api/app/config.py` `MAX_UPLOAD_BYTES`, `VISITOR_MAX_UPLOAD_BYTES`.
  - I29 A visitor file's type is decided by magic bytes, never by the filename or the client's Content-Type, and the stored path is opaque and tenant-scoped. Enforced: `backend/api/app/widget/uploads.py` `sniff`, `validate`.
  - I30 An owner upload whose bytes do not match its extension is refused, and unsupported formats never reach a parser. Enforced: `backend/api/app/ingestion/parsers.py` `parse`, `_check_bytes_match_suffix`.
  - I31 Chunks and document versions are written with the tenant id from the job context, so ingested content cannot land in another tenant's index. Enforced: `backend/worker/worker/ingest_job.py` `ingest_document`; `backend/api/app/knowledge/service.py` `create_version`.
- sinks: `document_versions.payload` (raw bytes in the database); `chunks` rows and vectors; the parsers (`pypdf`, `pdfplumber`, `python-docx`, `trafilatura`); the retrieval index that later answers visitors.

### S7 Conversation turn, retrieval and prompt assembly
- paths: `backend/api/app/conversation/**`, `backend/api/app/retrieval/**`, `backend/api/app/security/injection.py`
- reached by: P1, P2
- input: visitor message text, tenant instructions, retrieved chunk text, model choice
- invariants:
  - I32 A message matching an injection pattern is refused before it is stored or answered, and the refusal is audited with the pattern name. Enforced: `backend/api/app/conversation/service.py` `turn_events`; `backend/api/app/security/injection.py` `scan_message`.
  - I33 Retrieved content is wrapped in a per-request nonce delimiter and labelled untrusted, with the untrusted-data rule stated after the content. Enforced: `backend/api/app/conversation/prompt.py` `context_block`, `untrusted_data_reminder`.
  - I34 Retrieval filters on tenant id and the bot's published version ids, so a query cannot read another tenant's chunks or an unpublished version. Enforced: `backend/api/app/retrieval/hybrid.py` `dense_candidates`, `sparse_candidates`; `backend/api/app/retrieval/pipeline.py` `retrieve`.
  - I35 The tenant's monthly token budget is a hard stop checked before the turn spends, and the response cache is tenant-scoped. Enforced: `backend/api/app/conversation/controls.py` `check_budget`; `backend/api/app/conversation/response_cache.py` `ResponseCache`, `purge_tenant`.
  - I36 The assistant has no tool or action execution path — the answer is generated text only. Enforced: `backend/api/app/conversation/prompt.py` `system_prompt`; `backend/api/app/conversation/service.py` `_turn_events`.
- sinks: the LLM provider request (visitor text and tenant knowledge leave the host); `messages` rows; the response cache; handover triggers and emails.

### S8 Dashboard client
- paths: `dashboard/app/**`, `dashboard/lib/**`, `dashboard/test/**`, `dashboard/Dockerfile`, `dashboard/next.config.mjs`, `dashboard/package.json`
- reached by: P2
- input: credentials and form fields typed into the screens
- invariants:
  - I37 The dashboard talks to the API only with relative, same-origin requests and `credentials: "same-origin"`, so the session cookie is never sent to a third-party origin and no absolute API base URL can be mis-set. Enforced: `dashboard/lib/api.ts` `request`.
  - I38 The dashboard holds no secret material of its own: BYOK keys are posted once and only a masked summary is retained. Enforced: `dashboard/lib/api.ts` `setCredential`, `listCredentials`.
- sinks: the browser session cookie; the API routes above; the DOM of the dashboard pages.

### S9 Widget client (loader and iframe)
- paths: `backend/api/widget/src/**`, `backend/api/widget/build.mjs`, `backend/api/widget/package.json`, `backend/api/widget/tsconfig.json`, `backend/api/widget/demo/**`
- reached by: P1
- input: host-page DOM, `data-bot` attribute, `postMessage` traffic from the frame
- invariants:
  - I39 Nothing is fetched from or written to browser storage before the visitor opens the chat; the iframe is created only on the launcher's click. Enforced: `backend/api/widget/src/loader.ts` `openChat`; `backend/api/widget/src/shared/identity.ts` `createIdentity`, `id`.
  - I40 A durable visitor identifier is written only on explicit opt-in, and revoking deletes it rather than ignoring it. Enforced: `backend/api/widget/src/shared/identity.ts` `createIdentity`, `remember`.
  - I41 Every `postMessage` is accepted only when both `event.source` and `event.origin` match the expected frame and platform origin, and unknown message types are ignored. Enforced: `backend/api/widget/src/loader.ts` `onMessage`; `backend/api/widget/src/shared/protocol.ts` `isToLoader`.
  - I42 Model output is rendered as text nodes, never as HTML. Enforced: `backend/api/widget/src/app/app.tsx` `renderInline`.
  - I43 The loader bundle stays under the 10 KB gzipped budget, and the build fails when it does not. Enforced: `backend/api/widget/build.mjs` `LOADER_BUDGET`.
- sinks: the tenant's own website DOM; browser storage; the widget API in S1.

### S10 Ingress, proxying and observability exposure
- paths: `caddy/Caddyfile`, `compose.yaml`, `demo-site/**`, `backend/api/app/main.py`, `backend/api/app/config.py`, `backend/api/app/security/client_ip.py`, `backend/api/app/observability/metrics.py`, `backend/api/app/observability/alerts.py`, `backend/api/app/observability/logs.py`
- reached by: P1, P2, P4
- input: request Host header, forwarded-header values, scrape requests
- invariants:
  - I44 The unauthenticated `/metrics` endpoint is not routed on the public listener; only the loopback-published internal listener serves it, and that listener refuses every path except `/metrics` and `/health`. Enforced: `caddy/Caddyfile` `:8081` block; `backend/api/app/observability/metrics.py` `prometheus_router`.
  - I45 The rate-limit identity is taken from the last hop of `X-Forwarded-For` only when proxy headers are explicitly trusted, and the value must parse as an IP. Enforced: `backend/api/app/security/client_ip.py` `client_ip`, `trust_proxy_headers`.
  - I46 CORS is scoped to the widget paths with credentials off, so the admin API is not reachable cross-origin with a cookie. Enforced: `backend/api/app/main.py` `WidgetCORS`, `_widget_origins`.
  - I47 Security headers (HSTS, nosniff, frame deny, referrer policy) are emitted only over TLS. Enforced: `caddy/Caddyfile` `@tls` header block.
  - I48 Every secret the process needs (widget token secret, database URLs, SMTP password, provider keys) is read from the environment at import and defaults to empty rather than to a usable value, so an unset secret refuses the request instead of accepting it. Enforced: `backend/api/app/config.py` `WIDGET_TOKEN_SECRET`, `APP_DATABASE_URL`, `SMTP_HOST`.
- sinks: the internal metrics scrape listener; the rate-limit counters; browser CORS decisions.

### S11 Retention, erasure, audit storage and backups
- paths: `backend/api/app/retention/**`, `backend/api/app/conversation/erasure.py`, `backend/worker/worker/purge_job.py`, `backend/api/app/audit/service.py`, `backend/api/migrations/versions/0003_audit_append_only.py`, `scripts/ops09_backup.py`, `ops/systemd/**`
- reached by: P2, P3
- input: retention window in days, conversation id, backup destination, backup key material
- invariants:
  - I49 The retention window is bounded between one and 730 days and falls back to the 90-day default when absent or malformed, so retention can never become "keep forever" or "delete now". Enforced: `backend/api/app/retention/policy.py` `settings`, `validate`.
  - I50 The purge deletes only finished conversations, runs tenant by tenant inside that tenant's RLS context, and writes its receipt on the same transaction as the delete. Enforced: `backend/worker/worker/purge_job.py` `purge_expired`.
  - I51 An erasure removes the conversation and its visitor identifiers together with the messages, feedback, handovers and visitor files that cascade from it. Enforced: `backend/api/app/conversation/erasure.py` `erase_conversation`.
  - I52 The audit log is append-only for the runtime role: no UPDATE, DELETE or TRUNCATE, and a hard tenant delete is restricted rather than cascading. Enforced: `backend/api/migrations/versions/0003_audit_append_only.py` `upgrade`.
  - I53 A backup is encrypted with age, and the age identity is never copied into the backup set. Enforced: `scripts/ops09_backup.py` `run_backup`, `identity_paths`.
- sinks: `conversations` and their children; `audit_logs`; the off-box backup archive; the host filesystem holding the identity.

### S12 Data layer, migrations and the delivery pipeline
- paths: `backend/api/app/db/**`, `backend/api/migrations/**`, `backend/worker/worker/**`, `backend/api/Dockerfile`, `backend/worker/Dockerfile`, `backend/embed/**`, `backend/api/requirements.txt`, `backend/worker/requirements.txt`, `backend/embed/requirements.txt`, `.github/workflows/ci.yml`, `scripts/security_scan.py`, `scripts/admn13_walk.py`, `scripts/admn13_driver.mjs`, `scripts/admn15_evidence.py`, `scripts/admn16_walk.py`, `scripts/admn16_driver.mjs`, `scripts/admn17_walk.py`, `scripts/admn17_driver.mjs`, `scripts/ops13_checklist.py`, `scripts/security_baseline.json`, `scripts/fut04_single_tenant.py`, `scripts/m1_gate.py`, `scripts/m4_gate.py`, `scripts/m5_gate.py`, `scripts/m5_driver.mjs`, `scripts/ops08_load.py`, `scripts/ops08_sse.js`, `scripts/seed_widget_bot.py`, `scripts/seed_live_wire_crew.py`, `.env.example`, `.gitleaks.toml`, `requirements-dev.txt`, `backend/api/alembic.ini`, `backend/api/app/observability/__init__.py`, `backend/api/app/widget/__init__.py`, `dashboard/tsconfig.json`
- reached by: P3, P4
- input: migration scripts, container environment, dependency manifests, source code
- invariants:
  - I54 Every tenant-scoped table has row-level security enabled *and* forced, with a policy keyed on `app.tenant_id`, so a missing tenant context yields zero rows rather than every row. Enforced: `backend/api/migrations/versions/0001_core_schema.py` `upgrade`.
  - I55 The runtime database role is NOSUPERUSER and NOBYPASSRLS; only the migration owner may create policies or read unscoped. Enforced: `backend/api/migrations/versions/0001_core_schema.py` `upgrade`; `backend/api/app/config.py` `APP_DATABASE_URL`, `MIGRATION_DATABASE_URL`.
  - I56 The tenant GUC is set transaction-locally from server-side state and re-applied on every new transaction, so a pooled connection cannot carry another tenant's context. Enforced: `backend/api/app/db/session.py` `tenant_session`, `_apply_tenant_setting`.
  - I57 Privileged lookups that must cross the tenant boundary are fixed `SECURITY DEFINER` functions with the privilege revoked from the public. Enforced: `backend/api/migrations/versions/0002_auth_sessions.py` `upgrade`; `backend/api/migrations/versions/0006_widget_public_lookup.py` `upgrade`.
  - I58 Dependency scanning and SAST run as a blocking CI job with a dated, reasoned baseline, and the job fails if the scan itself cannot complete. Enforced: `scripts/security_scan.py` `main`; `.github/workflows/ci.yml` `security` job.
- sinks: the database role and its policies; the built container images; the CI dependency graph; the worker's job payloads.

## Global invariants
- G1 The tenant id is always derived from server-side state — the session row for an authenticated caller, the signed widget token for a visitor — and never from a body, header, path or query field. Enforced: `backend/api/app/auth/dependencies.py` `current_user`; `backend/api/app/widget/router.py` `_verify_token`.
- G2 The runtime database role is subject to row-level security on every tenant table, so an application-layer scoping bug fails closed rather than leaking. Enforced: `backend/api/migrations/versions/0001_core_schema.py` `upgrade`; `backend/api/app/db/session.py` `tenant_session`.
- G3 Secrets live in the environment or in the age-encrypted vault; no secret is committed, returned by an API, or written to the append-only audit log. Enforced: `backend/api/app/config.py`; `backend/api/app/security/vault.py` `put`, `get`; `backend/api/app/settings/router.py` `set_credential`.
- G4 The audit log is append-only and its rows carry counts and identifiers, never conversation content, visitor contact details or key material. Enforced: `backend/api/app/audit/service.py` `record`, `_as_json`; `backend/api/migrations/versions/0003_audit_append_only.py` `upgrade`.
