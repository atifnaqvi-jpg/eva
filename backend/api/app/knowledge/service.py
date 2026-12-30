"""Knowledge ingestion, versioning, snapshot sets and preview (WP-06/WP-08/RAG-11).

Two models live here and they are deliberately not the same thing:

* every ingestion appends a ``document_versions`` row; chunks hang off that row, and
  nothing mutates a published version in place
* **a bot serves a knowledge set** — a snapshot naming several document versions at
  once (``knowledge_sets`` + ``knowledge_set_members``). HALT-07's OPTION 2 (PLAN
  §8.24 RULINGS) is the reason: with one ``active_knowledge_version_id`` publishing a
  second document silently made the first unreachable, so "publish" was not additive.

``bots.active_knowledge_set_id`` is the only served pointer, so a publish is still a
single-row UPDATE — atomic by construction (§10.5) — and rollback is the same swap
pointing at an earlier set. A set that is not the pointer is a draft, which is what
gives ADMN-05's preview its two-column meaning without a per-version status flag.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.ingestion.pipeline import IngestedDocument
from app.retrieval.embedding import EmbeddingProvider
from app.retrieval.store import VectorRecord


@dataclass(frozen=True)
class VersionInfo:
    version_id: UUID
    document_id: UUID
    version_no: int
    status: str
    chunk_count: int


def create_document(
    session: Session,
    tenant_id: UUID,
    *,
    source_id: UUID,
    title: str,
    uri: str | None = None,
) -> UUID:
    return session.execute(
        text(
            """
            INSERT INTO documents (tenant_id, source_id, title, uri)
            VALUES (:tenant_id, :source_id, :title, :uri)
            RETURNING id
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "source_id": str(source_id),
            "title": title,
            "uri": uri,
        },
    ).scalar_one()


def latest_version_no(session: Session, document_id: UUID) -> int:
    return (
        session.execute(
            text("SELECT coalesce(max(version_no), 0) FROM document_versions"
                 " WHERE document_id = :document_id"),
            {"document_id": str(document_id)},
        ).scalar()
        or 0
    )


def create_version(
    session: Session,
    tenant_id: UUID,
    *,
    document_id: UUID,
    content_hash: str,
    status: str = "pending",
) -> UUID:
    version_no = latest_version_no(session, document_id) + 1
    return session.execute(
        text(
            """
            INSERT INTO document_versions
                   (tenant_id, document_id, version_no, content_hash, status)
            VALUES (:tenant_id, :document_id, :version_no, :content_hash, :status)
            RETURNING id
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "document_id": str(document_id),
            "version_no": version_no,
            "content_hash": content_hash,
            "status": status,
        },
    ).scalar_one()


def set_version_status(
    session: Session, version_id: UUID, status: str, error: str | None = None
) -> None:
    session.execute(
        text("UPDATE document_versions SET status = :status, error = :error WHERE id = :id"),
        {"id": str(version_id), "status": status, "error": error},
    )


def store_chunks(
    session: Session,
    tenant_id: UUID,
    *,
    version_id: UUID,
    ingested: IngestedDocument,
    embedder: EmbeddingProvider,
) -> list[VectorRecord]:
    """Insert chunks and their vectors for a version; returns the records written."""
    texts = [chunk.text for chunk in ingested.chunks]
    vectors = embedder.embed(texts) if texts else []

    records: list[VectorRecord] = []
    for chunk, vector in zip(ingested.chunks, vectors, strict=True):
        row = session.execute(
            text(
                """
                INSERT INTO chunks
                       (tenant_id, document_version_id, ordinal, text, token_count,
                        metadata, embedding, embedding_model, embedding_dim)
                VALUES (:tenant_id, :version_id, :ordinal, :text, :token_count,
                        CAST(:metadata AS jsonb), CAST(:embedding AS vector),
                        :model, :dim)
                RETURNING id
                """
            ),
            {
                "tenant_id": str(tenant_id),
                "version_id": str(version_id),
                "ordinal": chunk.ordinal,
                "text": chunk.text,
                "token_count": chunk.token_count,
                "metadata": _json(chunk.metadata),
                "embedding": _pgvector(vector),
                "model": embedder.key,
                "dim": embedder.dimension,
            },
        ).scalar_one()
        records.append(
            VectorRecord(
                chunk_id=row,
                document_version_id=version_id,
                text=chunk.text,
                embedding=vector,
            )
        )
    return records


def create_set(
    session: Session,
    tenant_id: UUID,
    *,
    bot_id: UUID,
    version_ids: list[UUID],
    label: str | None = None,
    previous_set_id: UUID | None = None,
) -> UUID:
    """Store one snapshot naming ``version_ids``.

    ``previous_set_id`` records the set the bot served before this one (ADMN-17,
    HALT-10's ruling): rollback follows that edge instead of guessing from
    ``created_at``, which two publishes in the same second would tie.

    Membership rows carry ``tenant_id`` so the table is fail-closed under RLS like
    every other tenant table (§16.3).
    """
    set_id = session.execute(
        text(
            "INSERT INTO knowledge_sets (tenant_id, bot_id, label, previous_set_id)"
            " VALUES (:tenant_id, :bot_id, :label, :previous_set_id) RETURNING id"
        ),
        {
            "tenant_id": str(tenant_id),
            "bot_id": str(bot_id),
            "label": label,
            "previous_set_id": str(previous_set_id) if previous_set_id else None,
        },
    ).scalar_one()
    for version_id in dict.fromkeys(version_ids):
        session.execute(
            text(
                "INSERT INTO knowledge_set_members"
                "       (tenant_id, set_id, document_version_id)"
                " VALUES (:tenant_id, :set_id, :version_id)"
            ),
            {
                "tenant_id": str(tenant_id),
                "set_id": str(set_id),
                "version_id": str(version_id),
            },
        )
    return set_id


def point_at(session: Session, tenant_id: UUID, *, bot_id: UUID, set_id: UUID) -> UUID:
    """The one served pointer, moved in a single UPDATE.

    Concurrent publishes cannot interleave into a half-swapped state; the last writer
    wins, which is the intended semantics (§10.5).
    """
    session.execute(
        text(
            "UPDATE bots SET active_knowledge_set_id = :set_id"
            " WHERE id = :bot_id AND tenant_id = :tenant_id"
        ),
        {"set_id": str(set_id), "bot_id": str(bot_id), "tenant_id": str(tenant_id)},
    )
    return set_id


def publish(session: Session, tenant_id: UUID, *, bot_id: UUID, version_id: UUID) -> UUID:
    """Publish one version as a one-member set.

    Kept for callers that think in versions; the router resolves the additive case
    (publish alongside what is already live) before calling :func:`create_set`.
    """
    current = active_set(session, tenant_id, bot_id)
    set_id = create_set(
        session, tenant_id, bot_id=bot_id, version_ids=[version_id],
        label="Published version", previous_set_id=current,
    )
    return point_at(session, tenant_id, bot_id=bot_id, set_id=set_id)


class RollbackRefused(Exception):
    """A rollback that cannot be performed, with the reason the owner needs.

    Raised rather than returning ``None``: HALT-10's ruling says a rollback must
    "refuse with a clear error when no previous set exists", and a silent no-op
    would look identical to a restore in the response body.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def previous_set(
    session: Session, tenant_id: UUID, *, bot_id: UUID, set_id: UUID
) -> UUID | None:
    """The set this bot served before ``set_id``, from the edge publish recorded.

    Deliberately a join rather than two lookups: the edge is only followed when both
    the current set *and* the set it names belong to this tenant **and this bot**. A
    stray edge (the FK cannot express "same bot") is refused instead of followed, so a
    bad row cannot restore another bot's knowledge into this one.
    """
    return session.execute(
        text(
            """
            SELECT p.id
              FROM knowledge_sets s
              JOIN knowledge_sets p ON p.id = s.previous_set_id
             WHERE s.id = :set_id
               AND s.tenant_id = :tenant_id
               AND s.bot_id = :bot_id
               AND p.tenant_id = :tenant_id
               AND p.bot_id = :bot_id
            """
        ),
        {
            "set_id": str(set_id),
            "tenant_id": str(tenant_id),
            "bot_id": str(bot_id),
        },
    ).scalar()


def rollback_to_previous(
    session: Session, tenant_id: UUID, *, bot_id: UUID
) -> tuple[UUID, list[UUID]]:
    """Re-point the bot at the whole set it served before the current one.

    This is ADMN-17 / HALT-10's ruling (PLAN §8.47). The old implementation took a
    ``version_id`` and built a one-member set from it, so rolling back one document of
    five silently unpublished the other four with a 200 — a control whose name and
    effect disagreed (measured: 2 served → 1 served).

    Three refusals, each with its own code because the owner's next action differs:

    * ``nothing_published`` — no pointer at all, so there is no "current set" to go
      back from;
    * ``no_previous_set`` — a pointer whose set recorded no edge (the first publish, or
      a set created before ``0009``);
    * ``previous_set_empty`` — an edge to a set whose documents have since been deleted.
      Restoring it would leave the bot answering from nothing, which is the unpublish
      this row removes wearing the label of a restore.

    No new set row is created: the ruling's consequence 5 is "re-point the bot at an
    earlier published set", so history stays the record of *publishes*. A second
    rollback therefore walks one more set back, which is what "the previous set" means.
    """
    current = active_set(session, tenant_id, bot_id)
    if current is None:
        raise RollbackRefused(
            "nothing_published",
            "nothing is published for this bot, so there is no earlier set to restore",
        )

    previous = previous_set(session, tenant_id, bot_id=bot_id, set_id=current)
    if previous is None:
        raise RollbackRefused(
            "no_previous_set",
            "this bot's published set has no earlier set recorded, so there is nothing "
            "to restore",
        )

    members = set_members(session, tenant_id, previous)
    if not members:
        raise RollbackRefused(
            "previous_set_empty",
            "the earlier set holds no documents any more, so restoring it would leave "
            "the bot answering from nothing",
        )

    point_at(session, tenant_id, bot_id=bot_id, set_id=previous)
    return previous, members


def active_set(session: Session, tenant_id: UUID, bot_id: UUID) -> UUID | None:
    return session.execute(
        text("SELECT active_knowledge_set_id FROM bots"
             " WHERE id = :bot_id AND tenant_id = :tenant_id"),
        {"bot_id": str(bot_id), "tenant_id": str(tenant_id)},
    ).scalar()


def set_members(session: Session, tenant_id: UUID, set_id: UUID) -> list[UUID]:
    return [
        row[0]
        for row in session.execute(
            text(
                "SELECT document_version_id FROM knowledge_set_members"
                " WHERE set_id = :set_id AND tenant_id = :tenant_id"
                " ORDER BY document_version_id"
            ),
            {"set_id": str(set_id), "tenant_id": str(tenant_id)},
        )
    ]


def newest_version_per_document(
    session: Session, tenant_id: UUID, version_ids: list[UUID]
) -> list[UUID]:
    """Collapse versions to one per document, keeping the highest ``version_no``.

    A publish that merely unioned would serve the superseded and the superseding
    version of the same document side by side, so an owner editing a page could be
    answered from the text they just replaced. That is a correctness rule, not a
    tidy-up: the set is a snapshot of documents, and one document has one live text.
    """
    if not version_ids:
        return []
    rows = session.execute(
        text(
            """
            SELECT DISTINCT ON (v.document_id) v.id
              FROM document_versions v
             WHERE v.tenant_id = :tenant_id
               AND v.id = ANY(:versions)
             ORDER BY v.document_id, v.version_no DESC
            """
        ),
        {"tenant_id": str(tenant_id), "versions": [str(v) for v in version_ids]},
    )
    return [row[0] for row in rows]


def resolve_publish_members(
    session: Session, tenant_id: UUID, *, bot_id: UUID, version_ids: list[UUID]
) -> list[UUID]:
    """The members a publish produces, given the versions the caller named.

    The ruling's unit of publication is a set, so a publish of one document must not
    silently drop the documents already being served — that was the HALT-07 defect
    one layer down. Named versions are added to the live set and the result is
    collapsed per document.
    """
    current = active_set(session, tenant_id, bot_id)
    inherited = set_members(session, tenant_id, current) if current else []
    return newest_version_per_document(
        session, tenant_id, inherited + list(version_ids)
    )


def active_bot_exists(session: Session, tenant_id: UUID, bot_id: UUID) -> bool:
    return session.execute(
        text("SELECT 1 FROM bots WHERE id = :b AND tenant_id = :t"),
        {"b": str(bot_id), "t": str(tenant_id)},
    ).scalar() is not None


def active_version(session: Session, tenant_id: UUID, bot_id: UUID) -> UUID | None:
    """The single served version, or ``None`` when the live set holds several.

    A compatibility view over the set pointer (RAG-11): screens and callers that can
    only express "one document is live" get an answer, and a multi-document set gets
    ``None`` rather than an arbitrary member. Retrieval never uses this — it reads the
    whole set (:func:`app.retrieval.pipeline.active_version_ids`).
    """
    set_id = active_set(session, tenant_id, bot_id)
    if set_id is None:
        return None
    members = set_members(session, tenant_id, set_id)
    return members[0] if len(members) == 1 else None


def version_chunk_count(session: Session, version_id: UUID) -> int:
    return session.execute(
        text("SELECT count(*) FROM chunks WHERE document_version_id = :version_id"),
        {"version_id": str(version_id)},
    ).scalar() or 0


def _pgvector(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


def _json(value: dict[str, object]) -> str:
    import json

    return json.dumps(value)


# --- FAQ entries (KNOW-06) --------------------------------------------------


def existing_faq_document(session: Session, tenant_id: UUID, question: str) -> UUID | None:
    """The FAQ document whose question text is exactly ``question`` (M10 ruling 7).

    Matched on the chunk's ``section`` (the full question text) rather than the
    document title, which is truncated to 200 characters: two long questions sharing
    a 200-character prefix are different questions. Re-adding the same question
    versions that document rather than cloning it; a changed question is a new
    document. The most recent match wins when duplicates predate this rule, and a
    soft-deleted document is not a match.
    """
    return session.execute(
        text(
            """
            SELECT d.id
              FROM documents d
              JOIN knowledge_sources s ON s.id = d.source_id
              JOIN document_versions v ON v.document_id = d.id
              JOIN chunks c ON c.document_version_id = v.id
             WHERE d.tenant_id = :tenant_id
               AND d.deleted_at IS NULL
               AND s.type = 'faq'
               AND c.metadata->>'section' = :question
             GROUP BY d.id, d.created_at
             ORDER BY d.created_at DESC, d.id DESC
             LIMIT 1
            """
        ),
        {"tenant_id": str(tenant_id), "question": question.strip()},
    ).scalar()


def create_faq_version(
    session: Session,
    tenant_id: UUID,
    *,
    source_id: UUID,
    question: str,
    answer: str,
    embedder: EmbeddingProvider,
) -> tuple[UUID, UUID]:
    """Store a manual Q&A pair as a one-chunk version.

    ARCHITECTURE 10.2 wants one chunk per Q&A pair; representing the pair as its
    own document+version keeps that true without special-casing retrieval, and it
    means editing an FAQ creates a new version rather than mutating a published one.
    An exact repeat of an existing FAQ question versions that document (M10 ruling 7);
    a changed question creates a new one.
    """
    from app.ingestion.chunking import faq_chunks
    from app.ingestion.pipeline import IngestedDocument
    from app.ingestion.types import Block, BlockKind

    text = f"Q: {question.strip()}\nA: {answer.strip()}"
    pair = Block(kind=BlockKind.FAQ, text=text, section=(question.strip(),))
    ingested = IngestedDocument(
        title=question.strip(),
        content_hash=_content_hash(text),
        chunks=faq_chunks([pair]),
    )

    document_id = existing_faq_document(session, tenant_id, question)
    if document_id is None:
        document_id = create_document(
            session, tenant_id, source_id=source_id, title=question.strip()[:200]
        )
    version_id = create_version(
        session, tenant_id, document_id=document_id, content_hash=ingested.content_hash
    )
    store_chunks(
        session, tenant_id, version_id=version_id, ingested=ingested, embedder=embedder
    )
    set_version_status(session, version_id, "ready")
    return document_id, version_id


def _content_hash(text: str) -> str:
    from app.ingestion.clean import content_hash

    return content_hash(text)


# --- crawl (KNOW-05) -------------------------------------------------------


CRAWL_SCHEDULES = ("manual", "daily", "weekly", "monthly")


def create_crawl_source(
    session: Session, tenant_id: UUID, *, url: str, schedule: str = "weekly"
) -> UUID:
    if schedule not in CRAWL_SCHEDULES:
        raise ValueError(f"unsupported crawl schedule: {schedule}")
    import json

    return session.execute(
        text(
            """
            INSERT INTO knowledge_sources (tenant_id, type, config)
            VALUES (:tenant_id, 'crawl', CAST(:config AS jsonb))
            RETURNING id
            """
        ),
        {
            "tenant_id": str(tenant_id),
            "config": json.dumps({"url": url, "schedule": schedule}),
        },
    ).scalar_one()


def list_documents(session: Session, tenant_id: UUID) -> list[dict[str, object]]:
    """Documents with their latest version status, for the admin list endpoint."""
    rows = session.execute(
        text(
            """
            SELECT d.id, d.title, d.uri,
                   v.id AS version_id, v.version_no, v.status, v.error,
                   (SELECT count(*) FROM chunks c WHERE c.document_version_id = v.id)
                       AS chunk_count
              FROM documents d
              LEFT JOIN LATERAL (
                   SELECT id, version_no, status, error
                     FROM document_versions
                    WHERE document_id = d.id
                    ORDER BY version_no DESC
                    LIMIT 1
              ) v ON true
             WHERE d.tenant_id = :tenant_id
               AND d.deleted_at IS NULL
             ORDER BY d.created_at DESC
            """
        ),
        {"tenant_id": str(tenant_id)},
    ).mappings()
    return [dict(r) for r in rows]


# --- document lifecycle (KNOW-11 / M10) ------------------------------------

# The soft-delete window from the operator's ruling (PLAN §8.60): a deleted document's
# payload, chunks and embeddings are hard-purged 30 days after deletion.
SOFT_DELETE_PURGE_DAYS = 30


def document_exists(session: Session, tenant_id: UUID, document_id: UUID) -> bool:
    """Whether the document exists in this tenant and has not been soft-deleted."""
    return session.execute(
        text(
            "SELECT 1 FROM documents"
            " WHERE id = :id AND tenant_id = :tenant_id AND deleted_at IS NULL"
        ),
        {"id": str(document_id), "tenant_id": str(tenant_id)},
    ).scalar() is not None


def document_version_ids(
    session: Session, tenant_id: UUID, document_id: UUID
) -> list[UUID]:
    return [
        row[0]
        for row in session.execute(
            text(
                "SELECT id FROM document_versions"
                " WHERE document_id = :document_id AND tenant_id = :tenant_id"
            ),
            {"document_id": str(document_id), "tenant_id": str(tenant_id)},
        )
    ]


def versions_for_document(
    session: Session, tenant_id: UUID, document_id: UUID
) -> list[dict[str, object]]:
    """Every version of one document, newest first, with live-set membership."""
    rows = session.execute(
        text(
            """
            SELECT v.id AS version_id, v.version_no, v.status, v.created_at,
                   v.filename,
                   (SELECT count(*) FROM chunks c WHERE c.document_version_id = v.id)
                       AS chunk_count,
                   EXISTS (
                       SELECT 1
                         FROM bots b
                         JOIN knowledge_set_members m
                           ON m.set_id = b.active_knowledge_set_id
                        WHERE b.tenant_id = :tenant_id
                          AND m.tenant_id = :tenant_id
                          AND m.document_version_id = v.id
                   ) AS is_live
              FROM document_versions v
             WHERE v.tenant_id = :tenant_id
               AND v.document_id = :document_id
             ORDER BY v.version_no DESC
            """
        ),
        {"tenant_id": str(tenant_id), "document_id": str(document_id)},
    ).mappings()
    return [dict(r) for r in rows]


def version_for_download(
    session: Session,
    tenant_id: UUID,
    document_id: UUID,
    version_id: UUID | None,
) -> dict[str, object] | None:
    """The version's payload and filename (the latest version when none is named)."""
    if version_id is None:
        sql = (
            "SELECT v.id AS version_id, v.payload, v.filename, v.version_no"
            "  FROM document_versions v"
            " WHERE v.tenant_id = :tenant_id AND v.document_id = :document_id"
            " ORDER BY v.version_no DESC LIMIT 1"
        )
        params = {"tenant_id": str(tenant_id), "document_id": str(document_id)}
    else:
        sql = (
            "SELECT v.id AS version_id, v.payload, v.filename, v.version_no"
            "  FROM document_versions v"
            " WHERE v.tenant_id = :tenant_id AND v.document_id = :document_id"
            "   AND v.id = :version_id"
        )
        params = {
            "tenant_id": str(tenant_id),
            "document_id": str(document_id),
            "version_id": str(version_id),
        }
    row = session.execute(text(sql), params).mappings().first()
    return dict(row) if row else None


def bots_serving_document(
    session: Session, tenant_id: UUID, document_id: UUID
) -> list[UUID]:
    """Bots whose live set currently contains a version of this document."""
    return [
        row[0]
        for row in session.execute(
            text(
                """
                SELECT DISTINCT b.id
                  FROM bots b
                  JOIN knowledge_set_members m
                    ON m.set_id = b.active_knowledge_set_id
                  JOIN document_versions v ON v.id = m.document_version_id
                 WHERE b.tenant_id = :tenant_id
                   AND m.tenant_id = :tenant_id
                   AND v.tenant_id = :tenant_id
                   AND v.document_id = :document_id
                """
            ),
            {"tenant_id": str(tenant_id), "document_id": str(document_id)},
        )
    ]


def soft_delete_document(session: Session, tenant_id: UUID, document_id: UUID) -> bool:
    """Stamp ``deleted_at``; false when the document is unknown or already deleted."""
    row = session.execute(
        text(
            "UPDATE documents SET deleted_at = now()"
            " WHERE id = :id AND tenant_id = :tenant_id AND deleted_at IS NULL"
            " RETURNING id"
        ),
        {"id": str(document_id), "tenant_id": str(tenant_id)},
    ).first()
    return row is not None


def remove_document_from_live(
    session: Session, tenant_id: UUID, document_id: UUID
) -> list[dict[str, object]]:
    """For each bot serving this document, create a new set = live minus this document.

    Every live-set mutation creates a NEW knowledge set and moves the pointer in one
    UPDATE (PLAN §8.60 invariants); existing sets are never edited. The result may be
    empty, which the ruling allows (ruling 8: an empty live set is allowed).
    """
    doc_versions = set(document_version_ids(session, tenant_id, document_id))
    results: list[dict[str, object]] = []
    for bot_id in bots_serving_document(session, tenant_id, document_id):
        previous = active_set(session, tenant_id, bot_id)
        live = set_members(session, tenant_id, previous) if previous else []
        kept = [v for v in live if v not in doc_versions]
        set_id = create_set(
            session,
            tenant_id,
            bot_id=bot_id,
            version_ids=kept,
            label="Document removed",
            previous_set_id=previous,
        )
        point_at(session, tenant_id, bot_id=bot_id, set_id=set_id)
        results.append(
            {
                "bot_id": bot_id,
                "set_id": set_id,
                "version_ids": kept,
                "previous_set_id": previous,
            }
        )
    return results


def version_belongs_to_document(
    session: Session, tenant_id: UUID, document_id: UUID, version_id: UUID
) -> dict[str, object] | None:
    """The version row when it is this document's, else ``None`` (ADMN-20)."""
    row = session.execute(
        text(
            "SELECT id, status FROM document_versions"
            " WHERE id = :version_id AND document_id = :document_id"
            "   AND tenant_id = :tenant_id"
        ),
        {
            "version_id": str(version_id),
            "document_id": str(document_id),
            "tenant_id": str(tenant_id),
        },
    ).mappings().first()
    return dict(row) if row else None


def pin_version_in_live(
    session: Session,
    tenant_id: UUID,
    *,
    document_id: UUID,
    version_id: UUID,
) -> list[dict[str, object]]:
    """Pin this document's chosen version in each live set that serves it (ADMN-20).

    Ruling 5: a restore pins only and never re-adds a document to live, so the
    document must already be a member of at least one bot's live set — otherwise
    this returns an empty list and the route refuses. Every live-set mutation
    creates a NEW knowledge set and moves the pointer in one UPDATE (§8.60);
    the explicit pin replaces ``newest_version_per_document`` because the owner
    named the version, and one document has one member in the resulting set.
    """
    doc_versions = set(document_version_ids(session, tenant_id, document_id))
    results: list[dict[str, object]] = []
    for bot_id in bots_serving_document(session, tenant_id, document_id):
        previous = active_set(session, tenant_id, bot_id)
        live = set_members(session, tenant_id, previous) if previous else []
        kept = [v for v in live if v not in doc_versions]
        members = kept + [version_id]
        set_id = create_set(
            session,
            tenant_id,
            bot_id=bot_id,
            version_ids=members,
            label="Version restored",
            previous_set_id=previous,
        )
        point_at(session, tenant_id, bot_id=bot_id, set_id=set_id)
        results.append(
            {
                "bot_id": bot_id,
                "set_id": set_id,
                "version_ids": members,
                "previous_set_id": previous,
            }
        )
    return results


def publish_history(session: Session, tenant_id: UUID) -> list[dict[str, object]]:
    """Publish history: every knowledge set of this tenant, newest first (ADMN-20).

    Includes the set the bot is serving now (``is_active``) and the edge rollback
    follows, so the History panel can label a set without a second query per row.
    """
    sets = session.execute(
        text(
            """
            SELECT s.id, s.bot_id, s.created_at, s.label, s.previous_set_id,
                   (b.active_knowledge_set_id = s.id) AS is_active,
                   ARRAY(
                       SELECT m.document_version_id
                         FROM knowledge_set_members m
                        WHERE m.set_id = s.id AND m.tenant_id = s.tenant_id
                        ORDER BY m.document_version_id
                   ) AS version_ids
              FROM knowledge_sets s
              LEFT JOIN bots b ON b.id = s.bot_id AND b.tenant_id = s.tenant_id
             WHERE s.tenant_id = :tenant_id
             ORDER BY s.created_at DESC, s.id DESC
            """
        ),
        {"tenant_id": str(tenant_id)},
    ).mappings()
    return [
        {
            "id": r["id"],
            "bot_id": r["bot_id"],
            "created_at": r["created_at"],
            "label": r["label"],
            "previous_set_id": r["previous_set_id"],
            "is_active": bool(r["is_active"]),
            "version_ids": list(r["version_ids"] or []),
            "member_count": len(r["version_ids"] or []),
        }
        for r in sets
    ]


def upsert_document(
    session: Session, tenant_id: UUID, *, source_id: UUID, title: str, uri: str
) -> UUID:
    """Reuse the document for ``uri`` so a recrawl versions it instead of cloning it."""
    existing = session.execute(
        text(
            "SELECT id FROM documents WHERE tenant_id = :t AND uri = :u LIMIT 1"
        ),
        {"t": str(tenant_id), "u": uri},
    ).scalar()
    if existing:
        session.execute(
            text("UPDATE documents SET title = :title WHERE id = :id"),
            {"title": title, "id": str(existing)},
        )
        return existing
    return create_document(session, tenant_id, source_id=source_id, title=title, uri=uri)


def version_chunk_count(session: Session, version_id: UUID) -> int:
    return session.execute(
        text("SELECT count(*) FROM chunks WHERE document_version_id = :v"),
        {"v": str(version_id)},
    ).scalar_one()
