"""KNOW-11: document lifecycle — versions, history, download, soft delete, FAQ versioning.

The operator rulings are in PLAN §8.60 (2026-12-30):

* uploading a new version targets the SAME document and leaves the live set untouched;
* a soft delete stamps ``deleted_at``, removes the document from live first, and a
  worker job hard-purges payload, chunks and embeddings 30 days later;
* an FAQ re-added with the exact same question text versions that document, while a
  changed question is a new document;
* a version history exposes ``version_no, status, chunk_count, created_at, filename,
  is_live`` and the original bytes can be downloaded as an attachment.
"""

import asyncio
import os
import uuid

os.environ.setdefault("ARGON2_MEMORY_KIB", "32")
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import importlib

import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import _admin_dsn


@pytest.fixture(scope="module")
def client(migrated_db: str) -> TestClient:
    from conftest import APP_PASSWORD, APP_USER, PG_HOST, PG_PORT

    os.environ["APP_DATABASE_URL"] = (
        f"postgresql+psycopg://{APP_USER}:{APP_PASSWORD}@{PG_HOST}:{PG_PORT}/{migrated_db}"
    )
    from app import config

    importlib.reload(config)
    from app.db import session as db_session

    importlib.reload(db_session)
    from app.security import passwords

    importlib.reload(passwords)
    from app.auth import dependencies, service

    importlib.reload(service)
    importlib.reload(dependencies)
    from app.retrieval import embedding

    importlib.reload(embedding)
    from app.db import vector_store

    importlib.reload(vector_store)
    from app.knowledge import service as knowledge_service

    importlib.reload(knowledge_service)
    from app.knowledge import router as knowledge_router

    importlib.reload(knowledge_router)
    from app import main as main_module

    importlib.reload(main_module)

    with TestClient(main_module.app, base_url="https://testserver") as test_client:
        yield test_client

    with psycopg.connect(_admin_dsn(migrated_db), autocommit=True) as conn:
        conn.execute("ALTER TABLE audit_logs DISABLE TRIGGER USER")
        conn.execute(
            "DELETE FROM audit_logs WHERE tenant_id IN"
            " (SELECT tenant_id FROM users WHERE email LIKE %s)",
            ("know11-%@example.test",),
        )
        conn.execute("ALTER TABLE audit_logs ENABLE TRIGGER USER")
        conn.execute(
            "DELETE FROM tenants WHERE id IN"
            " (SELECT tenant_id FROM users WHERE email LIKE %s)",
            ("know11-%@example.test",),
        )


@pytest.fixture
def session(client: TestClient, migrated_db: str) -> dict:
    email = f"know11-{uuid.uuid4().hex[:10]}@example.test"
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "correct-horse-battery", "tenant_name": "K11"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    client.cookies.clear()
    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "correct-horse-battery"},
    )
    token = [
        header.split("eva_session=", 1)[1].split(";", 1)[0]
        for header in login.headers.get_list("set-cookie")
        if header.startswith("eva_session=")
    ][0]
    client.cookies.set("eva_session", token)
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        bot_id = str(
            conn.execute(
                "SELECT id FROM bots WHERE tenant_id = %s", (body["tenant_id"],)
            ).fetchone()[0]
        )
    return {**body, "bot_id": bot_id, "client": client, "db": migrated_db}


@pytest.fixture(autouse=True)
def stub_embedding_and_queue(monkeypatch):
    from app.knowledge import queue as queue_module
    from app.retrieval.embedding import HashingEmbedder

    embedder = HashingEmbedder(dimension=1024)
    monkeypatch.setattr("app.knowledge.router._embedder", lambda: embedder, raising=False)
    monkeypatch.setattr(queue_module, "enqueue_ingestion", lambda *a, **k: None)
    monkeypatch.setattr(queue_module, "enqueue_crawl", lambda *a, **k: None)


def _upload(client, filename: str, body: bytes) -> dict:
    response = client.post(
        f"/api/v1/knowledge/uploads?filename={filename}", content=body
    )
    assert response.status_code == 201, response.text
    return response.json()


def _finish(migrated_db: str, version_id: str) -> None:
    """Mark the version ready the way the ingest job would."""
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "UPDATE document_versions SET status = 'ready' WHERE id = %s", (version_id,)
        )
        conn.commit()


# --- POST /documents/{id}/versions: new version on the SAME document --------


def test_upload_version_adds_version_no_n_plus_1_on_the_same_document(session, migrated_db):
    uploaded = _upload(session["client"], "policy.md", b"# Policy\n\nFirst version.")
    doc_id = uploaded["document_id"]

    response = session["client"].post(
        f"/api/v1/knowledge/documents/{doc_id}/versions?filename=policy-v2.md",
        content=b"# Policy\n\nSecond version with more detail.",
    )
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["document_id"] == doc_id, "a new version must not create a new document"
    assert body["version_id"] != uploaded["version_id"]

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        rows = conn.execute(
            "SELECT id, version_no, filename, filename IS NOT NULL, payload IS NOT NULL"
            "  FROM document_versions WHERE document_id = %s ORDER BY version_no",
            (doc_id,),
        ).fetchall()
    assert [r[1] for r in rows] == [1, 2]
    assert rows[1][0] == uuid.UUID(body["version_id"])
    assert rows[1][2] == "policy-v2.md"
    assert rows[1][3] is True
    assert rows[1][4] is True


def test_upload_version_keeps_the_live_set_untouched(session, migrated_db):
    """Ruling 2: a new version lands ready but never enters live on its own."""
    uploaded = _upload(session["client"], "guide.md", b"# Guide\n\nVersion one.")
    doc_id = uploaded["document_id"]
    _finish(session["db"], uploaded["version_id"])

    publish = session["client"].post(
        "/api/v1/knowledge/publish",
        json={"bot_id": session["bot_id"], "version_id": uploaded["version_id"]},
    )
    assert publish.status_code == 200, publish.text
    live_before = publish.json()["active_knowledge_set_id"]

    new_version = session["client"].post(
        f"/api/v1/knowledge/documents/{doc_id}/versions?filename=guide-v2.md",
        content=b"# Guide\n\nVersion two.",
    )
    assert new_version.status_code == 201, new_version.text

    bot = session["client"].get(f"/api/v1/bots/{session['bot_id']}")
    assert bot.status_code == 200
    assert bot.json()["active_knowledge_set_id"] == live_before
    assert bot.json()["active_knowledge_version_ids"] == [uploaded["version_id"]]


def test_upload_version_refuses_an_unknown_document(session):
    response = session["client"].post(
        f"/api/v1/knowledge/documents/{uuid.uuid4()}/versions?filename=x.md",
        content=b"# X\n\nbody",
    )
    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "document_not_found"


# --- GET /documents/{id}/versions: version history ---------------------------


def test_version_history_lists_every_version_with_live_flag(session, migrated_db):
    first = _upload(session["client"], "handbook.md", b"# Handbook\n\nv1 content")
    doc_id = first["document_id"]
    _finish(session["db"], first["version_id"])
    session["client"].post(
        "/api/v1/knowledge/publish",
        json={"bot_id": session["bot_id"], "version_id": first["version_id"]},
    )
    second = session["client"].post(
        f"/api/v1/knowledge/documents/{doc_id}/versions?filename=handbook-v2.md",
        content=b"# Handbook\n\nv2 content",
    ).json()
    _finish(session["db"], second["version_id"])

    history = session["client"].get(f"/api/v1/knowledge/documents/{doc_id}/versions")
    assert history.status_code == 200, history.text
    rows = history.json()

    assert [r["version_no"] for r in rows] == [2, 1], "newest first"
    by_no = {r["version_no"]: r for r in rows}
    assert by_no[1]["version_id"] == first["version_id"]
    assert by_no[1]["is_live"] is True
    assert by_no[2]["is_live"] is False
    assert by_no[1]["status"] == "ready"
    assert by_no[2]["status"] == "ready"
    assert by_no[1]["filename"] == "handbook.md"
    assert by_no[2]["filename"] == "handbook-v2.md"
    assert by_no[1]["created_at"]
    assert "chunk_count" in by_no[1]


# --- GET /documents/{id}/download --------------------------------------------


def test_download_returns_the_original_bytes_as_an_attachment(session, migrated_db):
    payload = b"# Warranty\n\nOriginal bytes \x00\x01\x02 preserved exactly."
    first = _upload(session["client"], "warranty.md", payload)
    doc_id = first["document_id"]

    second = session["client"].post(
        f"/api/v1/knowledge/documents/{doc_id}/versions?filename=warranty-v2.md",
        content=b"# Warranty\n\nChanged bytes.",
    ).json()

    latest = session["client"].get(f"/api/v1/knowledge/documents/{doc_id}/download")
    assert latest.status_code == 200, latest.text
    assert latest.content == b"# Warranty\n\nChanged bytes."
    assert latest.headers["content-disposition"].startswith('attachment; filename="warranty-v2.md"')
    assert latest.headers["x-content-type-options"] == "nosniff"

    old = session["client"].get(
        f"/api/v1/knowledge/documents/{doc_id}/download",
        params={"version_id": first["version_id"]},
    )
    assert old.status_code == 200, old.text
    assert old.content == payload
    assert old.headers["content-disposition"].startswith('attachment; filename="warranty.md"')
    assert old.headers["x-content-type-options"] == "nosniff"
    assert second["version_id"] != first["version_id"]


def test_download_answers_404_when_a_version_has_no_stored_bytes(session):
    faq = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "Do you ship?", "answer": "Yes."},
    )
    assert faq.status_code == 201, faq.text
    doc_id = faq.json()["document_id"]

    response = session["client"].get(f"/api/v1/knowledge/documents/{doc_id}/download")
    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "payload_not_found"


# --- DELETE /documents/{id}: soft delete + removal from live -----------------


def test_delete_stamps_deleted_at_and_hides_the_document_from_the_library(
    session, migrated_db
):
    uploaded = _upload(session["client"], "old.md", b"# Old\n\ncontent")
    doc_id = uploaded["document_id"]

    response = session["client"].delete(f"/api/v1/knowledge/documents/{doc_id}")
    assert response.status_code == 204, response.text

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        deleted_at = conn.execute(
            "SELECT deleted_at FROM documents WHERE id = %s", (doc_id,)
        ).fetchone()[0]
        assert deleted_at is not None

    listed = session["client"].get("/api/v1/knowledge/documents")
    assert listed.status_code == 200
    assert doc_id not in [d["id"] for d in listed.json()]


def test_delete_removes_a_live_document_from_the_live_set_first(session):
    uploaded = _upload(session["client"], "live.md", b"# Live\n\nserved content")
    doc_id = uploaded["document_id"]
    _finish(session["db"], uploaded["version_id"])
    publish = session["client"].post(
        "/api/v1/knowledge/publish",
        json={"bot_id": session["bot_id"], "version_id": uploaded["version_id"]},
    )
    assert publish.status_code == 200
    previous_set = publish.json()["active_knowledge_set_id"]

    deleted = session["client"].delete(f"/api/v1/knowledge/documents/{doc_id}")
    assert deleted.status_code == 204, deleted.text

    bot = session["client"].get(f"/api/v1/bots/{session['bot_id']}").json()
    assert bot["active_knowledge_version_ids"] == []
    assert bot["active_knowledge_set_id"] != previous_set
    # The new set was recorded as following the one it replaced.
    assert bot["previous_knowledge_set_id"] == previous_set


def test_deleting_a_document_not_in_live_does_not_rewrite_the_live_set(session):
    live = _upload(session["client"], "served.md", b"# Served\n\nlive content")
    _finish(session["db"], live["version_id"])
    publish = session["client"].post(
        "/api/v1/knowledge/publish",
        json={"bot_id": session["bot_id"], "version_id": live["version_id"]},
    ).json()

    draft = _upload(session["client"], "draft.md", b"# Draft\n\nnever published")
    deleted = session["client"].delete(
        f"/api/v1/knowledge/documents/{draft['document_id']}"
    )
    assert deleted.status_code == 204

    bot = session["client"].get(f"/api/v1/bots/{session['bot_id']}").json()
    assert bot["active_knowledge_set_id"] == publish["active_knowledge_set_id"]
    assert bot["active_knowledge_version_ids"] == [live["version_id"]]


def test_delete_is_audited_without_quoting_the_document(session, migrated_db):
    uploaded = _upload(
        session["client"], "secret-filename.md", b"# Secret\n\ncanary document content"
    )
    doc_id = uploaded["document_id"]

    assert session["client"].delete(f"/api/v1/knowledge/documents/{doc_id}").status_code == 204

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        rows = conn.execute(
            "SELECT entity_id, detail::text FROM audit_logs"
            " WHERE tenant_id = %s AND action = 'knowledge.document_deleted'",
            (session["tenant_id"],),
        ).fetchall()
    assert len(rows) == 1
    assert str(rows[0][0]) == doc_id
    assert "secret-filename.md" not in rows[0][1]
    assert "canary document content" not in rows[0][1]


def test_delete_refuses_an_unknown_document_and_a_foreign_one(session):
    assert session["client"].delete(
        f"/api/v1/knowledge/documents/{uuid.uuid4()}"
    ).status_code == 404

    other_email = f"know11-{uuid.uuid4().hex[:10]}@example.test"
    session["client"].post(
        "/api/v1/auth/register",
        json={"email": other_email, "password": "correct-horse-battery", "tenant_name": "B"},
    )
    session["client"].cookies.clear()
    login = session["client"].post(
        "/api/v1/auth/login",
        json={"email": other_email, "password": "correct-horse-battery"},
    )
    token = [
        header.split("eva_session=", 1)[1].split(";", 1)[0]
        for header in login.headers.get_list("set-cookie")
        if header.startswith("eva_session=")
    ][0]
    session["client"].cookies.set("eva_session", token)
    foreign = _upload(session["client"], "foreign.md", b"# Foreign\n\nbody")

    # Back to the first tenant.
    session["client"].cookies.clear()
    login = session["client"].post(
        "/api/v1/auth/login",
        json={"email": session["email"], "password": "correct-horse-battery"},
    )
    token = [
        header.split("eva_session=", 1)[1].split(";", 1)[0]
        for header in login.headers.get_list("set-cookie")
        if header.startswith("eva_session=")
    ][0]
    session["client"].cookies.set("eva_session", token)

    response = session["client"].delete(
        f"/api/v1/knowledge/documents/{foreign['document_id']}"
    )
    assert response.status_code == 404


# --- FAQ versioning by exact question text (ruling 7) -----------------------


def test_the_same_faq_question_versions_the_existing_document(session):
    first = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "How do refunds work?", "answer": "Five business days."},
    )
    assert first.status_code == 201, first.text

    second = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "How do refunds work?", "answer": "Three business days."},
    )
    assert second.status_code == 201, second.text

    assert second.json()["document_id"] == first.json()["document_id"]
    assert second.json()["version_id"] != first.json()["version_id"]

    history = session["client"].get(
        f"/api/v1/knowledge/documents/{first.json()['document_id']}/versions"
    ).json()
    assert [r["version_no"] for r in history] == [2, 1]


def test_a_changed_faq_question_is_a_new_document(session):
    first = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "Do you ship abroad?", "answer": "Yes."},
    )
    changed = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "Do you ship abroad at weekends?", "answer": "Yes."},
    )
    assert changed.status_code == 201
    assert changed.json()["document_id"] != first.json()["document_id"]


def test_an_exact_question_match_ignores_a_soft_deleted_document(session):
    first = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "Can I cancel?", "answer": "Before dispatch."},
    ).json()
    assert session["client"].delete(
        f"/api/v1/knowledge/documents/{first['document_id']}"
    ).status_code == 204

    re_added = session["client"].post(
        "/api/v1/knowledge/faqs",
        json={"question": "Can I cancel?", "answer": "Before dispatch."},
    )
    assert re_added.status_code == 201
    assert re_added.json()["document_id"] != first["document_id"]


# --- worker: 30-day hard purge ------------------------------------------------


@pytest.fixture
def worker_sessions(migrated_db: str, monkeypatch):
    import app.db.session as db_session
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL
    from conftest import APP_PASSWORD, APP_USER, PG_HOST, PG_PORT

    url = URL.create(
        "postgresql+psycopg", username=APP_USER, password=APP_PASSWORD,
        host=PG_HOST, port=PG_PORT, database=migrated_db,
    ).render_as_string(hide_password=False)
    engine = create_engine(url)
    monkeypatch.setattr(db_session, "SessionLocal", db_session.make_session_factory(engine))
    yield migrated_db
    engine.dispose()


def _seed_deleted_document(migrated_db: str, tenant_id, age_days: int):
    from app.knowledge import service as knowledge
    from app.retrieval.embedding import HashingEmbedder
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import URL
    from conftest import APP_PASSWORD, APP_USER, PG_HOST, PG_PORT

    url = URL.create(
        "postgresql+psycopg", username=APP_USER, password=APP_PASSWORD,
        host=PG_HOST, port=PG_PORT, database=migrated_db,
    ).render_as_string(hide_password=False)
    from app.config import TENANT_SETTING
    from app.db.session import make_session_factory

    engine = create_engine(url)
    session = make_session_factory(engine)()
    session.info[TENANT_SETTING] = str(tenant_id)
    try:
        with psycopg.connect(_admin_dsn(migrated_db)) as conn:
            source_id = conn.execute(
                "SELECT id FROM knowledge_sources WHERE tenant_id = %s LIMIT 1",
                (tenant_id,),
            ).fetchone()[0]
        doc_id = knowledge.create_document(
            session, tenant_id, source_id=source_id, title="deleted doc", uri="deleted.md"
        )
        version_id = knowledge.create_version(
            session, tenant_id, document_id=doc_id, content_hash="x" * 64
        )
        from app.ingestion.pipeline import IngestedDocument
        from app.ingestion.types import Chunk

        ingested = IngestedDocument(
            title="deleted doc",
            content_hash="x" * 64,
            chunks=[Chunk(ordinal=0, text="body text", token_count=2, metadata={})],
        )
        knowledge.store_chunks(
            session, tenant_id, version_id=version_id, ingested=ingested,
            embedder=HashingEmbedder(dimension=1024),
        )
        session.execute(
            text("UPDATE document_versions SET payload = :p WHERE id = :v"),
            {"p": b"bytes", "v": str(version_id)},
        )
        session.execute(
            text(
                "UPDATE documents"
                " SET deleted_at = now() - make_interval(days => :days) WHERE id = :d"
            ),
            {"days": age_days, "d": str(doc_id)},
        )
        session.commit()
        return doc_id, version_id
    finally:
        session.close()
        engine.dispose()


def _doc_state(migrated_db: str, doc_id, version_id):
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        payload, chunks = conn.execute(
            "SELECT (SELECT payload FROM document_versions WHERE id = %s),"
            "       (SELECT count(*) FROM chunks WHERE document_version_id = %s)",
            (str(version_id), str(version_id)),
        ).fetchone()
    return payload, chunks


def test_purge_hard_deletes_payload_and_chunks_after_thirty_days(
    worker_sessions, migrated_db
):
    tenant_id = uuid.uuid4()
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute("INSERT INTO tenants (id, name) VALUES (%s, 'know11-purge')", (tenant_id,))
        conn.execute(
            "INSERT INTO knowledge_sources (tenant_id, type) VALUES (%s, 'upload')",
            (tenant_id,),
        )
        conn.commit()
    doc_old, version_old = _seed_deleted_document(migrated_db, tenant_id, age_days=31)
    doc_recent, version_recent = _seed_deleted_document(migrated_db, tenant_id, age_days=5)
    live_doc, version_live = _seed_deleted_document(migrated_db, tenant_id, age_days=60)
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "UPDATE documents SET deleted_at = NULL WHERE id = %s", (str(live_doc),)
        )
        conn.commit()

    from worker.document_purge_job import purge_deleted_documents

    report = asyncio.run(purge_deleted_documents({}))
    assert report["purged"] >= 1

    assert _doc_state(migrated_db, doc_old, version_old) == (None, 0)
    assert _doc_state(migrated_db, doc_recent, version_recent) == (b"bytes", 1)
    assert _doc_state(migrated_db, live_doc, version_live) == (b"bytes", 1)

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        # Rows are kept: version metadata is kept forever (ruling 9).
        assert conn.execute(
            "SELECT count(*) FROM documents WHERE id = %s", (str(doc_old),)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM document_versions WHERE id = %s", (str(version_old),)
        ).fetchone()[0] == 1
        receipts = conn.execute(
            "SELECT detail FROM audit_logs"
            " WHERE tenant_id = %s AND action = 'knowledge.document_purged'",
            (tenant_id,),
        ).fetchall()
    assert len(receipts) == 1
    assert receipts[0][0]["documents"] == 1
    assert receipts[0][0]["chunks"] == 1
    assert receipts[0][0]["purge_days"] == 30

    # A second run finds nothing left to purge and writes no duplicate receipt.
    second = asyncio.run(purge_deleted_documents({}))
    assert second["purged"] == 0
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        count = conn.execute(
            "SELECT count(*) FROM audit_logs"
            " WHERE tenant_id = %s AND action = 'knowledge.document_purged'",
            (tenant_id,),
        ).fetchone()[0]
    assert count == 1
    with psycopg.connect(_admin_dsn(migrated_db), autocommit=True) as conn:
        conn.execute("ALTER TABLE audit_logs DISABLE TRIGGER USER")
        conn.execute("DELETE FROM audit_logs WHERE tenant_id = %s", (tenant_id,))
        conn.execute("ALTER TABLE audit_logs ENABLE TRIGGER USER")
        conn.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))


def test_the_document_purge_is_an_arq_cron_and_function() -> None:
    from worker.settings import WorkerSettings

    names = {job.name: job for job in WorkerSettings.cron_jobs}
    assert "cron:purge_deleted_documents" in names
    assert "purge_deleted_documents" in [f.__name__ for f in WorkerSettings.functions]
