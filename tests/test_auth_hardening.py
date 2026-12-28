"""M5+M6: pre-auth rate limits and the login/password-change race.

* M5 — login and registration spend Argon2 before any identity exists (no tenant
  or user to key on), so they carry their own pre-auth scopes: ``auth_ip`` and, for
  login, ``auth_email``. The limit must run at the route before the service hashes
  anything, and return 429 with Retry-After.
* M6 — a login that verified the old password while a concurrent password change
  was revoking sessions must not be able to insert a session afterwards. The race
  is made deterministic by triggering the password change from inside the patched
  ``verify_password`` call: the login has already verified, and the password is
  changed before it takes the row lock and re-checks the hash.
"""

import os

os.environ.setdefault("ARGON2_MEMORY_KIB", "32")
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import _admin_dsn

PASSWORD = "correct-horse-battery"
NEW_PASSWORD = "a-much-longer-pass"


@pytest.fixture(scope="module")
def app(migrated_db: str):
    """The real FastAPI app bound to the migrated test database as the app role."""
    from conftest import APP_PASSWORD, APP_USER, PG_HOST, PG_PORT

    os.environ["APP_DATABASE_URL"] = (
        f"postgresql+psycopg://{APP_USER}:{APP_PASSWORD}@{PG_HOST}:{PG_PORT}/{migrated_db}"
    )
    os.environ["COOKIE_NAME"] = "eva_session"

    import importlib

    from app import config
    from app.db import session as db_session

    importlib.reload(config)
    importlib.reload(db_session)
    from app.security import passwords

    importlib.reload(passwords)
    from app.auth import dependencies, router, service

    importlib.reload(service)
    importlib.reload(dependencies)
    importlib.reload(router)
    from app.settings import router as settings_router

    importlib.reload(settings_router)
    from app import main as main_module

    importlib.reload(main_module)
    return main_module.app


def _client(app, ip: str):
    return TestClient(app, base_url="https://testserver", client=(ip, 41000))


def _cookie(response) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith("eva_session="):
            return header.split("eva_session=", 1)[1].split(";", 1)[0]
    raise AssertionError("no session cookie in response")


def _register(client: TestClient, email: str, password: str = PASSWORD) -> dict:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "tenant_name": "Race"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _email() -> str:
    return f"m5m6-{uuid.uuid4().hex[:12]}@example.test"


# --- M5: pre-auth rate limits ------------------------------------------------


def test_login_is_rate_limited_per_email_and_email_is_case_insensitive(
    app, monkeypatch
) -> None:
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 2
    fresh.auth_ip_limit = 100
    monkeypatch.setattr(controls, "_limiter", fresh)

    email = _email()
    with _client(app, "198.51.100.30") as client:
        for _ in range(2):
            response = client.post(
                "/api/v1/auth/login",
                json={"email": email, "password": "not-the-password"},
            )
            assert response.status_code == 401, response.text
        # A different case must hit the same bucket, otherwise a prober can mint
        # a fresh budget per spelling.
        response = client.post(
            "/api/v1/auth/login",
            json={"email": email.upper(), "password": "not-the-password"},
        )
        assert response.status_code == 429, response.text
        assert response.headers["retry-after"] == "60"
        assert response.json()["detail"]["error"]["code"] == "auth_email_rate_limited"

        # Another address is unaffected by one account's bucket.
        other = client.post(
            "/api/v1/auth/login",
            json={"email": _email(), "password": "not-the-password"},
        )
        assert other.status_code == 401, other.text


def test_login_is_rate_limited_per_ip_across_different_emails(app, monkeypatch) -> None:
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 100
    fresh.auth_ip_limit = 2
    monkeypatch.setattr(controls, "_limiter", fresh)

    with _client(app, "198.51.100.31") as client:
        for _ in range(2):
            response = client.post(
                "/api/v1/auth/login",
                json={"email": _email(), "password": "not-the-password"},
            )
            assert response.status_code == 401, response.text
        response = client.post(
            "/api/v1/auth/login",
            json={"email": _email(), "password": "not-the-password"},
        )
        assert response.status_code == 429, response.text
        assert response.headers["retry-after"] == "60"
        assert response.json()["detail"]["error"]["code"] == "auth_ip_rate_limited"


def test_register_is_rate_limited_per_ip_before_service_runs(app, monkeypatch) -> None:
    from app.auth import router as auth_router
    from app.auth.service import InvalidEmail
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 100
    fresh.auth_ip_limit = 2
    monkeypatch.setattr(controls, "_limiter", fresh)

    calls: list[str] = []

    def refusing_service(*args, **kwargs):
        calls.append("called")
        raise InvalidEmail("email address is not valid")

    monkeypatch.setattr(auth_router, "register_tenant", refusing_service)

    with _client(app, "198.51.100.32") as client:
        for _ in range(2):
            response = client.post(
                "/api/v1/auth/register",
                json={"email": _email(), "password": PASSWORD},
            )
            assert response.status_code == 422, response.text
        response = client.post(
            "/api/v1/auth/register",
            json={"email": _email(), "password": PASSWORD},
        )
        assert response.status_code == 429, response.text
        assert response.headers["retry-after"] == "60"
        assert response.json()["detail"]["error"]["code"] == "auth_ip_rate_limited"

    assert len(calls) == 2, "the limiter must refuse before the service/hash runs"


def test_login_limiter_refuses_before_the_service_or_password_hash_runs(
    app, monkeypatch
) -> None:
    from app.auth import router as auth_router
    from app.auth.service import InvalidCredentials
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 1
    fresh.auth_ip_limit = 100
    monkeypatch.setattr(controls, "_limiter", fresh)

    calls: list[str] = []

    def refusing_login(*args, **kwargs):
        calls.append("called")
        raise InvalidCredentials("invalid email or password")

    monkeypatch.setattr(auth_router, "login", refusing_login)

    email = _email()
    with _client(app, "198.51.100.33") as client:
        first = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "whatever-long"},
        )
        assert first.status_code == 401, first.text
        blocked = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "whatever-long"},
        )
        assert blocked.status_code == 429, blocked.text
        assert blocked.headers["retry-after"] == "60"

    assert len(calls) == 1, "the service/hash must not run on a refused request"


# --- M6: password change vs login race ---------------------------------------


def test_login_racing_a_password_change_cannot_keep_a_session(
    app, migrated_db: str, monkeypatch
) -> None:
    """Deterministic interleaving: login verifies the OLD password, then the
    password is changed and the other sessions revoked, then login resumes.

    Without the row lock + hash re-check, login inserts a session after the
    revocation passed and hands the attacker a live cookie for the old password.
    """
    from app.auth import service as auth_service

    email = _email()
    with _client(app, "198.51.100.41") as setup:
        body = _register(setup, email)
        owner_token = _cookie(
            setup.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        )
    user_id = body["user_id"]

    original_verify = auth_service.verify_password
    fired = {"done": False}

    def racing_verify(password: str, encoded: str) -> bool:
        ok = original_verify(password, encoded)
        if not fired["done"]:
            fired["done"] = True
            # The concurrent password change commits while login has already
            # verified the old hash and has not yet taken the row lock.
            with _client(app, "198.51.100.42") as owner:
                owner.cookies.set("eva_session", owner_token)
                changed = owner.post(
                    "/api/v1/settings/password",
                    json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
                )
                assert changed.status_code == 204, changed.text
        return ok

    monkeypatch.setattr(auth_service, "verify_password", racing_verify)

    with _client(app, "198.51.100.43") as attacker:
        response = attacker.post(
            "/api/v1/auth/login",
            json={"email": email, "password": PASSWORD},
        )
        assert response.status_code == 401, response.text
        assert "eva_session=" not in response.headers.get("set-cookie", "")

    assert fired["done"], "the interleaving was never exercised"
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        live = conn.execute(
            "SELECT count(*) FROM sessions WHERE user_id = %s AND revoked_at IS NULL",
            (user_id,),
        ).fetchone()[0]
        changed_at = conn.execute(
            "SELECT password_changed_at FROM users WHERE id = %s", (user_id,)
        ).fetchone()[0]
    assert live == 1, f"expected only the caller's session to survive, {live} did"
    assert changed_at is not None

    # Old password no longer logs in; new password does.
    with _client(app, "198.51.100.44") as fresh:
        old = fresh.post(
            "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
        )
        assert old.status_code == 401, old.text
        new = fresh.post(
            "/api/v1/auth/login", json={"email": email, "password": NEW_PASSWORD}
        )
        assert new.status_code == 200, new.text
        assert fresh.get("/api/v1/auth/me").status_code == 200


def test_a_session_predating_the_password_change_is_refused(app, migrated_db: str) -> None:
    """The persistent half: even if a revocation somehow missed a row, a session
    created before ``password_changed_at`` must not resolve."""
    from app.security.passwords import hash_token

    email = _email()
    with _client(app, "198.51.100.45") as client:
        body = _register(client, email)
        token = _cookie(
            client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        )
        changed = client.post(
            "/api/v1/settings/password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        )
        assert changed.status_code == 204, changed.text
        # The caller's session survives (equality with password_changed_at).
        client.cookies.clear()
        client.cookies.set("eva_session", token)
        assert client.get("/api/v1/auth/me").status_code == 200

    stale_token = f"stale-{uuid.uuid4().hex}"
    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        conn.execute(
            "INSERT INTO sessions (tenant_id, user_id, token_hash, created_at,"
            " expires_at) VALUES (%s, %s, %s,"
            " (SELECT password_changed_at - interval '1 minute' FROM users WHERE id = %s),"
            " now() + interval '1 hour')",
            (body["tenant_id"], body["user_id"], hash_token(stale_token), body["user_id"]),
        )
        conn.commit()

    with _client(app, "198.51.100.46") as stale:
        stale.cookies.set("eva_session", stale_token)
        assert stale.get("/api/v1/auth/me").status_code == 401


def test_changing_the_password_still_revokes_the_other_sessions(
    app, migrated_db: str
) -> None:
    """The pre-existing guarantee has to keep holding with the new column."""
    email = _email()
    with _client(app, "198.51.100.47") as owner:
        body = _register(owner, email)
        owner_token = _cookie(
            owner.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        )
        other_token = _cookie(
            owner.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        )
        owner.cookies.set("eva_session", owner_token)
        changed = owner.post(
            "/api/v1/settings/password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        )
        assert changed.status_code == 204, changed.text

    with _client(app, "198.51.100.48") as other_browser:
        other_browser.cookies.set("eva_session", other_token)
        assert other_browser.get("/api/v1/auth/me").status_code == 401

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        live = conn.execute(
            "SELECT count(*) FROM sessions WHERE user_id = %s AND revoked_at IS NULL",
            (body["user_id"],),
        ).fetchone()[0]
    assert live == 1


def test_empty_email_attempts_share_a_sentinel_email_bucket(app, monkeypatch) -> None:
    """An empty email must still consume auth_email (it used to skip the bucket)."""
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 2
    fresh.auth_ip_limit = 100

    fresh.check_auth(ip="203.0.113.77", email="")
    fresh.check_auth(ip="203.0.113.78", email="   ")
    with pytest.raises(controls.RateLimited) as exc:
        fresh.check_auth(ip="203.0.113.79", email="")
    assert exc.value.code == "auth_email_rate_limited"


def test_empty_email_login_returns_422_before_limit_or_hash(app, monkeypatch) -> None:
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 100
    fresh.auth_ip_limit = 100
    monkeypatch.setattr(controls, "_limiter", fresh)

    with _client(app, "203.0.113.80") as client:
        response = client.post(
            "/api/v1/auth/login",
            json={"email": "   ", "password": "x"},
        )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"]["code"] == "invalid_email"


def test_a_none_email_scope_does_not_consume_the_email_bucket() -> None:
    """Register passes email=None (IP-only); it must not fill the <empty> bucket."""
    from app.conversation import controls

    fresh = controls.RateLimiter()
    fresh.auth_email_limit = 1
    fresh.auth_ip_limit = 100
    fresh.check_auth(ip="203.0.113.90", email=None)
    fresh.check_auth(ip="203.0.113.91", email=None)
    # An actual empty-email login still gets its own bucket counted once.
    fresh.check_auth(ip="203.0.113.92", email="")
    with pytest.raises(controls.RateLimited) as exc:
        fresh.check_auth(ip="203.0.113.93", email=" ")
    assert exc.value.code == "auth_email_rate_limited"
