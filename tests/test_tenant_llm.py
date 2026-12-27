"""2026-12-25: tenant model selection and BYOK wiring.

Before this change a saved provider key was stored and never used. These tests pin
the new contract end to end against a real local HTTP server standing in for the
provider:

* a tenant who saved a key and chose a provider + model gets that model on their
  turns (the request carries the bare model id and the tenant's own key);
* a fallback model is tried when the primary fails, and without a fallback a
  failing primary degrades to the "trouble answering" message (the platform's key
  is NOT a silent fallback);
* the model list is fetched server-side with the saved key;
* the custom endpoint is validated as an https public URL, and both protocols work.
"""

import os

os.environ.setdefault("ARGON2_MEMORY_KIB", "32")
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import asyncio
import http.server
import json
import shutil
import subprocess
import threading

import pytest

from test_conversation import (  # noqa: F401 - fixtures used by pytest
    FakeProvider,
    _run_turn,
    _start,
    client,
    published_bot,
    stub_embedder,
    tenant,
)

AGE_AVAILABLE = shutil.which("age") is not None and shutil.which("age-keygen") is not None

pytestmark = pytest.mark.skipif(not AGE_AVAILABLE, reason="age binary not installed")


@pytest.fixture
def vault_env(tmp_path, monkeypatch):
    identity = tmp_path / "age-identity"
    subprocess.run(["age-keygen", "-o", str(identity)], capture_output=True, check=True)
    monkeypatch.setenv("SECRET_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("SECRET_VAULT_IDENTITY", str(identity))
    return {"dir": tmp_path / "vault", "identity": identity}


class _Provider:
    """A real HTTP server standing in for a provider, on an allowed port.

    The SSRF guard's port allowlist is checked before its allow_private escape
    hatch, so the same port the webhook receiver uses (8080) is used here.
    """

    def __init__(self, responder):
        self.records: list[dict] = []
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                record = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                receiver.records.append(record)
                status, ctype, payload = responder(record)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *args):  # noqa: ANN002 - silence the server
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 8080), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _sse(text: str) -> bytes:
    return (
        "data: "
        + json.dumps({"choices": [{"delta": {"content": text}}]})
        + "\n\n"
        + "data: [DONE]\n\n"
    ).encode()


def _chat_responder(answer: str, *, fail_model: str | None = None):
    def responder(record):
        if record["method"] == "POST" and record["path"] == "/chat/completions":
            body = json.loads(record["body"] or b"{}")
            if fail_model is not None and body.get("model") == fail_model:
                return 500, "application/json", b'{"error":{"message":"down"}}'
            if body.get("stream") is True:
                return 200, "text/event-stream", _sse(answer)
            return 200, "application/json", json.dumps(
                {"choices": [{"message": {"content": answer}}]}
            ).encode()
        return 404, "application/json", b"{}"

    return responder


def _streamed_requests(records):
    return [
        json.loads(r["body"])
        for r in records
        if r["method"] == "POST"
        and r["path"] == "/chat/completions"
        and json.loads(r["body"] or b"{}").get("stream") is True
    ]


# --- the settings surface --------------------------------------------------


def test_llm_settings_start_with_no_tenant_choice(client, tenant) -> None:
    response = client.get("/api/v1/settings/llm")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["primary"] is None
    assert body["fallback"] is None
    assert body["custom"] is None
    from app import config

    provider, _, model = config.LLM_DEFAULT_MODEL.partition("/")
    assert body["platform_default"] == {"provider": provider, "model": model}


def test_a_model_cannot_be_selected_without_a_saved_key(client, tenant, vault_env) -> None:
    response = client.put(
        "/api/v1/settings/llm",
        json={"primary": {"provider": "openai", "model": "gpt-4o-mini"}},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "credential_missing"


def test_unknown_provider_and_empty_model_are_refused(client, tenant, vault_env) -> None:
    saved = client.post(
        "/api/v1/settings/credentials",
        json={"provider": "openai", "api_key": "sk-test-abcdef123456"},
    )
    assert saved.status_code == 201, saved.text
    bad_provider = client.put(
        "/api/v1/settings/llm",
        json={"primary": {"provider": "not-a-provider", "model": "x"}},
    )
    assert bad_provider.status_code == 400
    assert bad_provider.json()["detail"]["error"]["code"] == "unknown_provider"
    bad_model = client.put(
        "/api/v1/settings/llm",
        json={"primary": {"provider": "openai", "model": "  "}},
    )
    assert bad_model.status_code == 400
    assert bad_model.json()["detail"]["error"]["code"] == "invalid_model"


def test_a_saved_key_then_a_model_is_stored_and_read_back(
    client, tenant, vault_env, migrated_db
) -> None:
    saved = client.post(
        "/api/v1/settings/credentials",
        json={"provider": "openai", "api_key": "sk-test-abcdef123456"},
    )
    assert saved.status_code == 201, saved.text
    response = client.put(
        "/api/v1/settings/llm",
        json={"primary": {"provider": "openai", "model": "gpt-4o-mini"}},
    )
    assert response.status_code == 200, response.text
    assert response.json()["primary"] == {"provider": "openai", "model": "gpt-4o-mini"}

    import psycopg
    from conftest import _admin_dsn

    with psycopg.connect(_admin_dsn(migrated_db)) as conn:
        row = conn.execute(
            "SELECT settings->'llm' FROM tenants WHERE id = %s",
            (tenant["tenant_id"],),
        ).fetchone()
    assert row is not None and row[0]["primary"]["provider"] == "openai"
    assert row[0]["primary"]["model"] == "gpt-4o-mini"


def test_a_fallback_needs_a_primary(client, tenant, vault_env) -> None:
    client.post(
        "/api/v1/settings/credentials",
        json={"provider": "openai", "api_key": "sk-test-abcdef123456"},
    )
    response = client.put(
        "/api/v1/settings/llm",
        json={
            "primary": None,
            "fallback": {"provider": "openai", "model": "gpt-4o-mini"},
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "invalid_llm_settings"


def test_deleting_a_key_clears_a_model_that_pointed_at_it(client, tenant, vault_env) -> None:
    client.post(
        "/api/v1/settings/credentials",
        json={"provider": "openai", "api_key": "sk-test-abcdef123456"},
    )
    client.put(
        "/api/v1/settings/llm",
        json={"primary": {"provider": "openai", "model": "gpt-4o-mini"}},
    )
    deleted = client.delete("/api/v1/settings/credentials/openai")
    assert deleted.status_code == 204
    body = client.get("/api/v1/settings/llm").json()
    assert body["primary"] is None


# --- the custom endpoint and its URL guard ---------------------------------


def test_custom_endpoint_requires_https_and_a_public_host(client, tenant) -> None:
    http_response = client.put(
        "/api/v1/settings/llm/custom",
        json={"name": "Plain HTTP", "base_url": "http://example.com", "protocol": "openai"},
    )
    assert http_response.status_code == 400
    assert http_response.json()["detail"]["error"]["code"] == "invalid_base_url"

    private = client.put(
        "/api/v1/settings/llm/custom",
        json={
            "name": "Loopback",
            "base_url": "https://127.0.0.1",
            "protocol": "openai",
        },
    )
    assert private.status_code == 400
    assert private.json()["detail"]["error"]["code"] == "invalid_base_url"


def test_custom_endpoint_rejects_an_unknown_protocol(client, tenant) -> None:
    response = client.put(
        "/api/v1/settings/llm/custom",
        json={"name": "X", "base_url": "https://example.com", "protocol": "telepathy"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "invalid_protocol"


def test_custom_endpoint_is_saved_and_returned_with_its_protocol(
    client, tenant, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    with _Provider(_chat_responder("unused")) as provider:
        response = client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "My gateway",
                "base_url": provider.base_url,
                "protocol": "anthropic",
                "api_key": "sk-local-abcdef123456",
            },
        )
    assert response.status_code == 200, response.text
    custom = response.json()["custom"]
    assert custom == {
        "name": "My gateway",
        "base_url": provider.base_url,
        "protocol": "anthropic",
    }
    # The key is stored encrypted; the response cannot echo it.
    assert "sk-local-abcdef123456" not in response.text


# --- the model list --------------------------------------------------------


def test_load_models_uses_the_saved_key_server_side(
    client, tenant, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def responder(record):
        if record["method"] == "GET" and record["path"] == "/models":
            return 200, "application/json", json.dumps(
                {"data": [{"id": "beta"}, {"id": "alpha"}]}
            ).encode()
        return 404, "application/json", b"{}"

    with _Provider(responder) as provider:
        saved = client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "Local gateway",
                "base_url": provider.base_url,
                "protocol": "openai",
                "api_key": "sk-local-abcdef123456",
            },
        )
        assert saved.status_code == 200, saved.text
        listing = client.post("/api/v1/settings/credentials/custom/models")
    assert listing.status_code == 200, listing.text
    assert listing.json()["models"] == ["alpha", "beta"]
    gets = [r for r in provider.records if r["method"] == "GET"]
    assert gets[-1]["path"] == "/models"
    assert gets[-1]["headers"]["authorization"] == "Bearer sk-local-abcdef123456"


def test_load_models_without_a_key_is_refused(client, tenant, vault_env) -> None:
    response = client.post("/api/v1/settings/credentials/openai/models")
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "credential_missing"


def test_an_anthropic_protocol_custom_endpoint_lists_anthropic_models(
    client, tenant, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def responder(record):
        if record["path"].startswith("/v1/models"):
            return 200, "application/json", json.dumps(
                {"data": [{"id": "claude-sonnet-4-5"}], "has_more": False}
            ).encode()
        return 404, "application/json", b"{}"

    with _Provider(responder) as provider:
        client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "Anthropic gateway",
                "base_url": provider.base_url,
                "protocol": "anthropic",
                "api_key": "sk-ant-local-12345678",
            },
        )
        listing = client.post("/api/v1/settings/credentials/custom/models")
    assert listing.status_code == 200, listing.text
    assert listing.json()["models"] == ["claude-sonnet-4-5"]
    get = [r for r in provider.records if r["method"] == "GET"][-1]
    assert get["path"] == "/v1/models?limit=1000"
    assert get["headers"]["x-api-key"] == "sk-ant-local-12345678"
    assert get["headers"]["anthropic-version"] == "2023-06-01"


# --- the turn actually uses the tenant's model -----------------------------


def test_a_tenant_model_drives_the_turn(
    client, tenant, published_bot, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    with _Provider(_chat_responder("Local model: shipping takes three days.")) as provider:
        saved = client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "Local",
                "base_url": provider.base_url,
                "protocol": "openai",
            },
        )
        assert saved.status_code == 200, saved.text
        chosen = client.put(
            "/api/v1/settings/llm",
            json={"primary": {"provider": "custom", "model": "my-own-model"}},
        )
        assert chosen.status_code == 200, chosen.text

        conversation_id = _start(client, published_bot["bot_id"])
        events = _run_turn(
            client,
            tenant_id=tenant["tenant_id"],
            conversation_id=conversation_id,
            question="How long does standard shipping take?",
            provider=FakeProvider(reply="This answer came from the platform provider."),
        )

    answer = "".join(p["text"] for e, p in events if e == "token")
    assert "Local model" in answer, "the tenant's provider must answer, not the passed-in one"
    assert "platform provider" not in answer
    final = events[-1][1]
    assert final["degraded"] is False
    streamed = _streamed_requests(provider.records)
    assert streamed, "the tenant's provider must be called"
    assert streamed[0]["model"] == "my-own-model", "the prefix must not reach the provider"


def test_a_configured_fallback_answers_when_the_primary_fails(
    client, tenant, published_bot, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    with _Provider(
        _chat_responder("Fallback answer.", fail_model="primary-model")
    ) as provider:
        client.put(
            "/api/v1/settings/llm/custom",
            json={"name": "Local", "base_url": provider.base_url, "protocol": "openai"},
        )
        chosen = client.put(
            "/api/v1/settings/llm",
            json={
                "primary": {"provider": "custom", "model": "primary-model"},
                "fallback": {"provider": "custom", "model": "secondary-model"},
            },
        )
        assert chosen.status_code == 200, chosen.text
        conversation_id = _start(client, published_bot["bot_id"])
        events = _run_turn(
            client,
            tenant_id=tenant["tenant_id"],
            conversation_id=conversation_id,
            question="How long does standard shipping take?",
            provider=FakeProvider(reply="platform"),
        )

    answer = "".join(p["text"] for e, p in events if e == "token")
    assert "Fallback answer." in answer
    assert events[-1][1]["degraded"] is False
    models = [body["model"] for body in _streamed_requests(provider.records)]
    assert models[:2] == ["primary-model", "secondary-model"]


def test_without_a_fallback_a_failing_primary_degrades_to_the_handover_message(
    client, tenant, published_bot, vault_env, monkeypatch
) -> None:
    from app import config
    from app.conversation.service import UNAVAILABLE_MESSAGE

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    with _Provider(
        _chat_responder("never", fail_model="primary-model")
    ) as provider:
        client.put(
            "/api/v1/settings/llm/custom",
            json={"name": "Local", "base_url": provider.base_url, "protocol": "openai"},
        )
        client.put(
            "/api/v1/settings/llm",
            json={"primary": {"provider": "custom", "model": "primary-model"}},
        )
        conversation_id = _start(client, published_bot["bot_id"])
        events = _run_turn(
            client,
            tenant_id=tenant["tenant_id"],
            conversation_id=conversation_id,
            question="How long does standard shipping take?",
            provider=FakeProvider(reply="platform"),
        )

    answer = "".join(p["text"] for e, p in events if e == "token")
    assert answer == UNAVAILABLE_MESSAGE
    assert events[-1][1]["degraded"] is True


# --- the Anthropic adapter -------------------------------------------------


def test_anthropic_provider_streams_text_and_usage(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    frames = [
        'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":12,"output_tokens":1}}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello "}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"world"}}\n\n',
        'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
        'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]

    def responder(record):
        return 200, "text/event-stream", "".join(frames).encode()

    from app.conversation.anthropic_provider import AnthropicProvider
    from app.conversation.llm import ChatMessage

    with _Provider(responder) as provider:
        anthropic = AnthropicProvider(api_key="sk-ant-test", base_url=provider.base_url)

        async def collect():
            return [
                chunk
                async for chunk in anthropic.stream(
                    [
                        ChatMessage(role="system", content="sys"),
                        ChatMessage(role="user", content="hi"),
                    ],
                    model="anthropic/claude-sonnet-4-5",
                )
            ]

        chunks = asyncio.run(collect())
    assert "".join(c.text for c in chunks) == "Hello world"
    assert chunks[-1].prompt_tokens == 12
    assert chunks[-1].completion_tokens == 5
    sent = json.loads(provider.records[0]["body"])
    assert sent["model"] == "claude-sonnet-4-5", "the provider prefix must be stripped"
    assert sent["system"] == "sys"


def test_anthropic_provider_completes_non_streaming(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    body = {
        "content": [{"type": "text", "text": "Answer."}],
        "model": "claude-sonnet-4-5",
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }

    def responder(record):
        return 200, "application/json", json.dumps(body).encode()

    from app.conversation.anthropic_provider import AnthropicProvider
    from app.conversation.llm import ChatMessage

    with _Provider(responder) as provider:
        anthropic = AnthropicProvider(api_key="sk-ant-test", base_url=provider.base_url)
        completion = anthropic.complete(
            [ChatMessage(role="user", content="hi")], model="claude-sonnet-4-5"
        )
    assert completion.text == "Answer."
    assert completion.prompt_tokens == 7
    assert completion.completion_tokens == 3


# --- SEC H2: endpoint change unbinds the BYOK key; validation fails closed ---


def test_changing_the_custom_base_url_without_a_new_key_unbinds_the_stored_key(
    client, tenant, vault_env, monkeypatch
) -> None:
    """A BYOK key is bound to the endpoint it was entered for.

    Pointing the endpoint at a different base_url (or protocol) without re-entering
    the key must erase the credential and clear selections naming custom, never
    forward the old key to the new origin.
    """
    from app import config
    from app.security import vault

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def responder(record):
        return 404, "application/json", b"{}"

    with _Provider(responder) as first:
        first_url = first.base_url
        saved = client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "First",
                "base_url": first_url,
                "protocol": "openai",
                "api_key": "sk-first-key-123456",
            },
        )
        assert saved.status_code == 200, saved.text
        chosen = client.put(
            "/api/v1/settings/llm",
            json={"primary": {"provider": "custom", "model": "m1"}},
        )
        assert chosen.status_code == 200, chosen.text
        assert [c["provider"] for c in client.get("/api/v1/settings/credentials").json()] == [
            "custom"
        ]

        # Same URL, no key: the saved key stays (nothing about the binding changed).
        same = client.put(
            "/api/v1/settings/llm/custom",
            json={"name": "Renamed", "base_url": first_url, "protocol": "openai"},
        )
        assert same.status_code == 200, same.text
        assert [c["provider"] for c in client.get("/api/v1/settings/credentials").json()] == [
            "custom"
        ]

        # A different URL is a different binding; use a distinct host spelling so
        # the comparison changes even though the listener is recycled on port 8080.
        other_url = first_url.replace("127.0.0.1", "localhost")
        moved = client.put(
            "/api/v1/settings/llm/custom",
            json={"name": "Second", "base_url": other_url, "protocol": "openai"},
        )
        assert moved.status_code == 200, moved.text
        assert client.get("/api/v1/settings/credentials").json() == []
        assert moved.json()["primary"] is None
        assert not (vault_env["dir"] / str(tenant["tenant_id"]) / "custom.age").exists()
        assert not any(
            "sk-first-key-123456" in (r["headers"].get("authorization") or "")
            for r in first.records
        )


def test_changing_the_custom_protocol_without_a_new_key_unbinds_the_stored_key(
    client, tenant, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def responder(record):
        return 404, "application/json", b"{}"

    with _Provider(responder) as provider:
        client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "OpenAI",
                "base_url": provider.base_url,
                "protocol": "openai",
                "api_key": "sk-key-abcdef123456",
            },
        )
        changed = client.put(
            "/api/v1/settings/llm/custom",
            json={"name": "Anthropic", "base_url": provider.base_url, "protocol": "anthropic"},
        )
    assert changed.status_code == 200, changed.text
    assert client.get("/api/v1/settings/credentials").json() == []


def test_a_turn_fails_closed_when_the_custom_endpoint_stops_being_public(
    client, tenant, published_bot, vault_env, monkeypatch
) -> None:
    """A stored custom base_url that now points somewhere private degrades, not 500s."""
    from app import config
    from app.conversation import tenant_llm

    # Save while the escape hatch allows the local mock server.
    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def responder(record):
        return 404, "application/json", b"{}"

    with _Provider(responder) as provider:
        saved = client.put(
            "/api/v1/settings/llm/custom",
            json={"name": "Local", "base_url": provider.base_url, "protocol": "openai"},
        )
        assert saved.status_code == 200, saved.text
        client.put(
            "/api/v1/settings/llm",
            json={"primary": {"provider": "custom", "model": "m1"}},
        )

        # Now the guard is back on (production): the stored private endpoint must
        # fail closed — no request to the mock server.
        monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
        from app.db.session import tenant_session

        import uuid as _uuid

        with tenant_session(_uuid.UUID(tenant["tenant_id"])) as session:
            resolved = tenant_llm.resolve(
                session,
                _uuid.UUID(tenant["tenant_id"]),
                {"llm": {"primary": {"provider": "custom", "model": "m1"},
                         "custom": {"base_url": provider.base_url, "protocol": "openai"}}},
            )
        assert resolved is not None
        assert resolved[0].key == "unconfigured"
        assert provider.records == [], "the refused endpoint must not be contacted"


def test_model_list_refuses_a_custom_endpoint_that_is_no_longer_public(
    client, tenant, vault_env, monkeypatch
) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def responder(record):
        return 200, "application/json", json.dumps({"data": [{"id": "m1"}]}).encode()

    with _Provider(responder) as provider:
        client.put(
            "/api/v1/settings/llm/custom",
            json={
                "name": "Local",
                "base_url": provider.base_url,
                "protocol": "openai",
                "api_key": "sk-local-abcdef123456",
            },
        )
        seen = len(provider.records)
        monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
        listing = client.post("/api/v1/settings/credentials/custom/models")
    assert listing.status_code >= 400
    assert (
        "refused" in listing.text
        or "not a public" in listing.text
        or "must be https" in listing.text
    )
    assert len(provider.records) == seen, "no request may reach a refused endpoint"


def test_turn_fails_closed_after_dns_rebinds_to_a_private_address(
    client, tenant, published_bot, vault_env, monkeypatch
) -> None:
    """Save-time DNS is public; a later resolution returns a private IP -> refused."""
    import socket as socket_module
    import uuid as _uuid

    from app import config
    from app.conversation import tenant_llm
    from app.db.session import tenant_session

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)

    public = [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    private = [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]
    current = {"answers": public}
    monkeypatch.setattr(socket_module, "getaddrinfo", lambda *a, **k: current["answers"])

    saved = client.put(
        "/api/v1/settings/llm/custom",
        json={"name": "Public", "base_url": "https://llm.example.com/v1", "protocol": "openai"},
    )
    assert saved.status_code == 200, saved.text
    chosen = client.put(
        "/api/v1/settings/llm",
        json={"primary": {"provider": "custom", "model": "m1"}},
    )
    assert chosen.status_code == 200, chosen.text

    current["answers"] = private
    with tenant_session(_uuid.UUID(tenant["tenant_id"])) as session:
        resolved = tenant_llm.resolve(
            session,
            _uuid.UUID(tenant["tenant_id"]),
            {"llm": {"primary": {"provider": "custom", "model": "m1"},
                     "custom": {"base_url": "https://llm.example.com/v1", "protocol": "openai"}}},
        )
    assert resolved is not None
    assert resolved[0].key == "unconfigured"
