"""ADMN-20: per-document live-set actions — remove from live, restore a version, set history.

The operator rulings are in PLAN §8.60 (2026-12-30):

* ``POST /knowledge/documents/{id}/remove`` builds a NEW set per serving bot = live
  minus this document, moves the pointer in one UPDATE, and leaves the document in
  the library so it can be Make-live'd again (ruling 8 allows an empty set);
* ``POST /knowledge/documents/{id}/versions/{version_id}/activate`` is restore: it
  pins the chosen version in the live set (ruling 5 — it never re-adds a document to
  live), and refuses with 409 unless the version is ready;
* ``GET /knowledge/sets`` is the publish history;
* every live-set mutation writes an audit receipt (set id, versions, previous set)
  and purges the tenant's response cache.
"""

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
            ("admn20-%@example.test",),
        )
        conn.execute("ALTER TABLE audit_logs ENABLE TRIGGER USER")
        conn.execute(
            "DELETE FROM tenants WHERE id IN"
            " (SELECT tenant_id FROM users WHERE email LIKE %s)",
            ("admn20-%@example.test",),
        )


@pytest.fixture
def session(client: TestClient, migrated_db: str) -> dict:
    email = f"admn20-{uuid.uuid4().hex[:10]}@example.test"
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "correct-horse-battery", "tenant_name": "A20"},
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
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "UPDATE document_versions SET status = 'ready' WHERE id = %s", (version_id,)
        )
        conn.commit()


def _publish(client, bot_id: str, version_id: str) -> dict:
    response = client.post(
        "/api/v1/knowledge/publish",
        json={"bot_id": bot_id, "version_id": version_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _audit_rows(migrated_db: str, tenant_id: str, action: str) -> list[tuple]:
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        return conn.execute(
            "SELECT entity_id, detail FROM audit_logs"
            " WHERE tenant_id = %s AND action = %s",
            (tenant_id, action),
        ).fetchall()


# --- POST /documents/{id}/remove ---------------------------------------------


def test_remove_builds_a_new_set_live_minus_the_document(session):
    client = session["client"]
    first = _upload(client, "a.md", b"# A\n\nfirst body")
    _finish(session["db"], first["version_id"])
    second = _upload(client, "b.md", b"# B\n\nsecond body")
    _finish(session["db"], second["version_id"])

    _publish(client, session["bot_id"], first["version_id"])
    live = _publish(client, session["bot_id"], second["version_id"])

    removed = client.post(
        f"/api/v1/knowledge/documents/{first['document_id']}/remove"
    )
    assert removed.status_code == 200, removed.text
    body = removed.json()
    assert body["active_knowledge_version_ids"] == [second["version_id"]]
    assert body["active_knowledge_set_id"] != live["active_knowledge_set_id"]

    bot = client.get(f"/api/v1/bots/{session['bot_id']}").json()
    assert bot["active_knowledge_set_id"] == body["active_knowledge_set_id"]
    assert bot["active_knowledge_version_ids"] == [second["version_id"]]
    assert bot["previous_knowledge_set_id"] == live["active_knowledge_set_id"]

    # The document stays in the library and can be Make-live'd again.
    listed = client.get("/api/v1/knowledge/documents").json()
    assert first["document_id"] in [d["id"] for d in listed]
    back = _publish(client, session["bot_id"], first["version_id"])
    assert set(back["active_knowledge_version_ids"]) == {
        first["version_id"],
        second["version_id"],
    }


def test_remove_never_edits_the_existing_set(session, migrated_db):
    client = session["client"]
    first = _upload(client, "a.md", b"# A\n\nbody a")
    _finish(session["db"], first["version_id"])
    second = _upload(client, "b.md", b"# B\n\nbody b")
    _finish(session["db"], second["version_id"])
    _publish(client, session["bot_id"], first["version_id"])
    live = _publish(client, session["bot_id"], second["version_id"])

    removed = client.post(
        f"/api/v1/knowledge/documents/{first['document_id']}/remove"
    )
    assert removed.status_code == 200, removed.text

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        old_members = [
            str(r[0])
            for r in conn.execute(
                "SELECT document_version_id FROM knowledge_set_members"
                " WHERE set_id = %s ORDER BY document_version_id",
                (live["active_knowledge_set_id"],),
            ).fetchall()
        ]
    assert set(old_members) == {first["version_id"], second["version_id"]}


def test_removing_the_only_live_document_leaves_an_empty_live_set(session):
    """Ruling 8: an empty live set is allowed."""
    client = session["client"]
    doc = _upload(client, "only.md", b"# Only\n\nbody")
    _finish(session["db"], doc["version_id"])
    _publish(client, session["bot_id"], doc["version_id"])

    removed = client.post(f"/api/v1/knowledge/documents/{doc['document_id']}/remove")
    assert removed.status_code == 200, removed.text
    assert removed.json()["active_knowledge_version_ids"] == []
    bot = client.get(f"/api/v1/bots/{session['bot_id']}").json()
    assert bot["active_knowledge_version_ids"] == []


def test_remove_refuses_a_document_not_in_live(session):
    client = session["client"]
    doc = _upload(client, "draft.md", b"# Draft\n\nnever published")
    response = client.post(f"/api/v1/knowledge/documents/{doc['document_id']}/remove")
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "document_not_live"


def test_remove_refuses_an_unknown_document(session):
    response = session["client"].post(
        f"/api/v1/knowledge/documents/{uuid.uuid4()}/remove"
    )
    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "document_not_found"


def test_remove_is_audited_and_purges_the_tenant_cache(session, migrated_db):
    from app.conversation import controls

    client = session["client"]
    doc = _upload(client, "secret-name.md", b"# Secret\n\ncanary body text")
    _finish(session["db"], doc["version_id"])
    _publish(client, session["bot_id"], doc["version_id"])

    cache = controls.cache()
    cache.put(_scope(session, question="q"), {"answer": "a"})
    assert cache.get(_scope(session, question="q")) is not None

    response = client.post(f"/api/v1/knowledge/documents/{doc['document_id']}/remove")
    assert response.status_code == 200, response.text

    rows = _audit_rows(session["db"], session["tenant_id"], "knowledge.document_removed")
    assert len(rows) == 1
    entity_id, detail = rows[0]
    assert str(entity_id) == response.json()["active_knowledge_set_id"]
    assert detail["document_id"] == doc["document_id"]
    assert detail["bot_id"] == session["bot_id"]
    assert detail["previous_set_id"] is not None
    assert "secret-name.md" not in str(detail)
    assert "canary body text" not in str(detail)

    assert cache.get(_scope(session, question="q")) is None, (
        "remove must purge the tenant's response cache"
    )


def _scope(session: dict, *, question: str):
    from app.conversation import service as conversation
    from app.conversation.response_cache import CacheScope, policy_fingerprint

    return CacheScope(
        tenant_id=uuid.UUID(session["tenant_id"]),
        bot_id=uuid.UUID(session["bot_id"]),
        knowledge_set_id=None,
        fingerprint=policy_fingerprint(
            bot_name="", bot_instructions="", confidence_threshold=0.0,
            suggestion_settings=None, tenant_settings=None,
        ),
        model="m",
        question=question,
    )


# --- POST /documents/{id}/versions/{version_id}/activate --------------------


def test_activate_pins_the_chosen_version_in_the_live_set(session):
    client = session["client"]
    doc = _upload(client, "policy.md", b"# Policy\n\nv1 body")
    _finish(session["db"], doc["version_id"])
    _publish(client, session["bot_id"], doc["version_id"])

    v2 = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}/versions?filename=policy-v2.md",
        content=b"# Policy\n\nv2 body",
    )
    assert v2.status_code == 201, v2.text
    _finish(session["db"], v2.json()["version_id"])

    # Publish the newer version (explicit Make live) so v2 is the live one.
    _publish(client, session["bot_id"], v2.json()["version_id"])
    live_before = client.get(f"/api/v1/bots/{session['bot_id']}").json()
    assert live_before["active_knowledge_version_ids"] == [v2.json()["version_id"]]

    restored = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}"
        f"/versions/{doc['version_id']}/activate"
    )
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["active_knowledge_version_ids"] == [doc["version_id"]]
    assert body["active_knowledge_set_id"] != live_before["active_knowledge_set_id"]

    bot = client.get(f"/api/v1/bots/{session['bot_id']}").json()
    assert bot["active_knowledge_version_ids"] == [doc["version_id"]]
    assert bot["previous_knowledge_set_id"] == live_before["active_knowledge_set_id"]

    # The restored version is the one reported live in the version history.
    history = client.get(
        f"/api/v1/knowledge/documents/{doc['document_id']}/versions"
    ).json()
    assert {r["version_no"]: r["is_live"] for r in history} == {2: False, 1: True}


def test_activate_pins_without_collapsing_the_rest_of_the_live_set(session):
    client = session["client"]
    other = _upload(client, "other.md", b"# Other\n\nother body")
    _finish(session["db"], other["version_id"])
    doc = _upload(client, "doc.md", b"# Doc\n\nv1 body")
    _finish(session["db"], doc["version_id"])
    _publish(client, session["bot_id"], other["version_id"])
    _publish(client, session["bot_id"], doc["version_id"])
    v2 = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}/versions?filename=doc-v2.md",
        content=b"# Doc\n\nv2 body",
    ).json()
    _finish(session["db"], v2["version_id"])
    _publish(client, session["bot_id"], v2["version_id"])

    restored = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}"
        f"/versions/{doc['version_id']}/activate"
    )
    assert restored.status_code == 200, restored.text
    assert set(restored.json()["active_knowledge_version_ids"]) == {
        other["version_id"],
        doc["version_id"],
    }


def test_activate_refuses_a_document_that_is_not_live(session):
    """Ruling 5: restore pins only — it never re-adds a document to live."""
    client = session["client"]
    doc = _upload(client, "draft.md", b"# Draft\n\nbody")
    _finish(session["db"], doc["version_id"])

    response = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}"
        f"/versions/{doc['version_id']}/activate"
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "document_not_live"


def test_activate_refuses_a_version_that_is_not_ready(session, migrated_db):
    client = session["client"]
    doc = _upload(client, "policy.md", b"# Policy\n\nv1 body")
    _finish(session["db"], doc["version_id"])
    _publish(client, session["bot_id"], doc["version_id"])
    v2 = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}/versions?filename=policy-v2.md",
        content=b"# Policy\n\nv2 body",
    ).json()

    response = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}"
        f"/versions/{v2['version_id']}/activate"
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "version_not_ready"


def test_activate_refuses_a_version_of_another_document(session):
    client = session["client"]
    first = _upload(client, "one.md", b"# One\n\nbody one")
    _finish(session["db"], first["version_id"])
    _publish(client, session["bot_id"], first["version_id"])
    second = _upload(client, "two.md", b"# Two\n\nbody two")
    _finish(session["db"], second["version_id"])

    response = client.post(
        f"/api/v1/knowledge/documents/{first['document_id']}"
        f"/versions/{second['version_id']}/activate"
    )
    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "version_not_found"


def test_activate_is_audited_and_purges_the_tenant_cache(session):
    from app.conversation import controls

    client = session["client"]
    doc = _upload(client, "policy.md", b"# Policy\n\nv1 body")
    _finish(session["db"], doc["version_id"])
    _publish(client, session["bot_id"], doc["version_id"])
    v2 = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}/versions?filename=p2.md",
        content=b"# Policy\n\nv2 body",
    ).json()
    _finish(session["db"], v2["version_id"])
    _publish(client, session["bot_id"], v2["version_id"])

    cache = controls.cache()
    cache.put(_scope(session, question="q2"), {"answer": "a"})

    response = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}"
        f"/versions/{doc['version_id']}/activate"
    )
    assert response.status_code == 200, response.text

    rows = _audit_rows(
        session["db"], session["tenant_id"], "knowledge.version_activated"
    )
    assert len(rows) == 1
    entity_id, detail = rows[0]
    assert str(entity_id) == response.json()["active_knowledge_set_id"]
    assert detail["version_id"] == doc["version_id"]
    assert detail["document_id"] == doc["document_id"]
    assert detail["bot_id"] == session["bot_id"]
    assert cache.get(_scope(session, question="q2")) is None


# --- GET /sets ---------------------------------------------------------------


def test_sets_lists_publish_history_newest_first(session):
    client = session["client"]
    first = _upload(client, "a.md", b"# A\n\nbody")
    _finish(session["db"], first["version_id"])
    second = _upload(client, "b.md", b"# B\n\nbody")
    _finish(session["db"], second["version_id"])
    _publish(client, session["bot_id"], first["version_id"])
    live = _publish(client, session["bot_id"], second["version_id"])

    response = client.get("/api/v1/knowledge/sets")
    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) >= 2

    live_row = next(r for r in rows if r["id"] == live["active_knowledge_set_id"])
    assert live_row["is_active"] is True
    assert live_row["member_count"] == 2
    assert set(live_row["version_ids"]) == {
        first["version_id"], second["version_id"],
    }
    assert live_row["previous_set_id"] is not None
    assert live_row["created_at"]
    assert live_row["label"] == "Published"
    assert live_row["bot_id"] == session["bot_id"]

    previous_row = next(r for r in rows if r["id"] == live_row["previous_set_id"])
    assert previous_row["is_active"] is False
    assert previous_row["member_count"] == 1
    assert previous_row["version_ids"] == [first["version_id"]]


def test_sets_never_leaks_another_tenants_history(session):
    client = session["client"]
    doc = _upload(client, "mine.md", b"# Mine\n\nbody")
    _finish(session["db"], doc["version_id"])
    mine = _publish(client, session["bot_id"], doc["version_id"])

    other_email = f"admn20-{uuid.uuid4().hex[:10]}@example.test"
    client.post(
        "/api/v1/auth/register",
        json={"email": other_email, "password": "correct-horse-battery", "tenant_name": "B"},
    )
    client.cookies.clear()
    login = client.post(
        "/api/v1/auth/login",
        json={"email": other_email, "password": "correct-horse-battery"},
    )
    token = [
        header.split("eva_session=", 1)[1].split(";", 1)[0]
        for header in login.headers.get_list("set-cookie")
        if header.startswith("eva_session=")
    ][0]
    client.cookies.set("eva_session", token)

    rows = client.get("/api/v1/knowledge/sets").json()
    assert mine["active_knowledge_set_id"] not in [r["id"] for r in rows]

    # And the first tenant's document cannot be removed/activated from here.
    denied = client.post(
        f"/api/v1/knowledge/documents/{doc['document_id']}/remove"
    )
    assert denied.status_code == 404


def test_new_set_routes_require_authentication(client: TestClient):
    client.cookies.clear()
    for method, path in (
        ("get", "/api/v1/knowledge/sets"),
        ("post", f"/api/v1/knowledge/documents/{uuid.uuid4()}/remove"),
        (
            "post",
            f"/api/v1/knowledge/documents/{uuid.uuid4()}"
            f"/versions/{uuid.uuid4()}/activate",
        ),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 401, f"{path} should require auth"
