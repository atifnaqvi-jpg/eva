"""Shared fixtures: a real migrated database per test session.

These tests run against the compose Postgres (published on 127.0.0.1:5432) and
exercise the actual Alembic migration — no mocks, no in-memory substitutes.
"""

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import psycopg
import pytest

API_DIR = Path(__file__).resolve().parent.parent / "backend" / "api"
sys.path.insert(0, str(API_DIR))

TEST_DB = "eva_test"
PG_HOST = os.environ.get("TEST_PG_HOST", "127.0.0.1")
PG_PORT = int(os.environ.get("TEST_PG_PORT", "5432"))
# Owner role (superuser) — DDL only.
PG_USER = os.environ.get("TEST_PG_USER", "eva")
PG_PASSWORD = os.environ.get("TEST_PG_PASSWORD", "changeme")
# Non-superuser runtime role created by the migration.
APP_USER = "eva_app"
APP_PASSWORD = os.environ.get("TEST_APP_DB_PASSWORD", "appsecret")

# M13: app.config carries no usable DB default (THREAT-MODEL I48), so the suite
# supplies an explicit app-role DSN before any test module imports app.db.session.
# Per-module fixtures still reload config onto the migrated database.
os.environ.setdefault(
    "APP_DATABASE_URL",
    f"postgresql+psycopg://{APP_USER}:{quote(APP_PASSWORD, safe='')}"
    f"@{PG_HOST}:{PG_PORT}/{TEST_DB}",
)


def _admin_dsn(dbname: str) -> str:
    return (
        f"host={PG_HOST} port={PG_PORT} user={PG_USER} "
        f"password={PG_PASSWORD} dbname={dbname}"
    )


def app_dsn(dbname: str = TEST_DB) -> str:
    return (
        f"host={PG_HOST} port={PG_PORT} user={APP_USER} "
        f"password={APP_PASSWORD} dbname={dbname}"
    )


@pytest.fixture(scope="session")
def migrated_db() -> Iterator[str]:
    """Create a fresh database, migrate it to head, and drop it afterwards."""
    with psycopg.connect(_admin_dsn("postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{TEST_DB}"')

    env = os.environ.copy()
    env["DATABASE_URL"] = (
        f"postgresql+psycopg://{PG_USER}:{quote(PG_PASSWORD)}@{PG_HOST}:{PG_PORT}/{TEST_DB}"
    )
    env["EVA_APP_DB_PASSWORD"] = APP_PASSWORD
    env["EMBEDDING_DIM"] = env.get("EMBEDDING_DIM", "1024")

    # Alembic needs app importable; run from the api directory like the container does.
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=API_DIR, env=env, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"alembic upgrade failed:\n{result.stdout}\n{result.stderr}")

    try:
        yield TEST_DB
    finally:
        with psycopg.connect(_admin_dsn("postgres"), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')


@pytest.fixture
def tenant_ids(migrated_db: str) -> Iterator[tuple[uuid.UUID, uuid.UUID]]:
    """Seed two synthetic tenants and one bot each; clean up after the test."""
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        for tid, name in ((tenant_a, "tenant-a"), (tenant_b, "tenant-b")):
            conn.execute(
                "INSERT INTO tenants (id, name) VALUES (%s, %s)", (tid, name)
            )
            conn.execute(
                "INSERT INTO bots (tenant_id, public_id, name) VALUES (%s, %s, %s)",
                (tid, f"bot-{name}", f"Bot {name}"),
            )
    try:
        yield tenant_a, tenant_b
    finally:
        with psycopg.connect(_admin_dsn(migrated_db), autocommit=True) as conn:
            conn.execute(
                "DELETE FROM tenants WHERE id = ANY(%s)", ([tenant_a, tenant_b],)
            )


# The worker package lives beside the api package; the ingestion job imports both.
WORKER_DIR = API_DIR.parent / "worker"
if str(WORKER_DIR) not in sys.path:
    sys.path.insert(0, str(WORKER_DIR))


class FakeResponseRedis:
    """In-memory stand-in for the Redis commands the response cache issues.

    The suite has no Redis service (M8 brief §7 WP-52), so the response cache is
    pointed at this instead. Deliberately small: the cache's own logic is what the
    tests exercise, and a fake that reimplemented Redis would make them assert the
    fake. Mirrors the subset in ``tests/test_response_cache.py`` but lives here so an
    autouse fixture can install it suite-wide.
    """

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.expires: dict[str, int] = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        if ex is not None:
            self.expires[key] = ex
        return True

    def delete(self, *keys):
        n = 0
        for k in keys:
            k = k.decode() if isinstance(k, bytes) else k
            n += 1 if self.store.pop(k, None) is not None else 0
            self.expires.pop(k, None)
            if self.zsets.pop(k, None) is not None:
                n += 1
        return n

    def exists(self, key):
        key = key.decode() if isinstance(key, bytes) else key
        return 1 if key in self.store else 0

    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(
            {_as_str(k): v for k, v in mapping.items()}
        )
        return len(mapping)

    def zrange(self, key, start, end):
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        if end == -1:
            end = len(items) - 1
        return [k.encode() for k, _ in items[start : end + 1]]

    def zrem(self, key, member):
        return 1 if self.zsets.get(key, {}).pop(_as_str(member), None) is not None else 0

    def zcard(self, key):
        return len(self.zsets.get(key, {}))

    def pipeline(self):
        return _FakeResponsePipeline(self)


def _as_str(value):
    return value.decode() if isinstance(value, bytes) else value


class _FakeResponsePipeline:
    def __init__(self, fake: FakeResponseRedis) -> None:
        self.fake = fake
        self.ops: list[tuple] = []

    def _q(self, name, args, kwargs):
        self.ops.append((name, args, kwargs))
        return self

    def set(self, *a, **kw):
        return self._q("set", a, kw)

    def zadd(self, *a, **kw):
        return self._q("zadd", a, kw)

    def zrem(self, *a):
        return self._q("zrem", a, {})

    def delete(self, *a):
        return self._q("delete", a, {})

    def execute(self):
        return [getattr(self.fake, n)(*a, **kw) for n, a, kw in self.ops]


@pytest.fixture(autouse=True)
def fake_response_cache():
    """Point the response cache at an in-memory store for every test.

    The suite has no Redis service, and the turn loop now reads and writes a shared
    cache, so without this a test that drives a turn would try to reach a real Redis.
    Each test gets a fresh store; the process-wide instance is rebuilt around it and
    restored afterwards so a test that swaps the accessor itself is unaffected.
    """
    from app.conversation import controls
    from app.conversation.response_cache import ResponseCache

    previous = controls._cache
    controls._cache = ResponseCache(None, client=FakeResponseRedis())
    try:
        yield controls._cache
    finally:
        controls._cache = previous



def seed_knowledge_set(conn, tenant_id, bot_id, version_ids) -> uuid.UUID:
    """Make ``bot_id`` serve ``version_ids`` (RAG-11).

    Tests seed the served scope through this rather than writing
    ``bots.active_knowledge_version_id``, because that column is no longer a pointer:
    migration ``0008`` moved the served truth into ``knowledge_sets``, and a test that
    wrote the old column would silently publish nothing while looking like it had.
    """
    set_id = conn.execute(
        "INSERT INTO knowledge_sets (tenant_id, bot_id, label)"
        " VALUES (%s, %s, 'test') RETURNING id",
        (tenant_id, bot_id),
    ).fetchone()[0]
    for version_id in version_ids:
        conn.execute(
            "INSERT INTO knowledge_set_members (tenant_id, set_id, document_version_id)"
            " VALUES (%s, %s, %s)",
            (tenant_id, set_id, version_id),
        )
    conn.execute(
        "UPDATE bots SET active_knowledge_set_id = %s WHERE id = %s",
        (set_id, bot_id),
    )
    return set_id


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "slow_model: loads the real BGE-M3 weights"
    )


