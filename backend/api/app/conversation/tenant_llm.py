"""The tenant's chosen model: resolution for a turn (2026-12-25, operator ruling).

A tenant may save their own provider key(s) and choose a provider + model. That
choice is stored in ``tenants.settings -> llm`` (the schema is frozen, §16.1) and
resolved here on every turn:

* no chosen primary -> return None, and the caller uses the platform's existing
  ``default_provider()`` chain exactly as before;
* chosen primary -> build a provider bound to the tenant's own key and the chosen
  model string; if the tenant set a fallback, wrap both in a FallbackChain;
* if no fallback is set and the primary fails, the turn degrades to the
  "trouble answering" message + handover. This is the operator's ruling
  (2026-12-25): the platform's key is **not** a silent fallback for a tenant who
  configured their own model.

The model string stored on messages / cache scope keeps the ``provider/model``
shape of ``LLM_DEFAULT_MODEL`` (``openai/gpt-4o-mini``, ``custom/llama-3``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.conversation.anthropic_provider import AnthropicProvider
from app.conversation.llm import LlmProvider, UnconfiguredProvider
from app.conversation.providers import (
    PROFILES,
    OpenAiCompatibleProvider,
    ProviderURLRejected,
    ProviderProfile,
    validate_provider_base_url,
)
from app.conversation.resilience import FallbackChain
from app.security import vault

logger = logging.getLogger(__name__)

TENANT_PROVIDERS = ("ollama_cloud", "deepseek", "openai", "anthropic", "custom")


@dataclass
class PinnedModelProvider:
    """A provider bound to one model string.

    ``FallbackChain`` hands one ``model`` string to every link; a tenant's primary
    and fallback use different model strings, so each link is wrapped with the
    model it should receive. ``key`` is what chunk attribution and
    ``provider_outcomes`` see: the provider's own key unless the link is a
    same-provider fallback (then it is suffixed so the two are distinguishable).
    """

    inner: LlmProvider
    model: str
    key_override: str | None = None

    @property
    def key(self) -> str:
        if self.key_override:
            return self.key_override
        return getattr(self.inner, "key", "provider")

    def stream(self, messages, *, model: str | None = None, max_tokens: int = 1024):
        return self.inner.stream(messages, model=self.model, max_tokens=max_tokens)

    def complete(self, messages, *, model: str | None = None, max_tokens: int = 1024):
        return self.inner.complete(messages, model=self.model, max_tokens=max_tokens)


def llm_block(tenant_settings: Any) -> dict:
    """The ``llm`` block of a tenant's settings, or an empty dict."""
    if not isinstance(tenant_settings, dict):
        return {}
    block = tenant_settings.get("llm")
    return block if isinstance(block, dict) else {}


def model_string(provider: str, model: str) -> str:
    return f"{provider}/{model}"


def _credential_reference(session: Session, tenant_id: UUID, provider: str) -> str | None:
    return session.execute(
        text(
            "SELECT key_reference FROM api_credentials"
            " WHERE tenant_id = :tenant_id AND provider = :provider"
            " ORDER BY created_at DESC LIMIT 1"
        ),
        {"tenant_id": str(tenant_id), "provider": provider},
    ).scalar()


def _api_key(session: Session, tenant_id: UUID, provider: str) -> str | None:
    reference = _credential_reference(session, tenant_id, provider)
    if not reference:
        return None
    try:
        return vault.get(reference)
    except vault.VaultError:
        logger.warning("could not read the %s credential for tenant %s", provider, tenant_id)
        return None


def _built_provider(
    session: Session, tenant_id: UUID, provider: str, block: dict
) -> LlmProvider | None:
    if provider == "custom":
        custom = block.get("custom") or {}
        base_url = str(custom.get("base_url") or "").strip()
        if not base_url:
            return None
        # Re-validate the stored base URL before constructing anything (and before
        # the tenant's key is read into a header). The adapters also validate on
        # every request; doing it here makes a tenant whose endpoint has started
        # resolving to a private address degrade cleanly rather than build a
        # provider that can only fail later.
        try:
            validate_provider_base_url(base_url)
        except ProviderURLRejected as exc:
            logger.warning(
                "refusing tenant %s custom LLM base_url: %s", tenant_id, exc
            )
            return None
        protocol = str(custom.get("protocol") or "openai")
        key = _api_key(session, tenant_id, "custom") or ""
        if protocol == "anthropic":
            return AnthropicProvider(
                api_key=key,
                base_url=base_url,
                key="custom",
                model_prefix="custom/",
            )
        return OpenAiCompatibleProvider(
            profile=ProviderProfile(
                key="custom",
                base_url=base_url,
                model_prefix="custom/",
                api_key_env="",
                auth_required=bool(key),
            ),
            api_key=key,
        )
    if provider == "anthropic":
        key = _api_key(session, tenant_id, "anthropic")
        if not key:
            return None
        return AnthropicProvider(api_key=key)
    profile = PROFILES.get(provider)
    if profile is None:
        return None
    key = _api_key(session, tenant_id, provider)
    if not key:
        return None
    return OpenAiCompatibleProvider(profile=profile, api_key=key)


def _route(
    session: Session, tenant_id: UUID, provider: str, model: str, block: dict
) -> PinnedModelProvider | None:
    inner = _built_provider(session, tenant_id, provider, block)
    if inner is None:
        return None
    return PinnedModelProvider(inner=inner, model=model_string(provider, model))


def resolve(
    session: Session, tenant_id: UUID, tenant_settings: Any
) -> tuple[LlmProvider, str] | None:
    """The tenant's provider chain and chosen model, or None for the platform default."""
    block = llm_block(tenant_settings)
    primary = block.get("primary")
    if not isinstance(primary, dict):
        return None
    provider_name = str(primary.get("provider") or "")
    model = str(primary.get("model") or "").strip()
    if provider_name not in TENANT_PROVIDERS or not model:
        logger.warning(
            "ignoring an invalid tenant llm selection for tenant %s", tenant_id
        )
        return None

    primary_route = _route(session, tenant_id, provider_name, model, block)
    routes: list[PinnedModelProvider] = []
    if primary_route is not None:
        routes.append(primary_route)

    fallback = block.get("fallback")
    if isinstance(fallback, dict):
        fb_provider = str(fallback.get("provider") or "")
        fb_model = str(fallback.get("model") or "").strip()
        if fb_provider in TENANT_PROVIDERS and fb_model:
            fb_route = _route(session, tenant_id, fb_provider, fb_model, block)
            if fb_route is not None:
                # Same provider twice: give the fallback link its own breaker key
                # and a distinct attribution, or a fallback answer would look like
                # the first choice and could be cached as one.
                if fb_provider == provider_name or fb_route.key == provider_name:
                    fb_route = PinnedModelProvider(
                        inner=fb_route.inner,
                        model=fb_route.model,
                        key_override=f"{fb_provider}:fallback",
                    )
                routes.append(fb_route)

    chosen = model_string(provider_name, model)
    if not routes:
        # A selection with no usable credential (the key was removed, or the
        # custom endpoint is gone): degrade rather than silently use the platform.
        return UnconfiguredProvider(reason="tenant_provider_unavailable"), chosen
    if len(routes) == 1:
        return routes[0], chosen
    return FallbackChain(providers=routes), chosen
