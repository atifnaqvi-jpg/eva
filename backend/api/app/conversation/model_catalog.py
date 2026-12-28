"""Which model ids a provider offers, read with the tenant's own key (2026-12-25).

The listing is a provider call made server-side: the key never returns to the
browser, and the dashboard only ever sees the ids. OpenAI-compatible providers
answer ``GET {base}/models`` with ``{"data": [{"id": ...}]}``; Anthropic answers
``GET /v1/models`` with the same ``data[].id`` shape.
"""

from __future__ import annotations

import httpx

from app.conversation.anthropic_provider import ANTHROPIC_VERSION
from app.conversation.providers import pinned_pins
from app.security import url_guard

TIMEOUT = 15.0

OPENAI_COMPATIBLE_BASE_URLS = {
    "ollama_cloud": "https://ollama.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "openai": "https://api.openai.com/v1",
}


class ModelListError(RuntimeError):
    """A provider's model list could not be read.

    ``code`` is ``provider_error`` (the provider answered but not with a list) or
    ``provider_unreachable`` (no answer at all). The message is the provider's own
    status text, capped, and safe to show the owner.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _ids_from_payload(payload: object) -> list[str]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise ModelListError("provider_error", "the provider did not return a model list")
    ids: list[str] = []
    for item in data:
        if isinstance(item, dict):
            model_id = item.get("id") or item.get("name")
            if isinstance(model_id, str) and model_id:
                ids.append(model_id)
    # Sorted and de-duplicated so the dropdown order is stable across calls.
    return sorted(dict.fromkeys(ids), key=str.lower)


def _anthropic_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + "/models?limit=1000"
    return base + "/v1/models?limit=1000"


def list_models(
    provider: str,
    api_key: str,
    *,
    base_url: str | None = None,
    protocol: str | None = None,
) -> list[str]:
    """Return the model ids the provider offers, or raise ``ModelListError``."""
    if provider == "anthropic" or (provider == "custom" and protocol == "anthropic"):
        url = _anthropic_url(base_url or "https://api.anthropic.com")
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "accept": "application/json",
        }
    else:
        base = base_url if provider == "custom" else OPENAI_COMPATIBLE_BASE_URLS.get(provider)
        if not base:
            raise ModelListError("provider_error", f"no base URL is configured for {provider}")
        url = base.rstrip("/") + "/models"
        headers = {"accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    try:
        validated = url_guard.validate_llm_base_url(url)
    except url_guard.URLRejected as exc:
        raise ModelListError("provider_error", f"{provider} base URL refused: {exc}") from None
    try:
        transport = url_guard.pinned_transport(pinned_pins(validated))
        with httpx.Client(
            transport=transport, follow_redirects=False, trust_env=False, timeout=TIMEOUT
        ) as client:
            response = client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise ModelListError(
            "provider_unreachable", f"could not reach {provider}: {type(exc).__name__}"
        ) from None
    if 300 <= response.status_code < 400:
        raise ModelListError(
            "provider_error", f"{provider} redirected; redirects are refused"
        )
    if response.status_code >= 400:
        detail = response.text[:200].replace("\n", " ").strip()
        raise ModelListError(
            "provider_error",
            f"{provider} returned HTTP {response.status_code}: {detail}".strip(),
        )
    try:
        payload = response.json()
    except ValueError:
        raise ModelListError(
            "provider_error", f"{provider} returned a non-JSON response"
        ) from None
    return _ids_from_payload(payload)
