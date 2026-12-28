"""M13: placeholder secrets and config defaults fail closed (THREAT-MODEL I48).

Three defaults used to be usable rather than refused: `.env.example` shipped a
43-character `WIDGET_TOKEN_SECRET` placeholder that passed the >=32 check and would
have become a shared signing key; `app.config` defaulted both database URLs to
`changeme`; and `compose.yaml` defaulted `SESSION_COOKIE_SECURE` to false.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

os.environ.setdefault("ARGON2_MEMORY_KIB", "32")
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import pytest

from app.widget import tokens

from test_conversation import client, published_bot, stub_embedder, tenant  # noqa: F401
from test_widget_tokens import SECRET, _add_domain, _session  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
API_DIR = ROOT / "backend" / "api"
ENV_EXAMPLE = ROOT / ".env.example"
COMPOSE = ROOT / "compose.yaml"

OLD_LONG_PLACEHOLDER = "changeme_generate_with_openssl_rand_hex_32"


@pytest.fixture(autouse=True)
def widget_secret(monkeypatch):
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", SECRET)


def _env_example_value(key: str) -> str:
    for line in ENV_EXAMPLE.read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"{key} is not declared in .env.example")


# --- placeholder widget token secret ---------------------------------------


def test_env_example_placeholder_is_under_32_chars() -> None:
    value = _env_example_value("WIDGET_TOKEN_SECRET")
    assert value, "the example file must still name the key"
    assert len(value) < 32, (
        "a placeholder long enough to pass the length check would ship as a shared key"
    )


def test_env_example_placeholder_disables_the_widget(monkeypatch) -> None:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", _env_example_value("WIDGET_TOKEN_SECRET"))
    assert tokens.configured() is False


def test_the_old_long_placeholder_is_rejected(monkeypatch) -> None:
    """Length alone is not enough: a copied placeholder must still be refused."""
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", OLD_LONG_PLACEHOLDER)
    assert len(OLD_LONG_PLACEHOLDER) >= 32
    assert tokens.configured() is False
    with pytest.raises(tokens.TokenError):
        tokens.issue(
            tenant_id=uuid.uuid4(), bot_id=uuid.uuid4(), origin="https://a.test"
        )


def test_a_changeme_secret_is_rejected_even_when_padded(monkeypatch) -> None:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", "changeme" + "x" * 40)
    assert tokens.configured() is False


def test_a_real_long_secret_is_still_accepted(monkeypatch) -> None:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", "f" * 64)
    assert tokens.configured() is True


def test_placeholder_secret_returns_503_while_the_rest_of_the_api_works(
    client, tenant, published_bot, monkeypatch
) -> None:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", OLD_LONG_PLACEHOLDER)
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    response = _session(client, published_bot["public_id"])
    assert response.status_code == 503
    assert response.json()["detail"]["error"]["code"] == "widget_unavailable"
    assert client.get("/health").status_code == 200
    # The rest of the API is unaffected: the shared client's session still works.
    assert client.get("/api/v1/auth/me").status_code == 200


# --- database URLs have no default -----------------------------------------


def _subprocess_env(**overrides: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("APP_DATABASE_URL", "DATABASE_URL")
    }
    env.update(overrides)
    return env


def test_config_has_no_usable_database_default() -> None:
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, '.'); from app import config; "
         "print(repr(config.APP_DATABASE_URL), repr(config.MIGRATION_DATABASE_URL))"],
        cwd=API_DIR, env=_subprocess_env(), capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "'' ''", (
        "a committed fallback DSN is a shared credential (I48)"
    )


def test_importing_db_session_without_app_database_url_fails_clearly() -> None:
    out = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import app.db.session"],
        cwd=API_DIR, env=_subprocess_env(), capture_output=True, text=True,
    )
    assert out.returncode != 0
    assert "APP_DATABASE_URL is required" in out.stderr, out.stderr


def test_alembic_without_database_url_fails_clearly() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        cwd=API_DIR, env=_subprocess_env(), capture_output=True, text=True,
    )
    assert out.returncode != 0
    assert "DATABASE_URL is required" in out.stderr, out.stderr


# --- Secure session cookie by default --------------------------------------


def test_compose_defaults_session_cookie_to_secure() -> None:
    compose = COMPOSE.read_text()
    assert "SESSION_COOKIE_SECURE: ${EVA_SESSION_COOKIE_SECURE:-true}" in compose
    assert "${EVA_SESSION_COOKIE_SECURE:-false}" not in compose


def test_env_example_documents_the_plain_http_opt_out() -> None:
    text = ENV_EXAMPLE.read_text()
    assert "EVA_SESSION_COOKIE_SECURE=false" in text


def test_config_cookie_secure_defaults_to_true() -> None:
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, '.'); "
         "from app import config; print(int(config.COOKIE_SECURE))"],
        cwd=API_DIR,
        env={k: v for k, v in os.environ.items() if k != "SESSION_COOKIE_SECURE"},
        capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "1"
