"""SEC M7: widget route rate limits and notify-once handover/feedback.

The public widget routes that create rows or spend provider tokens (session mint,
conversation start, feedback) now use the same limiter as the sibling routes, and a
handover or negative-feedback notification is sent only for the handover row that was
newly created.
"""

import os
import uuid

os.environ.setdefault("ARGON2_MEMORY_KIB", "32")
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import pytest
from sqlalchemy import text

from app.conversation import controls
from app.conversation.llm import Completion
from app.db.session import tenant_session

from test_conversation import client, published_bot, stub_embedder, tenant  # noqa: F401
from test_handover import (  # noqa: F401
    ORIGIN,
    RecordingChannel,
    _answered_turn,
    _set_handover_settings,
    _start,
)
from test_widget_tokens import _add_domain, _session

SECRET = "test-widget-secret-that-is-long-enough"


@pytest.fixture(autouse=True)
def widget_secret(monkeypatch):
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("HANDOVER_NOTIFY_ASYNC", "false")
    import app.config as config

    monkeypatch.setattr(config, "HANDOVER_NOTIFY_ASYNC", False)


class CountingProvider:
    """Provider that counts summary completions; the handover path only calls complete."""

    key = "fake"

    def __init__(self) -> None:
        self.summaries = 0

    def complete(self, messages, *, model, max_tokens=1024) -> Completion:
        self.summaries += 1
        return Completion(text="summary", model=model)


class _Limiter:
    def __init__(self, **limits) -> None:
        self.fresh = controls.RateLimiter()
        for name, value in limits.items():
            setattr(self.fresh, name, value)
        self.original = None

    def __enter__(self):
        self.original = controls._limiter
        controls._limiter = self.fresh
        return self.fresh

    def __exit__(self, *exc):
        controls._limiter = self.original


def _headers(token: str) -> dict:
    return {"Origin": ORIGIN, "Authorization": f"Bearer {token}"}


def test_session_mint_is_rate_limited_by_ip(
    client, tenant, published_bot, monkeypatch
) -> None:
    # TestClient's peer is not an IP, so exercise the IP scope through the proxy
    # header the deployment trusts.
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    forwarded = {"Origin": ORIGIN, "X-Forwarded-For": "198.51.100.7"}
    with _Limiter(ip_limit=2, tenant_limit=100):
        statuses = [
            client.post(
                "/api/v1/widget/session",
                json={"bot_public_id": published_bot["public_id"]},
                headers=forwarded,
            ).status_code
            for _ in range(3)
        ]
    assert statuses[:2] == [200, 200], statuses
    assert statuses[2] == 429, statuses


def test_session_mint_is_rate_limited_by_tenant(client, tenant, published_bot) -> None:
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    with _Limiter(ip_limit=100, tenant_limit=1):
        first = _session(client, published_bot["public_id"]).status_code
        second = _session(client, published_bot["public_id"]).status_code
    assert first == 200
    assert second == 429


def test_conversation_start_is_rate_limited(client, tenant, published_bot) -> None:
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    token = _session(client, published_bot["public_id"]).json()["token"]
    with _Limiter(visitor_limit=2, ip_limit=100, tenant_limit=100):
        statuses = [
            client.post(
                "/api/v1/widget/conversations",
                json={"visitor_session_id": "same-visitor"},
                headers=_headers(token),
            ).status_code
            for _ in range(3)
        ]
    assert statuses[:2] == [201, 201], statuses
    assert statuses[2] == 429, statuses


def test_feedback_route_is_rate_limited(client, tenant, published_bot, stub_embedder) -> None:
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    conversation_id, token = _start(client, published_bot["public_id"])
    message_id = _answered_turn(
        client, conversation_id, token, "What is your refund policy?", stub_embedder
    )
    with _Limiter(visitor_limit=2, ip_limit=100, tenant_limit=100):
        statuses = [
            client.post(
                f"/api/v1/widget/messages/{message_id}/feedback",
                json={"rating": "up"},
                headers=_headers(token),
            ).status_code
            for _ in range(3)
        ]
    assert statuses[:2] == [201, 201], statuses
    assert statuses[2] == 429, statuses


def test_repeated_handover_sends_one_email_and_one_summary(
    client, tenant, published_bot, monkeypatch
) -> None:
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    _set_handover_settings(
        tenant["tenant_id"], {"handover": {"email": "owner@example.test"}}
    )
    conversation_id, token = _start(client, published_bot["public_id"])
    recording = RecordingChannel()
    provider = CountingProvider()
    monkeypatch.setattr("app.handover.channels.build_channel", lambda: recording)
    monkeypatch.setattr("app.widget.router.default_provider", lambda: provider)

    headers = _headers(token)
    first = client.post(
        f"/api/v1/widget/conversations/{conversation_id}/handover",
        json={"email": "visitor@example.test"},
        headers=headers,
    )
    second = client.post(
        f"/api/v1/widget/conversations/{conversation_id}/handover",
        json={"email": "visitor@example.test"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["handover_id"] == second.json()["handover_id"]
    assert len(recording.sent) == 1
    assert provider.summaries == 1


def test_feedback_down_loop_is_bounded_and_notifies_once(
    client, tenant, published_bot, stub_embedder, monkeypatch
) -> None:
    _add_domain(tenant["tenant_id"], published_bot["bot_id"])
    _set_handover_settings(
        tenant["tenant_id"], {"handover": {"email": "owner@example.test"}}
    )
    conversation_id, token = _start(client, published_bot["public_id"])
    recording = RecordingChannel()
    provider = CountingProvider()
    monkeypatch.setattr("app.handover.channels.build_channel", lambda: recording)
    monkeypatch.setattr("app.widget.router.default_provider", lambda: provider)
    message_id = _answered_turn(
        client, conversation_id, token, "What is your refund policy?", stub_embedder
    )
    headers = _headers(token)

    with _Limiter(visitor_limit=3, ip_limit=100, tenant_limit=100):
        statuses = [
            client.post(
                f"/api/v1/widget/messages/{message_id}/feedback",
                json={"rating": "down"},
                headers=headers,
            ).status_code
            for _ in range(5)
        ]
    assert statuses[:3] == [201, 201, 201], statuses
    assert statuses[3:] == [429, 429], statuses
    assert len(recording.sent) == 1
    assert provider.summaries == 1

    with tenant_session(uuid.UUID(tenant["tenant_id"])) as session:
        handovers = session.execute(
            text("SELECT count(*) FROM handovers WHERE conversation_id = :id"),
            {"id": conversation_id},
        ).scalar_one()
        feedback_rows = session.execute(
            text("SELECT count(*) FROM feedback WHERE message_id = :id AND tenant_id = :tenant_id"),
            {"id": message_id, "tenant_id": tenant["tenant_id"]},
        ).scalar_one()
    assert handovers == 1
    assert feedback_rows == 1
