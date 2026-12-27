"""Signed webhook notifications (R44, HAND-06, §17.5).

A webhook is the tenant telling this platform to make an outbound HTTP request to an
address they choose, from inside our network. That sentence is the whole security
problem, and it drives three decisions here:

* **The signing secret is generated server-side and stored in the vault** (SEC-03),
  never accepted from the client and never returned by an API. A tenant-supplied
  secret would let a caller sign as another tenant, and a returned secret defeats the
  point of signing.
* **The URL is validated before every send, not only at creation.** DNS is mutable:
  a hostname that resolved to a public address when the webhook was created can
  resolve to ``169.254.169.254`` an hour later. Checking at creation alone is a
  time-of-check/time-of-use hole.
* **Redirects are not followed.** A permitted URL that 302s to a private address
  would otherwise bypass the check, and the check is the only guard.

Delivery mirrors ``channels.EmailChannel``: a failure is a value, not an exception.
The visitor has already been told a human is coming, so a dead webhook endpoint must
never turn into an error they see or a lost handover row.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import queue
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from app.observability import logs as obs_logs
from app.security import url_guard

logger = logging.getLogger(__name__)

EVENTS = ("conversation.created", "handover.created")

# The signature scheme. Sent as a header so a receiver knows how to verify without
# guessing, and versioned so a future scheme does not silently break existing ones.
SIGNATURE_HEADER = "X-Eva-Signature"
SIGNATURE_VERSION = "v1"
TIMESTAMP_HEADER = "X-Eva-Timestamp"
EVENT_HEADER = "X-Eva-Event"

# A receiver that hangs must not hold a delivery thread forever. Webhooks run off the
# request path, but an unbounded socket would still leak a thread per delivery.
TIMEOUT_SECONDS = 10.0

# Ports allowed on an outbound webhook. A webhook is an HTTP endpoint; permitting
# arbitrary ports invites SMTP/Redis/Postgres probing from inside the network.
ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})

# Off-request-path delivery is best-effort. A fixed worker count stops a burst of
# slow tenant endpoints from creating a thread per event, and the bounded backlog
# keeps memory use flat. Admission also reserves a per-tenant slot so one tenant
# cannot fill the queue and starve every other tenant.
MAX_DELIVERY_WORKERS = 4
MAX_DELIVERY_BACKLOG = 100
MAX_DELIVERIES_PER_TENANT = 2


class WebhookURLRejected(ValueError):
    """The URL is not a permissible webhook target."""


@dataclass(frozen=True)
class Delivery:
    ok: bool
    status: int | None = None
    detail: str = ""


def secret_reference(tenant_id: uuid.UUID, webhook_id: uuid.UUID) -> str:
    """Where the signing secret lives in the vault.

    Deliberately *not* keyed by URL or by an incrementing id: rotating a webhook means
    deleting one row and creating another, and the reference must not collide with a
    previous secret for a different endpoint.
    """
    return f"{tenant_id}/webhook-{webhook_id}.age"


def generate_secret() -> str:
    """32 bytes of entropy, hex-encoded.

    HMAC key length beyond the hash block size buys nothing, so 32 bytes is the
    ceiling rather than an arbitrary choice.
    """
    return secrets.token_hex(32)


def sign(secret: str, *, timestamp: str, body: bytes) -> str:
    """``v1=<hex hmac-sha256 over "timestamp.body">``.

    The timestamp is inside the signed material so a captured request cannot be
    replayed with a fresh timestamp: the receiver checks the timestamp is recent and
    that the signature covers the one it received.
    """
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"{SIGNATURE_VERSION}={mac.hexdigest()}"


def verify(
    secret: str,
    *,
    timestamp: str,
    body: bytes,
    signature: str,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> bool:
    """Receiver-side check. Exported so tests verify the *documented* scheme.

    Kept in the same module as ``sign`` on purpose: a verifier written from a prose
    description is how signing schemes drift apart.
    """
    try:
        sent = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs((now if now is not None else int(time.time())) - sent) > tolerance_seconds:
        return False
    expected = sign(secret, timestamp=timestamp, body=body)
    return hmac.compare_digest(expected, signature)


def _validated_url(
    url: str, *, resolve: bool = True, allow_private: bool = False
) -> url_guard.ValidatedURL:
    try:
        return url_guard.validate_url(
            url,
            resolve=resolve,
            allow_private=allow_private,
            allowed_ports=ALLOWED_PORTS,
        )
    except url_guard.URLRejected as exc:
        raise WebhookURLRejected(str(exc)) from exc


def validate_url(url: str, *, resolve: bool = True, allow_private: bool = False) -> str:
    """Return the URL, or raise ``WebhookURLRejected`` with a reason.

    Delegates to ``app.security.url_guard`` (S5) so the webhook, the crawler and
    the custom LLM endpoint share one rule set: ``is_global`` addresses only, with
    CGNAT/tailnet ``100.64.0.0/10`` and NAT64 ``64:ff9b::/96`` refused explicitly.

    ``resolve=False`` skips DNS (used at creation time, where a transient resolver
    failure should not reject a legitimate endpoint), but every *send* resolves.

    ``allow_private`` exists for tests and local verification, where the receiving
    endpoint is on the compose network. It is read from
    ``config.WEBHOOK_ALLOW_PRIVATE_HOSTS``, which defaults to *false*; turning it on
    disables the SSRF guard and must never be set in a deployment that accepts
    tenant-supplied webhook URLs.
    """
    _validated_url(url, resolve=resolve, allow_private=allow_private)
    return url


def _same_address(peer: str, expected: str) -> bool:
    try:
        return ipaddress.ip_address(peer.split("%", 1)[0]) == ipaddress.ip_address(expected)
    except ValueError:
        return False


def _connect_validated(
    validated: url_guard.ValidatedURL, address: str, *, timeout: float
) -> socket.socket:
    """Connect to one validated IP and confirm the connected peer before sending."""
    ip = ipaddress.ip_address(address)
    sock = socket.socket(
        socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM
    )
    sock.settimeout(timeout)
    try:
        sock.connect((address, validated.port))
        peer = sock.getpeername()[0]
        if not _same_address(peer, address):
            raise OSError(
                f"connected peer {peer} does not match validated address {address}"
            )
    except BaseException:
        sock.close()
        raise
    return sock


def _http_connection_class(validated: url_guard.ValidatedURL, address: str):
    class _Connection(http.client.HTTPConnection):
        def connect(self) -> None:
            timeout = (
                self.timeout
                if isinstance(self.timeout, (int, float))
                else TIMEOUT_SECONDS
            )
            self.sock = _connect_validated(validated, address, timeout=timeout)

    return _Connection


def _https_connection_class(validated: url_guard.ValidatedURL, address: str):
    class _Connection(http.client.HTTPSConnection):
        def connect(self) -> None:
            timeout = (
                self.timeout
                if isinstance(self.timeout, (int, float))
                else TIMEOUT_SECONDS
            )
            sock = _connect_validated(validated, address, timeout=timeout)
            try:
                # Original hostname stays for TLS SNI and certificate verification
                # even though the TCP socket went to a validated IP literal.
                self.sock = self._context.wrap_socket(
                    sock, server_hostname=validated.host
                )
            except BaseException:
                sock.close()
                raise

    return _Connection


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, validated: url_guard.ValidatedURL, address: str) -> None:
        super().__init__()
        self._connection = _http_connection_class(validated, address)

    def http_open(self, req):  # noqa: ANN001, ANN201 - urllib handler signature
        return self.do_open(self._connection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, validated: url_guard.ValidatedURL, address: str) -> None:
        super().__init__()
        self._connection = _https_connection_class(validated, address)

    def https_open(self, req):  # noqa: ANN001, ANN201 - urllib handler signature
        return self.do_open(self._connection, req, context=self._context)


def deliver(
    *,
    url: str,
    secret: str,
    event: str,
    payload: dict,
    allow_private: bool = False,
) -> Delivery:
    """POST a signed event. Returns a ``Delivery``; never raises.

    ``validate_url`` is called here rather than trusted from the caller: this is the
    function that opens the socket, so it re-checks (same reasoning as
    ``vault._path_for``).
    """
    try:
        validated = _validated_url(url, allow_private=allow_private)
    except WebhookURLRejected as exc:
        logger.warning("webhook %s refused before send: %s", url, exc)
        return Delivery(ok=False, detail=f"rejected: {exc}")

    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "eva-webhooks/1",
            SIGNATURE_HEADER: sign(secret, timestamp=timestamp, body=body),
            TIMESTAMP_HEADER: timestamp,
            EVENT_HEADER: event,
        },
    )

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """A redirect is a way to reach an address ``validate_url`` refused."""

        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
            return None

    last_error: Exception | None = None
    for address in validated.addresses:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect,
            _PinnedHTTPHandler(validated, address),
            _PinnedHTTPSHandler(validated, address),
        )
        try:
            with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                return Delivery(
                    ok=True,
                    status=response.status,
                    detail=f"HTTP {response.status}",
                )
        except urllib.error.HTTPError as exc:
            # A 3xx arrives here too once redirect handling is disabled; distinguishing
            # it from a genuine 5xx matters when debugging a tenant's endpoint.
            return Delivery(ok=False, status=exc.code, detail=f"HTTP {exc.code}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # Connection-level failure to one validated address: fail over to the
            # next IP from the same resolution, never re-resolve the hostname.
            last_error = exc
            continue
    if last_error is None:
        return Delivery(ok=False, detail="rejected: no validated address")
    return Delivery(ok=False, detail=f"{type(last_error).__name__}: {last_error}")


def active_for(session, *, tenant_id: uuid.UUID, event: str) -> list[dict]:
    """Active webhooks of a tenant subscribed to ``event``.

    ``events`` is a Postgres array; the containment operator keeps the filter in the
    database rather than in Python, so a tenant with many webhooks does not pay for
    all of them on every event.
    """
    from sqlalchemy import text

    rows = session.execute(
        text(
            "SELECT id, url, secret_ref FROM webhooks"
            " WHERE tenant_id = :tenant_id AND active AND events @> ARRAY[:event]::text[]"
        ),
        {"tenant_id": str(tenant_id), "event": event},
    ).mappings().all()
    return [dict(row) for row in rows]


def emit(
    session,
    *,
    tenant_id: uuid.UUID,
    event: str,
    payload: dict,
    allow_private: bool = False,
) -> list[Delivery]:
    """Deliver one event to every subscribed webhook (HAND-06).

    Runs off the request path (see ``widget._notify``); a failure for one endpoint
    must not stop the others, so each is attempted independently.
    """
    from app.security import vault

    results: list[Delivery] = []
    for hook in active_for(session, tenant_id=tenant_id, event=event):
        try:
            secret = vault.get(hook["secret_ref"])
        except Exception:  # noqa: BLE001 - a missing secret must not break the rest
            logger.warning("webhook %s has no readable secret", hook["id"], exc_info=True)
            results.append(Delivery(ok=False, detail="secret unreadable"))
            continue
        results.append(
            deliver(
                url=hook["url"],
                secret=secret,
                event=event,
                payload=payload,
                allow_private=allow_private,
            )
        )
    return results


@dataclass(frozen=True)
class _DeliveryJob:
    tenant_id: uuid.UUID
    event: str
    payload: dict
    allow_private: bool
    context: contextvars.Context


def _deliver_job(job: _DeliveryJob) -> None:
    from app.db import session as db_session

    with db_session.tenant_session(job.tenant_id) as own:
        try:
            emit(
                own,
                tenant_id=job.tenant_id,
                event=job.event,
                payload=job.payload,
                allow_private=job.allow_private,
            )
        except Exception:  # noqa: BLE001 - a webhook never fails the caller
            logger.exception("webhook emission failed for %s", job.event)


class WebhookDeliveryPool:
    """Bounded daemon-worker pool with bounded queue and per-tenant admission.

    One job reserves one slot for its tenant until the job finishes, so a tenant
    with many slow endpoints cannot occupy the whole queue and starve others.
    Refusals are dropped with a warning rather than blocking the request path:
    webhook delivery is best-effort and must never delay the visitor.
    """

    def __init__(
        self,
        *,
        workers: int = MAX_DELIVERY_WORKERS,
        max_backlog: int = MAX_DELIVERY_BACKLOG,
        max_per_tenant: int = MAX_DELIVERIES_PER_TENANT,
    ) -> None:
        self._workers = max(1, int(workers))
        self._max_backlog = max(1, int(max_backlog))
        self._max_per_tenant = max(1, int(max_per_tenant))
        self._queue: queue.Queue[_DeliveryJob | None] = queue.Queue(
            maxsize=self._max_backlog
        )
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._reserved: dict[uuid.UUID, int] = {}
        self._stopping = False

    def _start_workers_locked(self) -> None:
        if self._threads or self._stopping:
            return
        for index in range(self._workers):
            thread = threading.Thread(
                target=self._run_worker,
                name=f"webhook-worker-{index}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def submit(self, job: _DeliveryJob) -> bool:
        with self._lock:
            self._start_workers_locked()
            if self._stopping:
                logger.warning(
                    "webhook delivery dropped: pool stopping tenant=%s event=%s",
                    job.tenant_id,
                    job.event,
                )
                return False
            reserved = self._reserved.get(job.tenant_id, 0)
            if reserved >= self._max_per_tenant:
                logger.warning(
                    "webhook delivery dropped: tenant cap reached tenant=%s event=%s",
                    job.tenant_id,
                    job.event,
                )
                return False
            self._reserved[job.tenant_id] = reserved + 1
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                if reserved:
                    self._reserved[job.tenant_id] = reserved
                else:
                    self._reserved.pop(job.tenant_id, None)
                logger.warning(
                    "webhook delivery dropped: queue full tenant=%s event=%s",
                    job.tenant_id,
                    job.event,
                )
                return False
            return True

    def _release(self, tenant_id: uuid.UUID) -> None:
        with self._lock:
            count = self._reserved.get(tenant_id, 0) - 1
            if count <= 0:
                self._reserved.pop(tenant_id, None)
            else:
                self._reserved[tenant_id] = count

    def _run_worker(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stopping:
                    return
                continue
            try:
                if job is not None:
                    job.context.run(_deliver_job, job)
            except Exception:  # noqa: BLE001 - a worker must not die on one job
                logger.exception("webhook delivery worker failed")
            finally:
                self._queue.task_done()
                if job is not None:
                    self._release(job.tenant_id)

    def shutdown(self, *, timeout: float = 1.0) -> None:
        with self._lock:
            self._stopping = True
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout)


_pool_lock = threading.Lock()
_delivery_pool: WebhookDeliveryPool | None = None


def _get_delivery_pool() -> WebhookDeliveryPool:
    global _delivery_pool
    if _delivery_pool is None:
        with _pool_lock:
            if _delivery_pool is None:
                _delivery_pool = WebhookDeliveryPool()
    return _delivery_pool


def emit_async(
    *,
    tenant_id: uuid.UUID,
    event: str,
    payload: dict,
    allow_private: bool = False,
) -> None:
    """Deliver an event off the request path (HAND-06).

    Same shape as ``widget._notify`` and for the same reason: the visitor has already
    been answered, and a tenant endpoint that hangs for the full timeout must not
    hold their connection open. The job opens its own session because the caller's
    session is closed when its request returns.

    OPS-01: same reason as `widget._notify` — a worker thread starts with an empty
    context, and the emission line belongs to the conversation that caused it, so
    the request's log context is captured here and entered for the job.
    """
    job = _DeliveryJob(
        tenant_id=tenant_id,
        event=event,
        payload=payload,
        allow_private=allow_private,
        context=obs_logs.snapshot(),
    )
    _get_delivery_pool().submit(job)
