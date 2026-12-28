"""SEC H1: one SSRF guard for webhooks and the crawler, with pinned connects.

What these tests protect:

* every resolved address must be globally routable — ``100.64.0.0/10`` and NAT64
  ``64:ff9b::/96`` wrap private targets while looking public to ``is_private``
* all DNS answers are checked, not just the first
* the connection goes to the validated IP with the original Host header, and never
  re-resolves the name (DNS rebinding between check and connect)
* the crawler re-validates every redirect hop and refuses a public->private jump,
  including for robots.txt
"""

import asyncio
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpcore
import httpx
import pytest

from app.security import url_guard


# --- validation table ------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://100.64.0.1/",
        "http://100.112.196.48/",
        "http://[::ffff:127.0.0.1]/",
        "http://[64:ff9b::a9fe:a9fe]/",
        "http://[::1]/",
        "http://0.0.0.0/",
        "http://192.168.1.10/",
    ],
)
def test_non_globally_routable_addresses_are_rejected(url: str) -> None:
    with pytest.raises(url_guard.URLRejected):
        url_guard.validate_url(url, resolve=False)


@pytest.mark.parametrize(
    "url",
    [
        "http://8.8.8.8/",
        "https://93.184.216.34/",
        "http://[2001:4860:4860::8888]/",
    ],
)
def test_public_addresses_are_allowed(url: str) -> None:
    validated = url_guard.validate_url(url, resolve=False)
    assert validated.host == validated.url.split("/")[2].strip("[]")


def test_nat64_public_embedded_ipv4_is_allowed() -> None:
    """NAT64 is only refused when the embedded IPv4 is refused."""
    validated = url_guard.validate_url("http://[64:ff9b::808:808]/", resolve=False)
    assert validated.addresses == ("64:ff9b::808:808",)


def test_all_dns_answers_are_checked_and_a_mixed_answer_set_is_refused(
    monkeypatch,
) -> None:
    """One public and one private answer must be a refusal, not a coin flip."""
    answers = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80)),
    ]

    def fake_getaddrinfo(*_args, **_kwargs):
        return answers

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(url_guard.URLRejected):
        url_guard.validate_url("http://mixed.example/page")


def test_all_public_dns_answers_allow_a_public_name(monkeypatch) -> None:
    answers = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answers)

    validated = url_guard.validate_url("http://public.example/page")

    assert set(validated.addresses) == {"93.184.216.34", "8.8.8.8"}


def test_webhooks_validate_url_delegates_to_the_guard() -> None:
    from app.handover import webhooks

    for url in (
        "http://100.64.0.1/",
        "http://100.112.196.48/",
        "http://[64:ff9b::a9fe:a9fe]/",
        "http://[::ffff:127.0.0.1]/",
    ):
        with pytest.raises(webhooks.WebhookURLRejected):
            webhooks.validate_url(url)

    # The explicit test/operator escape hatch still works for a loopback receiver.
    assert webhooks.validate_url(
        "http://127.0.0.1:8080/hook", allow_private=True
    ).startswith("http://127.0.0.1")


# --- pinned connect does not re-resolve -----------------------------------


class _Listener:
    def __init__(self) -> None:
        self.requested: list[str] = []
        listener = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                listener.requested.append(self.headers.get("Host", ""))
                body = b"<html>ok</html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:  # noqa: ANN002
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_Listener":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN002
        self.server.shutdown()
        self.server.server_close()


def test_pinned_stream_connects_to_the_validated_ip_without_dns(monkeypatch) -> None:
    with _Listener() as listener:
        validated = url_guard.validate_url(
            f"http://127.0.0.1:{listener.port}/",
            allow_private=True,
            allowed_ports=None,
        )

        def must_not_resolve(*_args, **_kwargs):
            raise AssertionError("pinned_stream must not call getaddrinfo")

        monkeypatch.setattr(socket, "getaddrinfo", must_not_resolve)
        sock = url_guard.pinned_stream(validated, timeout=2)
        try:
            assert sock.fileno() != -1
            sock.sendall(
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{listener.port}\r\nConnection: close\r\n\r\n".encode()
            )
            data = sock.recv(1024)
            assert b"200 OK" in data
        finally:
            sock.close()


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,  # noqa: ANN001
    ):
        self.connected.append((host, port))
        return object()

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):  # noqa: ANN001
        raise AssertionError("unix socket must not be used")

    async def sleep(self, seconds: float) -> None:
        return None


def test_pinned_backend_connects_to_the_pinned_ip_not_the_hostname(monkeypatch) -> None:
    inner = _RecordingBackend()
    backend = url_guard.PinnedAsyncBackend(
        {("public.test", 80): ("93.184.216.34",)}, inner=inner
    )

    def must_not_resolve(*_args, **_kwargs):
        raise AssertionError("pinned connect must not call getaddrinfo")

    monkeypatch.setattr(socket, "getaddrinfo", must_not_resolve)
    asyncio.run(backend.connect_tcp("public.test", 80))

    assert inner.connected == [("93.184.216.34", 80)]


def test_pinned_transport_keeps_the_original_host_header(monkeypatch) -> None:
    """The URL is not rewritten to the IP: Host (and TLS SNI) stay the real name."""
    with _Listener() as listener:
        pins = {("public.test", listener.port): ("127.0.0.1",)}

        def must_not_resolve(*_args, **_kwargs):
            raise AssertionError("pinned transport must not resolve public.test")

        monkeypatch.setattr(socket, "getaddrinfo", must_not_resolve)

        async def run() -> httpx.Response:
            transport = url_guard.pinned_async_transport(pins)
            async with httpx.AsyncClient(
                transport=transport, follow_redirects=False, trust_env=False
            ) as client:
                return await client.get(f"http://public.test:{listener.port}/page")

        response = asyncio.run(run())

    assert response.status_code == 200
    assert listener.requested == [f"public.test:{listener.port}"]


# --- crawler redirect handling --------------------------------------------


def _mock_crawler(monkeypatch, handler, seen: list[str]) -> httpx.AsyncClient:
    from app.security import url_guard as guard

    table = {
        "public.test": ("93.184.216.34",),
        "public2.test": ("93.184.216.35",),
        "private.test": ("10.0.0.5",),
    }

    def fake_resolve(host: str, port: int) -> tuple[str, ...]:
        if host in table:
            return table[host]
        if host == "169.254.169.254":
            return (host,)
        raise guard.URLRejected(f"could not resolve host: {host}")

    monkeypatch.setattr(guard, "resolve_host", fake_resolve)
    monkeypatch.setattr("app.ingestion.crawler.REQUEST_DELAY_SECONDS", 0)

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    return httpx.AsyncClient(
        transport=httpx.MockTransport(recording),
        follow_redirects=True,
        trust_env=False,
    )



def _html_response() -> httpx.Response:
    return httpx.Response(
        200,
        text="<html><body><h1>Page</h1></body></html>",
        headers={"Content-Type": "text/html; charset=utf-8"},
    )


def test_crawler_refuses_a_redirect_from_public_to_private(monkeypatch) -> None:
    from app.ingestion.crawler import crawl

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.host == "public.test":
            return httpx.Response(302, headers={"Location": "http://private.test/secret"})
        return _html_response()

    client = _mock_crawler(monkeypatch, handler, seen)
    try:
        result = asyncio.run(crawl("http://public.test/", client=client))
    finally:
        asyncio.run(client.aclose())

    assert result.pages == []
    assert all("private.test" not in url for url in seen)
    assert dict(result.skipped).get("http://public.test/") == "url-rejected"


def test_crawler_allows_a_redirect_from_public_to_public(monkeypatch) -> None:
    from app.ingestion.crawler import crawl

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.host == "public.test" and request.url.path == "/":
            return httpx.Response(302, headers={"Location": "http://public2.test/home"})
        if request.url.host == "public2.test" and request.url.path == "/home":
            return _html_response()
        return httpx.Response(404)

    client = _mock_crawler(monkeypatch, handler, seen)
    try:
        result = asyncio.run(crawl("http://public.test/", client=client))
    finally:
        asyncio.run(client.aclose())

    assert [p.url for p in result.pages] == ["http://public2.test/home"]
    assert "http://public2.test/home" in seen


def test_crawler_refuses_a_redirect_to_the_metadata_service(monkeypatch) -> None:
    from app.ingestion.crawler import crawl

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

    client = _mock_crawler(monkeypatch, handler, seen)
    try:
        result = asyncio.run(crawl("http://public.test/", client=client))
    finally:
        asyncio.run(client.aclose())

    assert result.pages == []
    assert all("169.254.169.254" not in url for url in seen)
    assert dict(result.skipped).get("http://public.test/") == "url-rejected"


def test_crawler_refuses_a_robots_txt_redirect_to_a_private_host(monkeypatch) -> None:
    from app.ingestion.crawler import crawl

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(302, headers={"Location": "http://private.test/robots.txt"})
        return _html_response()

    client = _mock_crawler(monkeypatch, handler, seen)
    try:
        result = asyncio.run(crawl("http://public.test/", client=client))
    finally:
        asyncio.run(client.aclose())

    assert result.pages == []
    assert all("private.test" not in url for url in seen)
    assert dict(result.skipped).get("http://public.test/") == "robots-disallow"


def test_crawl_job_rejects_a_non_public_url_before_calling_crawl(monkeypatch) -> None:
    import worker.crawl_job as job

    called: list[tuple] = []

    async def fake_crawl(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("crawl() must not be called for a rejected URL")

    monkeypatch.setattr(job, "crawl", fake_crawl)
    result = asyncio.run(
        job.crawl_source(
            {}, str(uuid.uuid4()), str(uuid.uuid4()), "http://169.254.169.254/"
        )
    )

    assert result["skipped"] == [("http://169.254.169.254/", "url-rejected")]
    assert called == []
