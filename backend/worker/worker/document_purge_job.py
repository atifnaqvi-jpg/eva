"""arq cron job: hard-purge soft-deleted documents after the 30-day window (KNOW-11).

The operator's ruling (PLAN §8.60 ruling 4) is: *"Delete is a soft delete with a 30-day
window ... a worker job hard-purges payload, chunks and embeddings at day 30."*

What is purged, literally: the stored original bytes (``document_versions.payload``)
and every chunk with its embedding. The document and version rows stay — version
metadata is kept forever (ruling 9, "no pruning in M10"), and a knowledge set's
membership rows still resolve. Idempotent: a document is selected only while it still
holds bytes or chunks, so a daily run does not write a receipt for work already done.

Runs tenant by tenant inside that tenant's RLS context, like OPS-09's conversation
purge: the worker connects as ``eva_app``, so an unscoped DELETE would match zero rows
while reporting success. Each tenant's run writes a counts-only receipt on the same
transaction as its delete.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

from app.audit.service import Action, record
from app.db.session import tenant_session
from app.knowledge.service import SOFT_DELETE_PURGE_DAYS
from app.observability import logs as obs_logs

logger = logging.getLogger(__name__)


def _tenants(session) -> list[str]:
    rows = session.execute(text("SELECT id::text AS id FROM tenants ORDER BY created_at"))
    return [row[0] for row in rows]


async def purge_deleted_documents(ctx: dict) -> dict:
    """Purge payload, chunks and embeddings of documents deleted more than 30 days ago."""
    from app.db.session import SessionLocal

    with SessionLocal() as session:
        session.begin()
        tenants = _tenants(session)
        session.commit()

    purged_total = 0
    per_tenant: dict[str, int] = {}

    for tenant_id in tenants:
        with obs_logs.scoped(tenant_id=tenant_id):
            with tenant_session(tenant_id) as session:
                documents = session.execute(
                    text(
                        """
                        SELECT d.id
                          FROM documents d
                         WHERE d.tenant_id = :tenant_id
                           AND d.deleted_at IS NOT NULL
                           AND d.deleted_at < now() - make_interval(days => :days)
                           AND EXISTS (
                               SELECT 1
                                 FROM document_versions v
                                WHERE v.document_id = d.id
                                  AND v.tenant_id = :tenant_id
                                  AND (v.payload IS NOT NULL OR EXISTS (
                                      SELECT 1 FROM chunks c
                                       WHERE c.document_version_id = v.id
                                         AND c.tenant_id = :tenant_id))
                           )
                        """
                    ),
                    {"tenant_id": tenant_id, "days": SOFT_DELETE_PURGE_DAYS},
                ).scalars().all()
                ids = [str(d) for d in documents]
                if ids:
                    chunk_rows = session.execute(
                        text(
                            """
                            DELETE FROM chunks
                             WHERE tenant_id = :tenant_id
                               AND document_version_id IN (
                                   SELECT id FROM document_versions
                                    WHERE tenant_id = :tenant_id
                                      AND document_id = ANY(:documents))
                            """
                        ),
                        {"tenant_id": tenant_id, "documents": ids},
                    ).rowcount or 0
                    payloads = session.execute(
                        text(
                            "UPDATE document_versions SET payload = NULL"
                            " WHERE tenant_id = :tenant_id AND document_id = ANY(:documents)"
                            "   AND payload IS NOT NULL"
                        ),
                        {"tenant_id": tenant_id, "documents": ids},
                    ).rowcount or 0
                    record(
                        session,
                        tenant_id=tenant_id,
                        action=Action.KNOWLEDGE_DOCUMENT_PURGED,
                        entity_type="document",
                        detail={
                            "documents": len(ids),
                            "versions_payloads": payloads,
                            "chunks": chunk_rows,
                            "purge_days": SOFT_DELETE_PURGE_DAYS,
                        },
                    )
                    session.commit()
                    logger.info(
                        "document purge: %d document(s), %d payload(s), %d chunk_rows",
                        len(ids), payloads, chunk_rows,
                    )
                purged = len(ids)
        per_tenant[tenant_id] = purged
        purged_total += purged

    report = {"tenants": len(tenants), "purged": purged_total, "per_tenant": per_tenant}
    logger.info("document purge: %s", report)
    return report
