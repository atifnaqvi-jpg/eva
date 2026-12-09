"""OPS-16 — `/metrics` is reachable on a loopback-only listener, and only there.

R1 (= A) resolved *where* an unauthenticated scrape endpoint lives: a dedicated Caddy
site on `127.0.0.1:8081` proxying only `/metrics` and `/health`, published loopback-only
by compose, with the public `:80` site untouched.

The suite calls the ASGI app in-process, so it structurally cannot see Caddy. These
tests therefore split the evidence:

* **Routing contract** is read out of the real `caddy/Caddyfile` and `compose.yaml`. A
  regression guard, because the listener is the access control — a later edit that
  blanket-proxies, or publishes on `0.0.0.0`, would quietly widen the trust boundary and
  nothing else in the suite would notice.
* **Live probe** drives both listeners only when the stack is up. It is skipped, with a
  stated reason, when it is not, and the registry row records the status/byte-count
  probe separately. Skip is honest and visible (never a pass pretending to be one).
"""

import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from prometheus_text import assert_conforms

REPO = Path(__file__).resolve().parents[1]
CADDYFILE = REPO / "caddy" / "Caddyfile"
COMPOSE = REPO / "compose.yaml"

INTERNAL_PORT = 8081


# --------------------------------------------------------------------------- #
# The Caddyfile contract
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def caddyfile() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def directives(caddyfile: str) -> str:
    """The Caddyfile with comment-only lines removed.

    The prose above the `:8081` block *names* `/metrics` to explain why it lives there;
    a comment is not a route, so the routing assertions run on directives only.
    """
    return "\n".join(
        line for line in caddyfile.splitlines() if not line.lstrip().startswith("#")
    )


@pytest.fixture(scope="module")
def public_site(directives: str) -> str:
    """The `:80`/TLS site block, everything before the `:8081` listener."""
    public, sep, _ = directives.partition(":8081 {")
    assert sep, "the internal :8081 listener is missing (OPS-16)"
    return public


@pytest.fixture(scope="module")
def internal_site(directives: str) -> str:
    _, sep, internal = directives.partition(":8081 {")
    assert sep, "the internal :8081 listener is missing (OPS-16)"
    return internal


def test_internal_listener_binds_8081(internal_site: str) -> None:
    """The site address is the container's interface, so a published port can reach it."""
    assert internal_site, "no :8081 content"


def test_internal_listener_routes_metrics_and_health(internal_site: str) -> None:
    assert re.search(r"path\s+/metrics\s+/health", internal_site), (
        "the :8081 listener must name /metrics and /health as its matcher"
    )
    assert "reverse_proxy api:8000" in internal_site


def test_internal_listener_is_not_a_blanket_proxy(internal_site: str) -> None:
    """Every non-scrape path must be refused, or the whole admin API leaks here.

    A lone `reverse_proxy api:8000` with no matcher would make `/api/v1/*` reachable,
    unauthenticated, on a listener whose only control is that it is on loopback.
    """
    assert "respond" in internal_site and "404" in internal_site, (
        "the :8081 listener needs an explicit catch-all refusal"
    )
    # The matcher itself must list exactly the two scrape paths, not a wildcard.
    matcher = re.search(r"@\w+\s+path\s+([^\n]+)", internal_site)
    assert matcher is not None
    paths = matcher.group(1).split()
    assert sorted(paths) == ["/health", "/metrics"], paths


def test_public_site_still_refuses_metrics(public_site: str) -> None:
    """The public `:80` site must not gain a `/metrics` handle (R1 = A)."""
    assert "/metrics" not in public_site
    assert "handle /api/*" in public_site


# --------------------------------------------------------------------------- #
# The compose contract: loopback publish only
# --------------------------------------------------------------------------- #


def test_compose_publishes_internal_port_on_loopback_only() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert f'"{INTERNAL_PORT}:{INTERNAL_PORT}"' not in text, (
        "8081 must be published on 127.0.0.1, not on every interface"
    )
    assert f"127.0.0.1:{INTERNAL_PORT}:{INTERNAL_PORT}" in text, (
        "the internal scrape listener must be published on host loopback"
    )


def test_compose_public_ports_are_unchanged() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert '"80:80"' in text and '"443:443"' in text


# --------------------------------------------------------------------------- #
# Live probe (skipped, with a reason, when the stack is not running)
# --------------------------------------------------------------------------- #


def _get(url: str, *, timeout: float = 5.0) -> tuple[int, bytes]:
    """A GET returning (status, body) for any HTTP status; connection errors raise."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:  # a 404 is a real answer, not a failure
        return error.code, error.read()


def _public_origin() -> str:
    return os.environ.get("EVA_PUBLIC_ORIGIN", "http://127.0.0.1")


def _internal_origin() -> str:
    return os.environ.get("EVA_INTERNAL_ORIGIN", f"http://127.0.0.1:{INTERNAL_PORT}")


def _stack_up(origin: str) -> bool:
    try:
        _get(f"{origin}/health")
        return True
    except (urllib.error.URLError, ConnectionError, OSError):
        return False


@pytest.mark.skipif(
    not _stack_up(_internal_origin()),
    reason=(
        "live scrape needs the compose stack with the :8081 listener published; "
        "the routing contract is covered by the Caddyfile/compose tests above and the "
        "registry row records the status/byte-count probe"
    ),
)
def test_internal_listener_serves_parseable_exposition() -> None:
    status, body = _get(f"{_internal_origin()}/metrics")
    assert status == 200, status
    families = assert_conforms(body.decode("utf-8"))
    # Not just any text: a scrape target that carries no request counter is empty.
    assert "eva_http_requests_total" in families
    assert any(
        sample["labels"]  # at least one labelled series, i.e. a real request counted
        for sample in families["eva_http_requests_total"]["samples"]
    )


@pytest.mark.skipif(
    not _stack_up(_internal_origin()),
    reason="live scrape needs the compose stack",
)
def test_internal_listener_refuses_the_admin_api() -> None:
    """The listener is not a blanket proxy: `/api/v1/*` must be refused there."""
    status, _ = _get(f"{_internal_origin()}/api/v1/bots")
    assert status == 404, status


@pytest.mark.skipif(
    not _stack_up(_public_origin()),
    reason="live public probe needs the compose stack",
)
def test_public_origin_still_404s_metrics() -> None:
    status, _ = _get(f"{_public_origin()}/metrics")
    assert status == 404, status
