"""Tenant model selection, the custom endpoint, and provider model listing (2026-12-25).

Three surfaces, all admin-only:

* ``GET/PUT /settings/llm`` — the primary (and optional fallback) provider + model.
  Stored in ``tenants.settings -> llm`` (the §16.1 schema is frozen; a JSONB key is
  where the other per-tenant policy values already live).
* ``PUT/DELETE /settings/llm/custom`` — one tenant-supplied OpenAI- or
  Anthropic-compatible endpoint: display name, base URL, optional API key.
* ``POST /settings/credentials/{provider}/models`` — read the provider's model list
  with the tenant's saved key. The key never leaves the server.

The URL is the one tenant-supplied value that makes the server send a request, so it
goes through the shared SSRF guard (``app.security.url_guard.validate_llm_base_url``)
and is required to be https unless the guard is deliberately relaxed for tests.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import text

from app import config
from app.audit.service import Action, record
from app.auth.dependencies import RequireAdmin, ScopedSession
from app.conversation import model_catalog, tenant_llm
from app.security import url_guard, vault
from app.security.client_ip import client_ip

router = APIRouter(prefix="/settings", tags=["settings"])


class LlmChoice(BaseModel):
    provider: str
    model: str


class LlmCustomEndpoint(BaseModel):
    name: str
    base_url: str
    protocol: str


class LlmSettings(BaseModel):
    primary: LlmChoice | None
    fallback: LlmChoice | None
    custom: LlmCustomEndpoint | None
    platform_default: LlmChoice


class UpdateLlmSettingsRequest(BaseModel):
    primary: LlmChoice | None = None
    fallback: LlmChoice | None = None


class CustomEndpointRequest(BaseModel):
    name: str
    base_url: str
    protocol: str = "openai"
    api_key: str | None = None


class ModelListResponse(BaseModel):
    provider: str
    models: list[str]


def _error(code: str, message: str, http: int) -> HTTPException:
    return HTTPException(
        status_code=http, detail={"error": {"code": code, "message": message}}
    )


def _read_settings(session: ScopedSession, tenant_id) -> dict:
    value = session.execute(
        text("SELECT settings FROM tenants WHERE id = :t"), {"t": str(tenant_id)}
    ).scalar()
    return value if isinstance(value, dict) else {}


def _write_llm_block(session: ScopedSession, tenant_id, block: dict) -> None:
    """Replace only ``settings -> llm``, leaving the other blocks untouched."""
    session.execute(
        text(
            "UPDATE tenants SET settings = jsonb_set("
            "  coalesce(settings, '{}'::jsonb), '{llm}', CAST(:block AS jsonb), true"
            ") WHERE id = :t"
        ),
        {"block": json.dumps(block), "t": str(tenant_id)},
    )


def _platform_default() -> LlmChoice:
    provider, _, model = config.LLM_DEFAULT_MODEL.partition("/")
    if not model:
        return LlmChoice(provider="platform", model=config.LLM_DEFAULT_MODEL)
    return LlmChoice(provider=provider, model=model)


def _choice_or_none(value: object) -> LlmChoice | None:
    if not isinstance(value, dict):
        return None
    provider = str(value.get("provider") or "")
    model = str(value.get("model") or "")
    if not provider or not model:
        return None
    return LlmChoice(provider=provider, model=model)


def _custom_or_none(value: object) -> LlmCustomEndpoint | None:
    if not isinstance(value, dict):
        return None
    name = str(value.get("name") or "")
    base_url = str(value.get("base_url") or "")
    protocol = str(value.get("protocol") or "openai")
    if not base_url:
        return None
    return LlmCustomEndpoint(name=name, base_url=base_url, protocol=protocol)


def _response(block: dict) -> LlmSettings:
    return LlmSettings(
        primary=_choice_or_none(block.get("primary")),
        fallback=_choice_or_none(block.get("fallback")),
        custom=_custom_or_none(block.get("custom")),
        platform_default=_platform_default(),
    )


def _validate_choice(
    session: ScopedSession, tenant_id, choice: LlmChoice, block: dict
) -> dict:
    provider = choice.provider.strip()
    model = choice.model.strip()
    if provider not in tenant_llm.TENANT_PROVIDERS:
        raise _error(
            "unknown_provider",
            f"provider must be one of {list(tenant_llm.TENANT_PROVIDERS)}",
            status.HTTP_400_BAD_REQUEST,
        )
    if (
        not model
        or len(model) > 200
        or any(ch.isspace() or not ch.isprintable() for ch in model)
    ):
        raise _error(
            "invalid_model",
            "model must be a non-empty id without whitespace",
            status.HTTP_400_BAD_REQUEST,
        )
    if provider == "custom":
        custom = block.get("custom") or {}
        if not isinstance(custom, dict) or not custom.get("base_url"):
            raise _error(
                "custom_endpoint_missing",
                "configure a custom endpoint before selecting it",
                status.HTTP_400_BAD_REQUEST,
            )
    else:
        exists = session.execute(
            text(
                "SELECT 1 FROM api_credentials WHERE tenant_id = :t AND provider = :p"
            ),
            {"t": str(tenant_id), "p": provider},
        ).scalar()
        if exists is None:
            raise _error(
                "credential_missing",
                f"save a {provider} key before selecting its model",
                status.HTTP_400_BAD_REQUEST,
            )
    return {"provider": provider, "model": model}


@router.get("/llm", response_model=LlmSettings)
def get_llm_settings(user: RequireAdmin, session: ScopedSession) -> LlmSettings:
    block = tenant_llm.llm_block(_read_settings(session, user.tenant_id))
    return _response(block)


@router.put("/llm", response_model=LlmSettings)
def put_llm_settings(
    body: UpdateLlmSettingsRequest,
    request: Request,
    user: RequireAdmin,
    session: ScopedSession,
) -> LlmSettings:
    block = dict(tenant_llm.llm_block(_read_settings(session, user.tenant_id)))

    primary = (
        _validate_choice(session, user.tenant_id, body.primary, block)
        if body.primary is not None
        else None
    )
    fallback = (
        _validate_choice(session, user.tenant_id, body.fallback, block)
        if body.fallback is not None
        else None
    )
    if fallback is not None and primary is None:
        raise _error(
            "invalid_llm_settings",
            "a fallback model needs a primary model",
            status.HTTP_400_BAD_REQUEST,
        )

    block["primary"] = primary
    block["fallback"] = fallback
    _write_llm_block(session, user.tenant_id, block)
    record(
        session,
        tenant_id=user.tenant_id,
        actor_user_id=user.user_id,
        action=Action.TENANT_SETTINGS_UPDATED,
        entity_type="tenant",
        entity_id=user.tenant_id,
        detail={
            "llm_primary": f"{primary['provider']}/{primary['model']}" if primary else None,
            "llm_fallback": f"{fallback['provider']}/{fallback['model']}" if fallback else None,
        },
        ip=client_ip(request),
    )
    session.commit()
    return _response(block)


def _check_base_url(base_url: str) -> str:
    """Return the validated URL or raise a 400. Same guard as tenant webhook URLs."""
    try:
        url_guard.validate_llm_base_url(base_url)
    except url_guard.URLRejected as exc:
        raise _error("invalid_base_url", str(exc), status.HTTP_400_BAD_REQUEST) from None
    return base_url


def _store_key(
    session: ScopedSession,
    request: Request,
    user: RequireAdmin,
    provider: str,
    api_key: str,
) -> None:
    reference = vault.key_reference(user.tenant_id, provider)
    try:
        vault.put(reference, api_key)
    except vault.VaultError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": {"code": "vault_unavailable", "message": str(exc)}},
        ) from None
    updated = session.execute(
        text(
            "UPDATE api_credentials SET key_reference = :ref, created_at = now()"
            " WHERE tenant_id = :t AND provider = :p"
            " RETURNING provider, created_at"
        ),
        {"t": str(user.tenant_id), "p": provider, "ref": reference},
    ).mappings().first()
    if updated is None:
        session.execute(
            text(
                "INSERT INTO api_credentials (tenant_id, provider, key_reference)"
                " VALUES (:t, :p, :ref) RETURNING provider, created_at"
            ),
            {"t": str(user.tenant_id), "p": provider, "ref": reference},
        ).mappings().one()
    record(
        session,
        tenant_id=user.tenant_id,
        actor_user_id=user.user_id,
        action=Action.CREDENTIAL_SET,
        entity_type="api_credentials",
        detail={"provider": provider, "last4": api_key[-4:]},
        ip=client_ip(request),
    )


@router.put("/llm/custom", response_model=LlmSettings)
def put_custom_endpoint(
    body: CustomEndpointRequest,
    request: Request,
    user: RequireAdmin,
    session: ScopedSession,
) -> LlmSettings:
    name = body.name.strip()
    if not name or len(name) > 60 or any(not ch.isprintable() for ch in name):
        raise _error(
            "invalid_name",
            "display name must be 1-60 printable characters",
            status.HTTP_400_BAD_REQUEST,
        )
    protocol = body.protocol.strip().lower()
    if protocol not in ("openai", "anthropic"):
        raise _error(
            "invalid_protocol",
            "protocol must be openai or anthropic",
            status.HTTP_400_BAD_REQUEST,
        )
    base_url = _check_base_url(body.base_url.strip())

    block = dict(tenant_llm.llm_block(_read_settings(session, user.tenant_id)))
    previous = block.get("custom") or {}
    endpoint_changed = bool(previous) and (
        previous.get("base_url") != base_url or previous.get("protocol") != protocol
    )
    new_key = (body.api_key or "").strip()
    block["custom"] = {"name": name, "base_url": base_url, "protocol": protocol}
    _write_llm_block(session, user.tenant_id, block)

    if new_key:
        if len(new_key) < 8:
            raise _error(
                "invalid_api_key", "api_key is too short", status.HTTP_400_BAD_REQUEST
            )
        _store_key(session, request, user, "custom", new_key)
    elif endpoint_changed:
        # A stored BYOK key is bound to the endpoint it was entered for. Pointing
        # the custom endpoint at a new origin or protocol without re-entering the
        # key must never send that key to the new endpoint: erase it (row, vault
        # file, and any selection that used it) rather than leak it.
        _unbind_custom_credential(session, request, user, block)

    record(
        session,
        tenant_id=user.tenant_id,
        actor_user_id=user.user_id,
        action=Action.TENANT_SETTINGS_UPDATED,
        entity_type="tenant",
        entity_id=user.tenant_id,
        detail={"custom_endpoint": name, "custom_base_url": base_url, "protocol": protocol},
        ip=client_ip(request),
    )
    session.commit()
    return _response(block)


def _unbind_custom_credential(
    session: ScopedSession, request: Request, user: RequireAdmin, block: dict
) -> None:
    """Forget the stored custom key and any selection that depended on it."""
    for slot in ("primary", "fallback"):
        choice = block.get(slot)
        if isinstance(choice, dict) and choice.get("provider") == "custom":
            block[slot] = None
    _write_llm_block(session, user.tenant_id, block)
    rows = session.execute(
        text(
            "DELETE FROM api_credentials WHERE tenant_id = :t AND provider = 'custom'"
            " RETURNING key_reference"
        ),
        {"t": str(user.tenant_id)},
    ).mappings().all()
    for row in rows:
        try:
            vault.delete(row["key_reference"])
        except vault.VaultError:
            pass
    if rows:
        record(
            session,
            tenant_id=user.tenant_id,
            actor_user_id=user.user_id,
            action=Action.CREDENTIAL_DELETED,
            entity_type="api_credentials",
            detail={"provider": "custom", "reason": "custom_endpoint_changed"},
            ip=client_ip(request),
        )


@router.delete("/llm/custom", response_model=LlmSettings)
def delete_custom_endpoint(
    request: Request, user: RequireAdmin, session: ScopedSession
) -> LlmSettings:
    block = dict(tenant_llm.llm_block(_read_settings(session, user.tenant_id)))
    block.pop("custom", None)
    if (block.get("primary") or {}).get("provider") == "custom":
        block["primary"] = None
    if (block.get("fallback") or {}).get("provider") == "custom":
        block["fallback"] = None
    _write_llm_block(session, user.tenant_id, block)

    deleted = session.execute(
        text(
            "DELETE FROM api_credentials WHERE tenant_id = :t AND provider = 'custom'"
            " RETURNING key_reference"
        ),
        {"t": str(user.tenant_id)},
    ).mappings().first()
    if deleted is not None:
        try:
            vault.delete(deleted["key_reference"])
        except vault.VaultError:
            pass
        record(
            session,
            tenant_id=user.tenant_id,
            actor_user_id=user.user_id,
            action=Action.CREDENTIAL_DELETED,
            entity_type="api_credentials",
            detail={"provider": "custom"},
            ip=client_ip(request),
        )
    record(
        session,
        tenant_id=user.tenant_id,
        actor_user_id=user.user_id,
        action=Action.TENANT_SETTINGS_UPDATED,
        entity_type="tenant",
        entity_id=user.tenant_id,
        detail={"custom_endpoint": None},
        ip=client_ip(request),
    )
    session.commit()
    return _response(block)


@router.post("/credentials/{provider}/models", response_model=ModelListResponse)
def list_provider_models(
    provider: str, user: RequireAdmin, session: ScopedSession
) -> ModelListResponse:
    if provider not in vault.ALLOWED_PROVIDERS:
        raise _error(
            "unknown_provider",
            f"provider must be one of {sorted(vault.ALLOWED_PROVIDERS)}",
            status.HTTP_400_BAD_REQUEST,
        )
    block = tenant_llm.llm_block(_read_settings(session, user.tenant_id))
    base_url = None
    protocol = None
    if provider == "custom":
        custom = block.get("custom") or {}
        base_url = str(custom.get("base_url") or "")
        protocol = str(custom.get("protocol") or "openai")
        if not base_url:
            raise _error(
                "custom_endpoint_missing",
                "configure a custom endpoint first",
                status.HTTP_400_BAD_REQUEST,
            )
        _check_base_url(base_url)

    row = session.execute(
        text(
            "SELECT key_reference FROM api_credentials"
            " WHERE tenant_id = :t AND provider = :p ORDER BY created_at DESC LIMIT 1"
        ),
        {"t": str(user.tenant_id), "p": provider},
    ).first()
    api_key = ""
    if row is not None:
        try:
            api_key = vault.get(row[0])
        except vault.VaultError:
            api_key = ""
    if provider != "custom" and not api_key:
        raise _error(
            "credential_missing",
            f"save a {provider} key first",
            status.HTTP_400_BAD_REQUEST,
        )
    try:
        models = model_catalog.list_models(
            provider, api_key, base_url=base_url, protocol=protocol
        )
    except model_catalog.ModelListError as exc:
        raise _error(exc.code, str(exc), status.HTTP_502_BAD_GATEWAY) from None
    return ModelListResponse(provider=provider, models=models)
