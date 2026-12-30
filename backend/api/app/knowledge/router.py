"""Knowledge admin API (ARCHITECTURE 17.3): upload, crawl, FAQ, list, preview,
publish.

Two rules shape this file:

* **Owner-scoped only.** Every route needs the authenticated tenant from the
  session cookie; the tenant is never read from the request body.
* **Preview reads the draft, the widget reads the published pointer.** Preview is
  how an owner checks a change *before* visitors can see it, so it must never be
  served from the live pointer.
"""

import uuid
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.audit.service import Action, record
from app.auth.dependencies import RequireAdmin, ScopedSession
from app.config import MAX_UPLOAD_BYTES
from app.conversation import controls
from app.ingestion.parsers import SUPPORTED_SUFFIXES
from app.ingestion.types import ContentMismatch, CorruptDocument, UnsupportedFormat
from app.ingestion.pipeline import ingest_bytes
from app.knowledge import service as knowledge
from app.retrieval import pipeline as retrieval
from app.retrieval import rerank
from app.retrieval.embedding import default_embedder
from app.retrieval.priority import source_weights
from app.security import url_guard
from app.security.client_ip import client_ip

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


class DocumentSummary(BaseModel):
    id: str
    title: str
    uri: str | None = None
    version_id: str | None = None
    version_no: int | None = None
    status: str | None = None
    error: str | None = None
    chunk_count: int = 0


class UploadResponse(BaseModel):
    document_id: str
    version_id: str
    chunks: int
    status: str


class FaqRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(min_length=1, max_length=8000)


class CrawlRequest(BaseModel):
    url: str = Field(pattern=r"^https?://")
    schedule: str = "weekly"


class PublishRequest(BaseModel):
    bot_id: str
    version_id: str


class RollbackRequest(BaseModel):
    bot_id: str
    # Accepted only to refuse it. A caller that names a version is asking the old
    # "serve this document alone" operation, which HALT-10 ruled must not exist; silently
    # ignoring the field would answer with a different effect than the one requested.
    version_id: str | None = None


class PreviewRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    version_ids: list[str] | None = None
    limit: int = Field(default=5, ge=1, le=20)
    # Preview may test a candidate floor before an owner changes the bot's.
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class PreviewHit(BaseModel):
    text: str
    score: float
    section: str | None = None
    document: str | None = None
    uri: str | None = None


class PreviewResponse(BaseModel):
    hits: list[PreviewHit]
    version_ids: list[str]
    # A preview is a diagnostic, so it reports *why* it came back empty rather
    # than leaving an owner to guess between "nothing relevant" and "nothing here".
    declined: bool = False
    reason: str | None = None
    best_score: float = 0.0
    threshold: float = 0.0
    reranked: bool = False


def _embedder():
    """Query embeddings come from the shared embedding service by default.

    The API image does not contain torch, so loading BGE-M3 in-process is not an
    option — and a second copy of a 3.2 GiB model would not fit anyway.
    """
    return default_embedder()


async def _read_upload(request: Request) -> bytes:
    payload = bytearray()
    async for chunk in request.stream():
        payload.extend(chunk)
        if len(payload) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail={"error": {"code": "file_too_large",
                                  "message": f"limit is {MAX_UPLOAD_BYTES} bytes"}},
            )
    payload = bytes(payload)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"code": "empty_body", "message": "request body is empty"}},
        )
    if len(payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={"error": {"code": "file_too_large",
                              "message": f"limit is {MAX_UPLOAD_BYTES} bytes"}},
        )
    return payload


def _parse_document(filename: str, payload: bytes):
    try:
        return ingest_bytes(filename, payload)
    except CorruptDocument as exc:
        # 422, not 415: the type is one we accept, the file is simply unreadable. Told
        # apart from "wrong type" because the owner's next action differs — re-export
        # the file, rather than re-export it as a different format.
        raise HTTPException(
            status_code=422,  # deprecated constant alias; the number is the contract
            detail={"error": {"code": "unreadable_document", "message": str(exc)}},
        ) from exc
    except ContentMismatch as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={"error": {"code": "content_mismatch",
                              "message": f"{exc}; supported: {', '.join(SUPPORTED_SUFFIXES)}"}},
        ) from exc
    except UnsupportedFormat as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={"error": {"code": "unsupported_format",
                              "message": f"{exc}; supported: {', '.join(SUPPORTED_SUFFIXES)}"}},
        ) from exc


@router.post("/uploads", response_model=UploadResponse, status_code=status.HTTP_201_CREATED)
async def upload(
    user: RequireAdmin,
    session: ScopedSession,
    request: Request,
    filename: str = Query(min_length=1, max_length=255),
) -> UploadResponse:
    """Upload raw file bytes with the name in ``?filename=``.

    ARCHITECTURE 17.3 describes a multipart upload. Multipart parsing in FastAPI
    needs ``python-multipart``, which is not an approved runtime dependency
    (G3), so this endpoint takes the body directly instead — the bytes are
    identical and no capability is lost. Streaming in chunks bounds memory: a
    client cannot make the API buffer an arbitrarily large body.
    """
    payload = await _read_upload(request)
    ingested = _parse_document(filename, payload)

    source_id = _source_id(session, user.tenant_id, "upload")
    document_id = knowledge.create_document(
        session, user.tenant_id, source_id=source_id,
        title=ingested.title or filename, uri=filename,
    )
    version_id = knowledge.create_version(
        session, user.tenant_id, document_id=document_id, content_hash=ingested.content_hash
    )
    session.execute(
        text("UPDATE document_versions SET filename = :f, payload = :p WHERE id = :v"),
        {"f": filename, "p": payload, "v": str(version_id)},
    )
    knowledge.set_version_status(session, version_id, "processing")
    session.commit()

    # Embedding happens in the worker (BGE-M3 is ~3 GB and ~0.3 chunks/s).
    from app.knowledge.queue import enqueue_ingestion

    enqueue_ingestion(user.tenant_id, version_id, filename)

    return UploadResponse(
        document_id=str(document_id),
        version_id=str(version_id),
        chunks=len(ingested.chunks),
        status="processing",
    )


@router.post("/faqs", response_model=UploadResponse, status_code=status.HTTP_201_CREATED)
def create_faq(user: RequireAdmin, session: ScopedSession, body: FaqRequest) -> UploadResponse:
    source_id = _source_id(session, user.tenant_id, "faq")
    document_id, version_id = knowledge.create_faq_version(
        session,
        user.tenant_id,
        source_id=source_id,
        question=body.question,
        answer=body.answer,
        embedder=_embedder(),
    )
    session.commit()
    return UploadResponse(
        document_id=str(document_id),
        version_id=str(version_id),
        chunks=1,
        status="ready",
    )


@router.post(
    "/documents/{document_id}/versions",
    response_model=UploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_version(
    document_id: str,
    user: RequireAdmin,
    session: ScopedSession,
    request: Request,
    filename: str = Query(min_length=1, max_length=255),
) -> UploadResponse:
    """Add version ``n+1`` on the SAME document (M10 ruling 2/3, PLAN §8.60).

    Same parse→chunk→embed pipeline as an upload and the same ``processing`` → ``ready``
    lifecycle, but the live set is untouched: a live document stays served by the
    version it was published with until an explicit Make live.
    """
    doc = _uuid(document_id, "document_id")
    if not knowledge.document_exists(session, user.tenant_id, doc):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "document_not_found", "message": "unknown document"}},
        )
    payload = await _read_upload(request)
    ingested = _parse_document(filename, payload)
    version_id = knowledge.create_version(
        session, user.tenant_id, document_id=doc, content_hash=ingested.content_hash
    )
    session.execute(
        text("UPDATE document_versions SET filename = :f, payload = :p WHERE id = :v"),
        {"f": filename, "p": payload, "v": str(version_id)},
    )
    knowledge.set_version_status(session, version_id, "processing")
    session.commit()

    from app.knowledge.queue import enqueue_ingestion

    enqueue_ingestion(user.tenant_id, version_id, filename)
    return UploadResponse(
        document_id=str(doc),
        version_id=str(version_id),
        chunks=len(ingested.chunks),
        status="processing",
    )


@router.get("/documents/{document_id}/versions")
def list_versions(
    document_id: str, user: RequireAdmin, session: ScopedSession
) -> list[dict[str, object]]:
    """Version history of one document: number, status, chunks, created, filename, live."""
    doc = _uuid(document_id, "document_id")
    if not knowledge.document_exists(session, user.tenant_id, doc):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "document_not_found", "message": "unknown document"}},
        )
    rows = knowledge.versions_for_document(session, user.tenant_id, doc)
    return [
        {
            "version_id": str(r["version_id"]),
            "version_no": r["version_no"],
            "status": r["status"],
            "chunk_count": int(r["chunk_count"] or 0),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "filename": r["filename"],
            "is_live": bool(r["is_live"]),
        }
        for r in rows
    ]


@router.get("/documents/{document_id}/download")
def download_version(
    document_id: str,
    user: RequireAdmin,
    session: ScopedSession,
    version_id: str | None = Query(default=None),
) -> Response:
    """The original uploaded bytes for a version (the newest when none is named)."""
    doc = _uuid(document_id, "document_id")
    if not knowledge.document_exists(session, user.tenant_id, doc):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "document_not_found", "message": "unknown document"}},
        )
    parsed_version = _uuid(version_id, "version_id") if version_id else None
    row = knowledge.version_for_download(session, user.tenant_id, doc, parsed_version)
    if row is None or row["payload"] is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "payload_not_found",
                              "message": "no original bytes stored for this version"}},
        )
    payload = row["payload"]
    if not isinstance(payload, bytes):
        payload = bytes(payload)
    name = row["filename"] or f"document-{doc}-v{row['version_no']}"
    safe = _safe_filename(name)
    return Response(
        content=payload,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{safe}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document(
    document_id: str,
    user: RequireAdmin,
    session: ScopedSession,
    request: Request,
) -> None:
    """Soft delete (M10 ruling 4): remove from live first, stamp ``deleted_at``.

    Allowed on live documents: each bot serving it gets a new set (live minus this
    document) and the pointer moves. A worker job hard-purges payload, chunks and
    embeddings at day 30.
    """
    doc = _uuid(document_id, "document_id")
    if not knowledge.document_exists(session, user.tenant_id, doc):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "document_not_found", "message": "unknown document"}},
        )
    removed = knowledge.remove_document_from_live(session, user.tenant_id, doc)
    knowledge.soft_delete_document(session, user.tenant_id, doc)
    record(
        session,
        tenant_id=user.tenant_id,
        action=Action.KNOWLEDGE_DOCUMENT_DELETED,
        entity_type="document",
        entity_id=doc,
        actor_user_id=user.user_id,
        detail={
            "deleted": True,
            "removed_sets": [
                {"bot_id": str(r["bot_id"]), "set_id": str(r["set_id"])}
                for r in removed
            ],
        },
        ip=client_ip(request),
    )
    session.commit()
    if removed:
        controls.cache().purge_tenant(user.tenant_id)


def _safe_filename(name: str) -> str:
    """Keep the filename as a header value: no quotes, newlines or slashes."""
    cleaned = "".join(ch for ch in name if ch.isprintable() and ch not in '"\\/')
    return cleaned.strip() or "download"


@router.post("/documents/{document_id}/remove")
def remove_document(
    document_id: str,
    user: RequireAdmin,
    session: ScopedSession,
    request: Request,
) -> dict[str, object]:
    """Remove this document from each bot's live set (ADMN-20, PLAN §8.60).

    A NEW knowledge set per serving bot, live minus this document, and the pointer
    moves in one UPDATE — existing sets are never edited. The document stays in the
    library and can be Make-live'd again. An empty live set is allowed (ruling 8).
    """
    doc = _uuid(document_id, "document_id")
    if not knowledge.document_exists(session, user.tenant_id, doc):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "document_not_found", "message": "unknown document"}},
        )
    removed = knowledge.remove_document_from_live(session, user.tenant_id, doc)
    if not removed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": {"code": "document_not_live",
                              "message": "this document is not in any bot's live set"}},
        )
    for row in removed:
        record(
            session,
            tenant_id=user.tenant_id,
            action=Action.KNOWLEDGE_DOCUMENT_REMOVED,
            entity_type="knowledge_set",
            entity_id=row["set_id"],
            actor_user_id=user.user_id,
            detail={
                "bot_id": str(row["bot_id"]),
                "document_id": str(doc),
                "set_id": str(row["set_id"]),
                "version_ids": [str(v) for v in row["version_ids"]],
                "previous_set_id": (
                    str(row["previous_set_id"]) if row["previous_set_id"] else None
                ),
            },
            ip=client_ip(request),
        )
    session.commit()
    controls.cache().purge_tenant(user.tenant_id)
    first = removed[0]
    return {
        "active_knowledge_set_id": str(first["set_id"]),
        "active_knowledge_version_ids": [str(v) for v in first["version_ids"]],
        "sets": [
            {
                "bot_id": str(r["bot_id"]),
                "set_id": str(r["set_id"]),
                "version_ids": [str(v) for v in r["version_ids"]],
                "previous_set_id": (
                    str(r["previous_set_id"]) if r["previous_set_id"] else None
                ),
            }
            for r in removed
        ],
    }


@router.post("/documents/{document_id}/versions/{version_id}/activate")
def activate_version(
    document_id: str,
    version_id: str,
    user: RequireAdmin,
    session: ScopedSession,
    request: Request,
) -> dict[str, object]:
    """Restore: pin an earlier version of this document in the live set (ADMN-20).

    Ruling 5: restore pins only and never re-adds a document to live. A new set per
    serving bot is the live members with THIS document's version pinned to the chosen
    one (explicit pin, not ``newest_version_per_document``); the pointer moves in one
    UPDATE and existing sets are never edited. The version must be ``ready`` (409) and
    the document must already be live (409 ``document_not_live``).
    """
    doc = _uuid(document_id, "document_id")
    version = _uuid(version_id, "version_id")
    if not knowledge.document_exists(session, user.tenant_id, doc):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "document_not_found", "message": "unknown document"}},
        )
    row = knowledge.version_belongs_to_document(session, user.tenant_id, doc, version)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "version_not_found",
                              "message": "unknown version for this document"}},
        )
    if row["status"] not in ("ready", "published"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": {"code": "version_not_ready",
                              "message": f"version is {row['status']}, not ready"}},
        )
    restored = knowledge.pin_version_in_live(
        session, user.tenant_id, document_id=doc, version_id=version
    )
    if not restored:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": {"code": "document_not_live",
                              "message": "restore pins a version; this document is "
                                         "not in any bot's live set"}},
        )
    for item in restored:
        record(
            session,
            tenant_id=user.tenant_id,
            action=Action.KNOWLEDGE_VERSION_ACTIVATED,
            entity_type="knowledge_set",
            entity_id=item["set_id"],
            actor_user_id=user.user_id,
            detail={
                "bot_id": str(item["bot_id"]),
                "document_id": str(doc),
                "version_id": str(version),
                "set_id": str(item["set_id"]),
                "version_ids": [str(v) for v in item["version_ids"]],
                "previous_set_id": (
                    str(item["previous_set_id"]) if item["previous_set_id"] else None
                ),
            },
            ip=client_ip(request),
        )
    session.commit()
    controls.cache().purge_tenant(user.tenant_id)
    first = restored[0]
    return {
        "active_knowledge_set_id": str(first["set_id"]),
        "active_knowledge_version_ids": [str(v) for v in first["version_ids"]],
        "sets": [
            {
                "bot_id": str(r["bot_id"]),
                "set_id": str(r["set_id"]),
                "version_ids": [str(v) for v in r["version_ids"]],
                "previous_set_id": (
                    str(r["previous_set_id"]) if r["previous_set_id"] else None
                ),
            }
            for r in restored
        ],
    }


@router.get("/sets")
def list_sets(user: RequireAdmin, session: ScopedSession) -> list[dict[str, object]]:
    """Publish history: every knowledge set of this tenant, newest first (ADMN-20)."""
    rows = knowledge.publish_history(session, user.tenant_id)
    return [
        {
            "id": str(r["id"]),
            "bot_id": str(r["bot_id"]),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "label": r["label"],
            "previous_set_id": str(r["previous_set_id"]) if r["previous_set_id"] else None,
            "is_active": r["is_active"],
            "member_count": r["member_count"],
            "version_ids": [str(v) for v in r["version_ids"]],
        }
        for r in rows
    ]


@router.post("/crawls", status_code=status.HTTP_202_ACCEPTED)
def create_crawl(user: RequireAdmin, session: ScopedSession, body: CrawlRequest) -> dict[str, str]:
    if body.schedule not in knowledge.CRAWL_SCHEDULES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": {
                    "code": "invalid_schedule",
                    "message": f"unsupported crawl schedule: {body.schedule}",
                }
            },
        )
    # Refuse a non-public target at submit, not only in the worker. The worker
    # still validates (defence in depth, H1), but a 202 would tell the admin
    # "Crawl started" for a URL that can never be fetched.
    try:
        url_guard.validate_url(body.url, allow_private=False, allowed_ports=None)
    except url_guard.URLRejected as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": {"code": "url_rejected", "message": str(exc)}},
        ) from exc
    try:
        source_id = knowledge.create_crawl_source(
            session, user.tenant_id, url=body.url, schedule=body.schedule
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": {"code": "invalid_schedule", "message": str(exc)}},
        ) from exc
    session.commit()

    from app.knowledge.queue import enqueue_crawl

    enqueue_crawl(user.tenant_id, source_id, body.url)
    return {"source_id": str(source_id), "status": "scheduled"}


@router.get("/documents", response_model=list[DocumentSummary])
def list_documents(user: RequireAdmin, session: ScopedSession) -> list[DocumentSummary]:
    rows = knowledge.list_documents(session, user.tenant_id)
    return [
        DocumentSummary(
            id=str(r["id"]),
            title=r["title"],
            uri=r["uri"],
            version_id=str(r["version_id"]) if r["version_id"] else None,
            version_no=r["version_no"],
            status=r["status"],
            error=r["error"],
            chunk_count=r["chunk_count"] or 0,
        )
        for r in rows
    ]


@router.post("/publish")
def publish(
    user: RequireAdmin, session: ScopedSession, body: PublishRequest, request: Request
) -> dict[str, object]:
    """Add a version to the bot's live set and swap the pointer (RAG-11).

    Additive by the HALT-07 ruling (PLAN §8.24 RULINGS): the published unit is a set,
    so publishing a second document must not make the first unreachable — that was the
    measured defect (§8.22: a live shipping question declined at 0.4367 against a 0.55
    floor while the content was indexed). The new set inherits the live members, adds
    the named version and keeps one version per document.
    """
    version_id = _uuid(body.version_id, "version_id")
    bot_id = _uuid(body.bot_id, "bot_id")

    if not _version_belongs(session, user.tenant_id, version_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "version_not_found", "message": "unknown version"}},
        )
    # Only a fully ingested version may go live: publishing a half-embedded
    # version would silently degrade answers.
    state = session.execute(
        text("SELECT status FROM document_versions WHERE id = :v"), {"v": str(version_id)}
    ).scalar()
    if state not in ("ready", "published"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": {"code": "version_not_ready",
                              "message": f"version is {state}, not ready"}},
        )

    if knowledge.active_bot_exists(session, user.tenant_id, bot_id) is False:
        # RLS already hides other tenants' bots; checking explicitly turns a
        # silent no-op UPDATE into a clear 404 instead of a false success.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "bot_not_found", "message": "unknown bot"}},
        )

    members = knowledge.resolve_publish_members(
        session, user.tenant_id, bot_id=bot_id, version_ids=[version_id]
    )
    # The edge rollback follows (ADMN-17). Read before the pointer moves, so it names
    # the set the bot was serving at the moment of this publish — not whatever a
    # concurrent publish left behind.
    was_serving = knowledge.active_set(session, user.tenant_id, bot_id)
    set_id = knowledge.create_set(
        session, user.tenant_id, bot_id=bot_id, version_ids=members,
        label="Published", previous_set_id=was_serving,
    )
    knowledge.point_at(session, user.tenant_id, bot_id=bot_id, set_id=set_id)
    # OPS-15. Set id, the versions it serves and the pointer it replaced; the document
    # text and the owner's filenames stay out of an append-only table.
    record(
        session,
        tenant_id=user.tenant_id,
        action=Action.KNOWLEDGE_PUBLISHED,
        entity_type="knowledge_set",
        entity_id=set_id,
        actor_user_id=user.user_id,
        detail={
            "bot_id": str(bot_id),
            "version_id": str(version_id),
            "version_ids": [str(v) for v in members],
            "previous_set_id": str(was_serving) if was_serving else None,
        },
        ip=client_ip(request),
    )
    session.commit()
    # CONV-15: a cached answer was produced from the *old* knowledge. Keeping it
    # would serve pre-publish answers for up to the TTL, which is exactly the
    # freshness bug the tenant just paid to fix.
    controls.cache().purge_tenant(user.tenant_id)
    return {
        "active_knowledge_set_id": str(set_id),
        "active_knowledge_version_ids": [str(v) for v in members],
    }


@router.post("/rollback")
def rollback(
    user: RequireAdmin,
    session: ScopedSession,
    body: RollbackRequest,
    request: Request,
) -> dict[str, object]:
    """Restore the whole set the bot served before the current one (ADMN-17).

    HALT-10's ruling (PLAN §8.47) redefined this endpoint: it used to take a
    ``version_id`` and serve **that document alone**, so an owner with five published
    documents lost four of them with a 200. The label and the effect disagreed, which
    is why ADMN-15 was halted rather than wired up.

    Now it follows the ``previous_set_id`` edge that publish records, and re-points the
    bot at that entire set — same single-column UPDATE as publish, so it is atomic by
    construction (§10.5). ``version_id`` is refused rather than ignored: a caller that
    names a version is asking for the old subset semantics, and answering with a
    different effect would be the defect this row removes, one layer up.
    """
    bot_id = _uuid(body.bot_id, "bot_id")
    if body.version_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": {
                    "code": "version_id_not_supported",
                    "message": "rollback restores the previously published set; it does "
                               "not take a version_id. Publish a document to serve it.",
                }
            },
        )

    if knowledge.active_bot_exists(session, user.tenant_id, bot_id) is False:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "bot_not_found", "message": "unknown bot"}},
        )

    try:
        set_id, members = knowledge.rollback_to_previous(
            session, user.tenant_id, bot_id=bot_id
        )
    except knowledge.RollbackRefused as exc:
        # 409, not 404: the bot exists and the request is well formed; the state is
        # what refuses it. The message names which state, because "nothing to restore"
        # and "nothing published at all" send the owner to different places.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": {"code": exc.code, "message": exc.message}},
        ) from exc

    # OPS-15. The set now served, not the one that was: a rollback writes no new set
    # row (ADMN-17's consequence 5), so the id here names history rather than naming a
    # row this request created. That is also why it must be recorded — nothing else in
    # the data says a pointer moved.
    record(
        session,
        tenant_id=user.tenant_id,
        action=Action.KNOWLEDGE_ROLLED_BACK,
        entity_type="knowledge_set",
        entity_id=set_id,
        actor_user_id=user.user_id,
        detail={"bot_id": str(bot_id), "version_ids": [str(v) for v in members]},
        ip=client_ip(request),
    )
    session.commit()
    controls.cache().purge_tenant(user.tenant_id)
    return {
        "active_knowledge_set_id": str(set_id),
        "active_knowledge_version_ids": [str(v) for v in members],
    }


@router.post("/preview", response_model=PreviewResponse)
def preview(
    user: RequireAdmin, session: ScopedSession, body: PreviewRequest, request: Request
) -> PreviewResponse:
    """Answer from the draft — never from the published pointer (ARCHITECTURE 17.3)."""
    if body.version_ids:
        version_ids = [_uuid(v, "version_id") for v in body.version_ids]
    else:
        # Default: every version of this tenant that finished ingesting, published
        # or not, which is exactly "the draft".
        version_ids = [
            row[0]
            for row in session.execute(
                text("SELECT id FROM document_versions WHERE tenant_id = :t AND status = 'ready'"),
                {"t": str(user.tenant_id)},
            )
        ]
    if not version_ids:
        # Recorded before the early return: a preview that found nothing to search is
        # still an owner action, and an access trail that only keeps the successes is
        # a trail with a hole exactly where someone was looking.
        _audit_preview(
            session, user=user, request=request, versions=0, hits=0, declined=True
        )
        return PreviewResponse(hits=[], version_ids=[], declined=True, reason="no_versions")

    vector = _embedder().embed([body.question])[0]
    # Priority weights and the rerank switch come from the same tenant config the live
    # path reads: a preview that ranked differently from production would be a
    # diagnostic that disagrees with the thing it diagnoses (RAG-12).
    tenant_settings = session.execute(
        text("SELECT settings FROM tenants WHERE id = :t"),
        {"t": str(user.tenant_id)},
    ).scalar()
    preview_retrieval = (tenant_settings or {}).get("retrieval") or {}
    config = retrieval.BotRetrievalConfig(
        rerank_enabled=bool(preview_retrieval.get("rerank", False)),
        confidence_threshold=(
            body.confidence_threshold
            if body.confidence_threshold is not None
            else retrieval.DEFAULT_CONFIDENCE_FLOOR
        ),
        candidates=max(body.limit, 20),
        source_weights=source_weights(tenant_settings),
        rerank_in=retrieval.clamp_window(
            preview_retrieval.get("rerank_in"), retrieval.DEFAULT_RERANK_IN
        ),
        rerank_out=retrieval.clamp_window(
            preview_retrieval.get("rerank_out"), retrieval.DEFAULT_RERANK_OUT
        ),
    )
    # The preview uses the same reranker factory the turn loop does, so a preview that
    # says "reranked: true" and a live turn serving the same corpus agree on order.
    preview_reranker = rerank.default_reranker(preview_retrieval)
    result = retrieval.retrieve(
        session, user.tenant_id, vector, body.question,
        version_ids=version_ids, config=config, reranker=preview_reranker,
    )
    citations = retrieval.citations(session, user.tenant_id, result.chunks)
    # OPS-15. A preview reads the *draft*, which visitors cannot see, so it is an access
    # event like OPS-11's debug view rather than a mutation — and it is recorded for the
    # same reason: nothing else says an owner looked at unpublished content. Counts and
    # the outcome only; the question and the hits are text, and this table is
    # append-only and never purged.
    _audit_preview(
        session,
        user=user,
        request=request,
        versions=len(version_ids),
        hits=len(result.chunks),
        declined=result.declined,
    )
    return PreviewResponse(
        hits=[
            PreviewHit(
                text=chunk.text,
                score=round(chunk.score, 4),
                section=chunk.metadata.get("section"),
                document=citation["document"],
                uri=citation["uri"],
            )
            for chunk, citation in zip(result.chunks, citations, strict=True)
        ],
        version_ids=[str(v) for v in version_ids],
        declined=result.declined,
        reason=result.reason,
        best_score=round(result.best_score, 4),
        threshold=result.threshold,
        reranked=result.reranked,
    )


def _audit_preview(session, *, user, request: Request, versions: int, hits: int,
                   declined: bool) -> None:
    """OPS-15's receipt for a preview, on both the empty and the answered path.

    ``tenant_session`` closes without committing, so a read-only route that returns
    without this would leave the receipt uncommitted and still answer 200.
    """
    record(
        session,
        tenant_id=user.tenant_id,
        action=Action.KNOWLEDGE_PREVIEWED,
        entity_type="document_version",
        actor_user_id=user.user_id,
        detail={"versions": versions, "hits": hits, "declined": declined},
        ip=client_ip(request),
    )
    session.commit()


def _source_id(session, tenant_id: uuid.UUID, source_type: str) -> uuid.UUID:
    existing = session.execute(
        text("SELECT id FROM knowledge_sources WHERE tenant_id = :t AND type = :ty LIMIT 1"),
        {"t": str(tenant_id), "ty": source_type},
    ).scalar()
    if existing:
        return existing
    return session.execute(
        text("INSERT INTO knowledge_sources (tenant_id, type) VALUES (:t, :ty) RETURNING id"),
        {"t": str(tenant_id), "ty": source_type},
    ).scalar_one()


def _uuid(value: str, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": {"code": "invalid_uuid", "message": f"{field} must be a UUID"}},
        ) from exc


def _version_belongs(session, tenant_id: uuid.UUID, version_id: uuid.UUID) -> bool:
    return (
        session.execute(
            text("SELECT 1 FROM document_versions WHERE id = :v AND tenant_id = :t"),
            {"v": str(version_id), "t": str(tenant_id)},
        ).scalar()
        is not None
    )
