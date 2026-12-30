"""Append-only audit trail (R29).

Writes and reads are always tenant-scoped: the tenant comes from the authenticated
identity, and RLS is the backstop if application code ever gets it wrong.

The row is written on the caller's transaction, so an admin mutation and its audit
entry commit atomically: a mutation that rolls back leaves no audit claiming it
happened, and a mutation cannot commit without its record.
"""

import json
import uuid
from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.orm import Session


def record(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None,
    detail: Mapping[str, object] | None = None,
    ip: str | None = None,
) -> None:
    """Append one audit row inside the caller's transaction."""
    session.execute(
        text(
            "INSERT INTO audit_logs"
            " (tenant_id, actor_user_id, action, entity_type, entity_id, detail, ip)"
            " VALUES (:t, :a, :action, :etype, :eid, CAST(:detail AS jsonb), :ip)"
        ),
        {
            "t": str(tenant_id),
            "a": str(actor_user_id) if actor_user_id else None,
            "action": action,
            "etype": entity_type,
            "eid": str(entity_id) if entity_id else None,
            "detail": _as_json(detail or {}),
            "ip": ip,
        },
    )


def _as_json(detail: Mapping[str, object]) -> str:
    return json.dumps(detail, default=str, sort_keys=True)


# Actions worth recording. Keeping the vocabulary closed prevents typo'd action
# names from silently fragmenting the trail.
class Action:
    USER_CREATED = "user.created"
    USER_ROLE_CHANGED = "user.role_changed"
    LOGIN_SUCCEEDED = "auth.login_succeeded"
    LOGIN_FAILED = "auth.login_failed"
    LOGOUT = "auth.logout"
    TENANT_REGISTERED = "tenant.registered"
    HANDOVER_CREATED = "handover.created"
    CREDENTIAL_SET = "credential.set"
    CREDENTIAL_DELETED = "credential.deleted"
    WEBHOOK_CREATED = "webhook.created"
    WEBHOOK_DELETED = "webhook.deleted"
    WEBHOOK_TESTED = "webhook.tested"
    BOT_CONFIG_UPDATED = "bot.config_updated"
    PASSWORD_CHANGED = "auth.password_changed"
    TENANT_SETTINGS_UPDATED = "tenant.settings_updated"
    CONVERSATION_ERASED = "conversation.erased"
    CONVERSATION_DEBUG_VIEWED = "conversation.debug_viewed"
    # M9. The SAR export can carry the same per-turn operational facts (model,
    # latency, token counts) as the debug view, so returning them is an audited
    # access on its own name rather than folded into the debug receipt.
    CONVERSATION_TELEMETRY_EXPORTED = "conversation.telemetry_exported"
    # SEC-15. Verification gets its own action name in both directions: a failed attempt
    # is the interesting one when a domain is being claimed by someone who cannot prove
    # it, and folding it into the success would hide that.
    DOMAIN_ADDED = "domain.added"
    DOMAIN_VERIFIED = "domain.verified"
    DOMAIN_VERIFY_FAILED = "domain.verify_failed"
    DOMAIN_REMOVED = "domain.removed"
    # SEC-16. One row per tenant per purge run, carrying counts only, so "the purge
    # deleted what it claims" stays answerable after arq has dropped the job result.
    RETENTION_PURGED = "retention.purged"
    # OPS-15. The knowledge and conversation command layers recorded nothing, so a
    # publish, a rollback, a draft preview and a started conversation left no trail
    # (§27 item 11's `unrecorded_modules`). Ids and counts only, never content: this
    # table is append-only and never purged, and a conversation's visitor
    # identifiers are erased on request (SEC-10) — a receipt that kept them would
    # outlive the erasure it describes.
    KNOWLEDGE_PUBLISHED = "knowledge.published"
    KNOWLEDGE_ROLLED_BACK = "knowledge.rolled_back"
    KNOWLEDGE_PREVIEWED = "knowledge.previewed"
    # M10 / KNOW-11. A soft delete removes a document from live and from the library;
    # the receipt names the document id and nothing else (no text, no filename).
    KNOWLEDGE_DOCUMENT_DELETED = "knowledge.document_deleted"
    # The 30-day hard purge of a soft-deleted document (KNOW-11): counts only.
    KNOWLEDGE_DOCUMENT_PURGED = "knowledge.document_purged"
    # M10 / ADMN-20. Per-document live-set actions: removing a document from live
    # (the document stays in the library) and pinning a chosen version in live.
    KNOWLEDGE_DOCUMENT_REMOVED = "knowledge.document_removed"
    KNOWLEDGE_VERSION_ACTIVATED = "knowledge.version_activated"
    CONVERSATION_STARTED = "conversation.started"
