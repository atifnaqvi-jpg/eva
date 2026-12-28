"""SEC H2: tenant custom LLM base URLs are re-validated on every outbound request.

A custom LLM endpoint is a tenant-supplied URL the API fetches server-side. Save-time
validation alone is not enough (DNS is mutable), so every provider call goes through
the shared guard: https (unless the operator escape hatch is on), allowlisted ports,
every resolved address globally routable, pinned connect to the validated IP with
Host/TLS SNI preserved, and no redirects followed.

These tests cover the unit seams: the guard's LLM rules, the pinned sync/async
backends, redirect refusal and a valid stream still working through the mock server
with the operator test flag.
"""

import asyncio
import http.server
import json
import socket
import threading

import httpcore
import pytest

from app.conversation import anthropic_provider, model_catalog, providers
from app.security import url_guard


def test_llm_base_url_requires_https_in_production(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    with pytest.raises(url_guard.URLRejected):
        url_guard.validate_llm_base_url("http://api.example.com/v1")


def test_llm_base_url_rejects_cgnat_and_metadata(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    for url in (
        "https://100.64.0.1/v1",
        "https://100.112.196.48/v1",
        "https://169.254.169.254/v1",
        "https://10.0.0.5/v1",
    ):
        with pytest.raises(url_guard.URLRejected):
            url_guard.validate_llm_base_url(url)


def test_llm_base_url_rejects_mixed_dns_answers(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    answers = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answers)
    with pytest.raises(url_guard.URLRejected):
        url_guard.validate_llm_base_url("https://api.example.com/v1")


def test_llm_base_url_rejects_arbitrary_port_unless_allow_private(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 6379))
        ],
    )
    with pytest.raises(url_guard.URLRejected):
        url_guard.validate_llm_base_url("https://redis.example.com:6379/v1")


def test_llm_base_url_allows_public_https(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    validated = url_guard.validate_llm_base_url("https://api.example.com/v1")
    assert validated.addresses == ("93.184.216.34",)


class _RecordingSyncBackend(httpcore.SyncBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append((host, port))
        return object()

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("unix socket must not be used")

    def sleep(self, seconds: float) -> None:
        return None


def test_pinned_sync_backend_connects_to_the_pinned_ip_not_the_hostname(monkeypatch) -> None:
    inner = _RecordingSyncBackend()
    backend = url_guard.PinnedBackend(
        {("public.test", 443): ("93.184.216.34",)}, inner=inner
    )

    def must_not_resolve(*_args, **_kwargs):
        raise AssertionError("pinned connect must not call getaddrinfo")

    monkeypatch.setattr(socket, "getaddrinfo", must_not_resolve)
    backend.connect_tcp("public.test", 443)
    assert inner.connected == [("93.184.216.34", 443)]


def test_pinned_sync_backend_refuses_an_unpinned_host() -> None:
    backend = url_guard.PinnedBackend({})
    with pytest.raises(httpcore.ConnectError):
        backend.connect_tcp("other.test", 443)


class _ProviderServer:
    """A real loopback HTTP server standing in for a provider (on a pinned port)."""

    def __init__(self, respond, port: int):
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
                status, ctype, payload = respond(record)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *args):  # noqa: ANN002
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _sse(text: str) -> bytes:
    return (
        "data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\n\n"
        + "data: [DONE]\n\n"
    ).encode()


def test_valid_provider_streams_through_the_pinned_connect_with_test_flag(
    monkeypatch,
) -> None:
    """The allow_private test flag still lets a real stream work end to end."""
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def respond(record):
        return 200, "text/event-stream", _sse("hello")

    with _ProviderServer(respond, 0) as server:
        provider = providers.OpenAiCompatibleProvider(
            profile=providers.ProviderProfile(
                key="custom",
                base_url=server.base_url,
                model_prefix="custom/",
                api_key_env="",
                auth_required=True,
            ),
            api_key="sk-test-key-123",
        )

        async def collect():
            return [c.text async for c in provider.stream([], model="custom/test-model")]

        chunks = asyncio.run(collect())

    assert "".join(chunks) == "hello"
    assert server.records[0]["headers"]["host"] == f"127.0.0.1:{server.port}"


def test_provider_refuses_redirects(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def respond(record):
        return 302, "text/plain", b""

    with _ProviderServer(respond, 0) as server:
        provider = providers.OpenAiCompatibleProvider(
            profile=providers.ProviderProfile(
                key="custom",
                base_url=server.base_url,
                model_prefix="custom/",
                api_key_env="",
                auth_required=True,
            ),
            api_key="sk-test-key-123",
        )

        async def collect():
            return [c.text async for c in provider.stream([], model="custom/m")]

        with pytest.raises(RuntimeError, match="redirects are refused"):
            asyncio.run(collect())
        completion = provider.complete([], model="custom/m")
    assert "redirects are refused" in (completion.error or "")


def test_provider_refuses_a_validation_failure_before_sending_the_key(monkeypatch) -> None:
    from app import config

    # Production mode: a private/loopback endpoint is refused outright.
    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    provider = providers.OpenAiCompatibleProvider(
        profile=providers.ProviderProfile(
            key="custom",
            base_url="https://127.0.0.1/v1",
            model_prefix="custom/",
            api_key_env="",
            auth_required=True,
        ),
        api_key="sk-test-key-123",
    )

    async def collect():
        return [c.text async for c in provider.stream([], model="custom/m")]

    with pytest.raises(providers.ProviderURLRejected):
        asyncio.run(collect())
    assert "refused" in (provider.complete([], model="custom/m").error or "")


def test_anthropic_provider_validates_and_streams(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)
    frames = (
        'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )

    def respond(record):
        return 200, "text/event-stream", frames.encode()

    with _ProviderServer(respond, 0) as server:
        provider = anthropic_provider.AnthropicProvider(
            api_key="sk-ant-test", base_url=server.base_url
        )

        async def collect():
            return [c.text async for c in provider.stream([], model="claude-x")]

        chunks = asyncio.run(collect())
    assert "".join(chunks) == "hi"


def test_model_catalog_validates_and_pins(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", True)

    def respond(record):
        return 200, "application/json", json.dumps({"data": [{"id": "m1"}]}).encode()

    with _ProviderServer(respond, 0) as server:
        models = model_catalog.list_models(
            "custom", "sk-key-123456", base_url=server.base_url, protocol="openai"
        )
    assert models == ["m1"]


def test_model_catalog_refuses_a_private_base_url_in_production(monkeypatch) -> None:
    from app import config

    monkeypatch.setattr(config, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False)
    with pytest.raises(model_catalog.ModelListError):
        model_catalog.list_models(
            "custom", "sk-key-123456", base_url="https://127.0.0.1/v1", protocol="openai"
        )


def test_dns_rebinding_between_validate_and_connect_is_blocked(monkeypatch) -> None:
    """Validate sees a public IP; the connect-time resolver sees a private one.

    Pinning means the connect uses the validated address and never asks DNS again,
    so the second answer cannot redirect the request to the private IP.
    """
    calls = {"n": 0}

    def flipping_getaddrinfo(*_args, **_kwargs):
        calls["n"] += 1
        address = "93.184.216.34" if calls["n"] == 1 else "10.0.0.5"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    monkeypatch.setattr(socket, "getaddrinfo", flipping_getaddrinfo)
    validated = url_guard.validate_url("https://rebind.example/v1")
    assert validated.addresses == ("93.184.216.34",)

    connected: list[tuple[str, int]] = []
    inner = _RecordingSyncBackend()
    inner.connect_tcp = lambda host, port, **k: (  # type: ignore[method-assign]
        connected.append((host, port)) or object()
    )
    backend = url_guard.PinnedBackend(
        {url_guard.pin_key(validated.host, validated.port): validated.addresses},
        inner=inner,
    )
    backend.connect_tcp("rebind.example", 443)
    assert connected == [("93.184.216.34", 443)]
    assert calls["n"] == 1, "a pinned connect must not resolve the name again"
