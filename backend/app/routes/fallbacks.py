# Path: app/routes/fallbacks.py
# Description: Admin CRUD, lifecycle, and health checks for Anthropic-compatible fallback credentials.

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config
from app.model_catalog import configured_model_ids
from app.utils import anthropic_fallbacks, crypto, egress, provider_types, security
from app.utils.fallback_model_policy import encode_policy, read_policy
from app.utils.models.api import (
    AccountStatus,
    AnthropicFallbackResponse,
    CreateAnthropicFallbackRequest,
    ListAnthropicFallbacksResponse,
    ProviderHealth,
    UpdateAnthropicFallbackRequest,
)
from app.utils.postgres import AnthropicFallbackDb, UsageRecordDb, get_db

router = APIRouter(tags=["Anthropic fallbacks"], prefix="/fallbacks")
settings = config.get_settings()
_MAX_CANARY_MODELS = 8


def _provider_or_404(db: Session, provider_id: uuid.UUID) -> AnthropicFallbackDb:
    provider = db.get(AnthropicFallbackDb, provider_id)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fallback provider not found")
    return provider


def _clean_label(value: str) -> str:
    label = value.strip()
    if not label:
        raise HTTPException(status_code=422, detail="Label cannot be blank")
    return label


def _base_url(provider_type: str, base_url: str | None, region: str | None) -> str:
    try:
        return anthropic_fallbacks.normalize_base_url(provider_types.resolve_base_url(provider_type, base_url, region))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _model_map(model_map: dict[str, str], provider_type: str, previous: str | None = None) -> str | None:
    try:
        return provider_types.encode_model_map(model_map, provider_type, previous=previous)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("", response_model=ListAnthropicFallbacksResponse)
def list_fallbacks(
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ListAnthropicFallbacksResponse:
    anthropic_fallbacks.normalize_expired_cooldowns(db)
    providers = db.query(AnthropicFallbackDb).order_by(AnthropicFallbackDb.priority.asc(), AnthropicFallbackDb.created_at.asc()).all()
    return ListAnthropicFallbacksResponse(
        fallbacks=[anthropic_fallbacks.to_api(db, provider) for provider in providers], configured_models=list(configured_model_ids())
    )


@router.post("", response_model=AnthropicFallbackResponse, status_code=status.HTTP_201_CREATED)
def create_fallback(
    request: CreateAnthropicFallbackRequest,
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> AnthropicFallbackResponse:
    now = datetime.now(timezone.utc)
    base_url = _base_url(request.provider_type, request.base_url, request.region)
    model_map_json = _model_map(request.model_map, request.provider_type)
    raw_key = request.api_key.strip()
    target_id = request.egress_target_id or egress.get_pool().default_target().id
    if not egress.get_pool().has_target(target_id):
        raise HTTPException(status_code=422, detail=f"Egress target '{target_id}' is not configured or enabled")
    provider = AnthropicFallbackDb(
        id=uuid.uuid4(),
        label=_clean_label(request.label),
        base_url=base_url,
        provider_type=request.provider_type,
        model_map_json=model_map_json,
        api_key_enc=crypto.encrypt(raw_key),
        credential_hash=anthropic_fallbacks.credential_hash(base_url, raw_key),
        key_hint=anthropic_fallbacks.key_hint(raw_key),
        status=AccountStatus.ACTIVE,
        provider_health=ProviderHealth.UNKNOWN,
        fallback_model_policy_json=encode_policy(request.fallback_model_policy),
        priority=request.priority,
        egress_target_id=target_id,
        monthly_spend_limit_usd=request.monthly_spend_limit_usd,
        created_at=now,
        updated_at=now,
    )
    db.add(provider)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This API key is already connected to that base URL.") from exc
    db.refresh(provider)
    return AnthropicFallbackResponse(fallback=anthropic_fallbacks.to_api(db, provider))


@router.put("/{provider_id}", response_model=AnthropicFallbackResponse)
def update_fallback(
    provider_id: uuid.UUID,
    request: UpdateAnthropicFallbackRequest,
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> AnthropicFallbackResponse:
    provider = _provider_or_404(db, provider_id)
    provider_type = request.provider_type or provider.provider_type
    region = request.region or provider_types.region_of(provider.base_url)
    base_url = provider.base_url
    if request.base_url or request.region or provider_type != provider.provider_type:
        address = request.base_url or (provider.base_url if provider_type == provider.provider_type else None)
        base_url = _base_url(provider_type, address, region)
    model_map_json = provider.model_map_json
    if request.model_map is not None or provider_type != provider.provider_type:
        wanted = request.model_map if request.model_map is not None else anthropic_fallbacks.model_map(provider)
        model_map_json = _model_map(wanted, provider_type, provider.model_map_json)
    changed_credentials = (
        request.api_key is not None
        or base_url != provider.base_url
        or provider_type != provider.provider_type
        or model_map_json != provider.model_map_json
    )
    raw_key = request.api_key.strip() if request.api_key is not None else anthropic_fallbacks.api_key(provider)
    if request.fallback_model_policy is not None:
        provider.fallback_model_policy_json = encode_policy(
            request.fallback_model_policy,
            previous=provider.fallback_model_policy_json,
            discovered=() if changed_credentials else anthropic_fallbacks.model_ids(provider) or (),
        )
    if request.label is not None:
        provider.label = _clean_label(request.label)
    provider.base_url = base_url
    provider.provider_type = provider_type
    provider.model_map_json = model_map_json
    if request.api_key is not None:
        provider.api_key_enc = crypto.encrypt(raw_key)
        provider.key_hint = anthropic_fallbacks.key_hint(raw_key)
    provider.credential_hash = anthropic_fallbacks.credential_hash(base_url, raw_key)
    if request.clear_monthly_spend_limit:
        provider.monthly_spend_limit_usd = None
    elif request.monthly_spend_limit_usd is not None:
        provider.monthly_spend_limit_usd = request.monthly_spend_limit_usd
    if request.priority is not None:
        provider.priority = request.priority
    pool = egress.get_pool()
    if "egress_target_id" in request.model_fields_set:
        target_id = request.egress_target_id or pool.default_target().id
        if not pool.has_target(target_id):
            raise HTTPException(status_code=422, detail=f"Egress target '{target_id}' is not configured or enabled")
        provider.egress_target_id = target_id
    elif provider.egress_target_id is None:
        provider.egress_target_id = pool.default_target().id
    if changed_credentials:
        provider.provider_health = ProviderHealth.UNKNOWN
        provider.provider_health_message = None
        provider.provider_health_checked_at = None
        provider.model_catalog_json = None
        provider.model_catalog_refreshed_at = None
        provider.cooldown_until = None
        if provider.status == AccountStatus.COOLDOWN:
            provider.status = AccountStatus.ACTIVE
    provider.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This API key is already connected to that base URL.") from exc
    return AnthropicFallbackResponse(fallback=anthropic_fallbacks.to_api(db, provider))


@router.post("/{provider_id}/enable", response_model=AnthropicFallbackResponse)
def enable_fallback(
    provider_id: uuid.UUID,
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> AnthropicFallbackResponse:
    provider = _provider_or_404(db, provider_id)
    provider.status = AccountStatus.ACTIVE
    provider.cooldown_until = None
    provider.updated_at = datetime.now(timezone.utc)
    db.commit()
    return AnthropicFallbackResponse(fallback=anthropic_fallbacks.to_api(db, provider))


@router.post("/{provider_id}/disable", response_model=AnthropicFallbackResponse)
def disable_fallback(
    provider_id: uuid.UUID,
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> AnthropicFallbackResponse:
    provider = _provider_or_404(db, provider_id)
    provider.status = AccountStatus.DISABLED
    provider.cooldown_until = None
    provider.updated_at = datetime.now(timezone.utc)
    db.commit()
    return AnthropicFallbackResponse(fallback=anthropic_fallbacks.to_api(db, provider))


@router.post("/{provider_id}/test", response_model=AnthropicFallbackResponse)
def test_fallback(
    provider_id: uuid.UUID,
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> AnthropicFallbackResponse:
    provider = _provider_or_404(db, provider_id)
    try:
        target = egress.get_pool().resolve(provider.egress_target_id)
        if anthropic_fallbacks.model_map(provider):
            _check_mapped_models(provider, target)
        else:
            _check_discovered_models(provider, target)
    except Exception as exc:  # noqa: BLE001
        anthropic_fallbacks.mark_cooldown(provider, 60, f"Health check failed: {exc}")
    db.commit()
    return AnthropicFallbackResponse(fallback=anthropic_fallbacks.to_api(db, provider))


def _headers(provider: AnthropicFallbackDb) -> dict[str, str]:
    return provider_types.request_headers(
        provider.provider_type,
        {"content-type": "application/json", "anthropic-version": config.ANTHROPIC_VERSION},
        anthropic_fallbacks.api_key(provider),
    )


def _canary(provider: AnthropicFallbackDb, target: egress.EgressTarget, model: str) -> httpx.Response:
    """One tiny generation, addressed the same way real traffic is."""
    body = {"model": model, "max_tokens": settings.FALLBACK_CANARY_MAX_OUTPUT_TOKENS, "messages": [{"role": "user", "content": "ping"}]}
    content, _ = provider_types.adapt_body(provider.provider_type, json.dumps(body).encode(), anthropic_fallbacks.model_map(provider))
    with egress.sync_client(target, 30.0, grant_host=anthropic_fallbacks.host(provider)) as client:
        return client.post(anthropic_fallbacks.endpoint(provider, "/v1/messages"), headers=_headers(provider), content=content)


def _check_mapped_models(provider: AnthropicFallbackDb, target: egress.EgressTarget) -> None:
    """Try each named model; there is no trustworthy list to discover."""
    policy = read_policy(provider.fallback_model_policy_json)
    models = [model for model in sorted(anthropic_fallbacks.model_map(provider)) if policy.allows(model)][:_MAX_CANARY_MODELS]
    if not models:
        anthropic_fallbacks.mark_cooldown(provider, 60, "The model rules block every model this provider lists.")
        return
    if not settings.FALLBACK_GENERATION_CANARY_ENABLED:
        anthropic_fallbacks.mark_healthy(provider)
        return
    failures: list[str] = []
    rejected_keys = 0
    for model in models:
        response = _canary(provider, target, model)
        if response.is_success:
            continue
        failures.append(f"{model}: HTTP {response.status_code} {response.text[:160]}")
        if response.status_code == 401 and not provider_types.is_permission_denial(response.text):
            rejected_keys += 1
    if not failures:
        anthropic_fallbacks.mark_healthy(provider)
    elif len(failures) < len(models):
        anthropic_fallbacks.mark_healthy(provider)
        provider.provider_health = ProviderHealth.DEGRADED
        provider.provider_health_message = "; ".join(failures)[:1000]
    elif rejected_keys == len(models):
        anthropic_fallbacks.mark_invalid(provider, "Credential rejected with HTTP 401.")
    else:
        anthropic_fallbacks.mark_cooldown(provider, 60, "; ".join(failures))


def _check_discovered_models(provider: AnthropicFallbackDb, target: egress.EgressTarget) -> None:
    with egress.sync_client(target, 30.0, grant_host=anthropic_fallbacks.host(provider)) as client:
        response = client.get(
            anthropic_fallbacks.endpoint(provider, "/v1/models"),
            headers=_headers(provider),
        )
    if response.status_code in {401, 403}:
        anthropic_fallbacks.mark_invalid(provider, f"Credential rejected with HTTP {response.status_code}.")
        return
    if not response.is_success:
        hint = " If this provider has no model list, name its models." if response.status_code == 404 else ""
        anthropic_fallbacks.mark_cooldown(provider, 60, f"Health check returned HTTP {response.status_code}.{hint}")
        return
    payload = response.json()
    models = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(models, list):
        provider.model_catalog_json = json.dumps(models, separators=(",", ":"))
        provider.model_catalog_refreshed_at = datetime.now(timezone.utc)
    policy = read_policy(provider.fallback_model_policy_json)
    eligible_models = [item for item in (models if isinstance(models, list) else []) if isinstance(item, dict) and policy.allows(item.get("id"))]
    if not settings.FALLBACK_GENERATION_CANARY_ENABLED or (models and not eligible_models):
        anthropic_fallbacks.mark_healthy(provider)
        return
    model = next((item["id"] for item in eligible_models if isinstance(item.get("id"), str) and item["id"]), None)
    if not model:
        anthropic_fallbacks.mark_cooldown(provider, 60, "Health check returned no generation-capable model.")
        return
    canary = _canary(provider, target, model)
    if canary.is_success:
        anthropic_fallbacks.mark_healthy(provider)
    elif canary.status_code in {401, 403}:
        anthropic_fallbacks.mark_invalid(provider, f"Generation canary rejected with HTTP {canary.status_code}.")
    else:
        anthropic_fallbacks.mark_cooldown(provider, 60, f"Generation canary returned HTTP {canary.status_code}.")


@router.delete("/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_fallback(
    provider_id: uuid.UUID,
    _: str = Depends(security.require_admin),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> None:
    provider = _provider_or_404(db, provider_id)
    db.query(UsageRecordDb).filter(UsageRecordDb.fallback_provider_id == provider.id).update(
        {UsageRecordDb.fallback_provider_id: None},
        synchronize_session=False,
    )
    db.delete(provider)
    db.commit()
