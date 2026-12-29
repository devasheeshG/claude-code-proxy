# Path: app/utils/provider_types.py
# Description: What differs between fallback provider types: address, model names, headers and request fields.

from __future__ import annotations

import json
import re
from typing import Mapping, Optional
from urllib.parse import urlsplit

from app.model_catalog import configured_model_ids

ANTHROPIC = "anthropic"
COMPATIBLE = "anthropic_compatible"
AZURE = "azure"
BEDROCK = "bedrock"
PROVIDER_TYPES = (ANTHROPIC, COMPATIBLE, AZURE, BEDROCK)
# Neither cloud lists what a key can actually call, so the admin names the models.
MAPPED_TYPES = frozenset({AZURE, BEDROCK})

_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_AZURE_HOSTS = (".openai.azure.com", ".services.ai.azure.com", ".cognitiveservices.azure.com")
_AZURE_RESOURCE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_REGION = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d$")
_BEDROCK_HOST = re.compile(r"^bedrock-runtime\.([a-z0-9-]+)\.amazonaws\.com$")
_UPSTREAM_MODEL = re.compile(r"^[A-Za-z0-9._:/-]{1,255}$")
# Beta flags Claude Code sends that only subscriptions or the first-party API accept.
_BEDROCK_REJECTED_BETAS = ("oauth-", "prompt-caching-scope-", "advanced-tool-use-")
_BETA_REJECTION = re.compile(r"unexpected value\(s\) (.+?) for the `anthropic-beta` header", re.IGNORECASE)


def resolve_base_url(provider_type: str, base_url: Optional[str], region: Optional[str]) -> str:
    """Return the API root for a type, raising ValueError when its address field is missing or wrong."""
    if provider_type == ANTHROPIC:
        return _ANTHROPIC_BASE_URL
    if provider_type == BEDROCK:
        name = (region or "").strip().lower()
        if not _REGION.fullmatch(name):
            raise ValueError("Enter the AWS region of your Bedrock account, for example us-east-1.")
        return f"https://bedrock-runtime.{name}.amazonaws.com/anthropic"
    value = (base_url or "").strip()
    if provider_type == AZURE:
        if _AZURE_RESOURCE.fullmatch(value.lower()):
            return f"https://{value.lower()}.services.ai.azure.com/anthropic"
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or parsed.port not in (None, 443) or not host.endswith(_AZURE_HOSTS):
            raise ValueError("Enter the Foundry resource name or its https://<resource>.services.ai.azure.com endpoint.")
        return f"https://{host}/anthropic"
    if not value:
        raise ValueError("Enter the provider's base URL.")
    return value


def region_of(base_url: str) -> Optional[str]:
    match = _BEDROCK_HOST.fullmatch((urlsplit(base_url).hostname or "").lower())
    return match.group(1) if match else None


def classify(base_url: str) -> str:
    """Type of a provider saved before types existed."""
    host = (urlsplit(base_url).hostname or "").lower()
    if host == "api.anthropic.com":
        return ANTHROPIC
    if host.endswith(_AZURE_HOSTS):
        return AZURE
    if _BEDROCK_HOST.fullmatch(host):
        return BEDROCK
    return COMPATIBLE


def decode_model_map(raw: Optional[str]) -> dict[str, str]:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(key): str(target) for key, target in value.items() if key and target}


def encode_model_map(model_map: Mapping[str, str], provider_type: str, *, previous: Optional[str] = None) -> Optional[str]:
    """Validate client model -> upstream model (or deployment) names."""
    known = {model.lower() for model in configured_model_ids()} | set(decode_model_map(previous))
    result: dict[str, str] = {}
    for model, target in model_map.items():
        client = model.strip().lower()
        upstream = (target or "").strip() or client
        if client not in known:
            raise ValueError(f"Unknown model ID: {model}")
        if not _UPSTREAM_MODEL.fullmatch(upstream):
            raise ValueError(f"Invalid upstream model name for {client}.")
        result[client] = upstream
    if provider_type in MAPPED_TYPES and not result:
        raise ValueError("Choose at least one model this provider can serve.")
    return json.dumps(result, separators=(",", ":"), sort_keys=True) if result else None


def request_headers(provider_type: str, incoming: Mapping[str, str], api_key: str) -> dict[str, str]:
    """Headers for one upstream call. Clouds get only what the Messages API reads."""
    headers = {key.lower(): value for key, value in incoming.items()}
    if provider_type in MAPPED_TYPES:
        allowed = {"accept", "content-type", "user-agent", "anthropic-version", "anthropic-beta"}
        headers = {key: value for key, value in headers.items() if key in allowed}
    if provider_type == BEDROCK and "anthropic-beta" in headers:
        _keep_betas(headers, lambda beta: not beta.startswith(_BEDROCK_REJECTED_BETAS))
    headers["x-api-key"] = api_key
    return headers


def _keep_betas(headers: dict[str, str], keep) -> None:
    betas = [beta.strip() for beta in headers.get("anthropic-beta", "").split(",") if beta.strip() and keep(beta.strip())]
    if betas:
        headers["anthropic-beta"] = ",".join(betas)
    else:
        headers.pop("anthropic-beta", None)


def _strip_cache_scope(value: object) -> None:
    """Bedrock rejects cache_control.scope wherever a cache breakpoint appears."""
    if isinstance(value, dict):
        control = value.get("cache_control")
        if isinstance(control, dict):
            control.pop("scope", None)
        for key, child in value.items():
            if key != "input":  # Tool arguments belong to the client.
                _strip_cache_scope(child)
    elif isinstance(value, list):
        for child in value:
            _strip_cache_scope(child)


def adapt_body(provider_type: str, body: bytes, model_map: Mapping[str, str]) -> tuple[bytes, Optional[str]]:
    """Return the body to send and, when the model was renamed, the client's model name for billing."""
    cloud = provider_type in MAPPED_TYPES
    if not cloud and not model_map:
        return body, None
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body, None
    if not isinstance(payload, dict):
        return body, None
    billed = None
    model = payload.get("model")
    if isinstance(model, str):
        upstream = model_map.get(model.strip().lower())
        if upstream and upstream != model:
            payload["model"] = upstream
            billed = model
    if cloud:
        # Premium tiers cost more than the ledger prices, and Bedrock IAM denies them outright.
        payload.pop("service_tier", None)
        payload.pop("speed", None)
    if provider_type == BEDROCK:
        # Claude Code's metadata.user_id fails Bedrock's pattern and 400s the whole request.
        payload.pop("metadata", None)
        _strip_cache_scope(payload)
    return json.dumps(payload, separators=(",", ":")).encode(), billed


def _without_thinking(body: bytes) -> Optional[bytes]:
    """Drop thinking blocks signed by another account; keep text and tool calls."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        return None
    changed = False
    kept_messages = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and message.get("role") == "assistant":
            kept = [block for block in content if not (isinstance(block, dict) and block.get("type") in {"thinking", "redacted_thinking"})]
            if len(kept) != len(content):
                changed = True
                if not kept:
                    continue
                message = {**message, "content": kept}
        kept_messages.append(message)
    if not changed:
        return None
    payload["messages"] = kept_messages
    return json.dumps(payload, separators=(",", ":")).encode()


def repair(headers: Mapping[str, str], body: bytes, error: str) -> Optional[tuple[dict[str, str], bytes]]:
    """Return a corrected request when the rejection names something safe to remove."""
    lowered = error.lower()
    rejected = _BETA_REJECTION.search(error)
    if rejected or "invalid beta flag" in lowered:
        names = set(re.findall(r"`([^`]+)`", rejected.group(1))) if rejected else None
        fixed = dict(headers)
        _keep_betas(fixed, lambda beta: names is not None and beta not in names)
        return (fixed, body) if fixed != dict(headers) else None
    if "metadata" in lowered and ("regular expression" in lowered or "extra inputs" in lowered):
        # Gateways in front of Bedrock reject Claude Code's metadata.user_id; it only aids abuse tracking.
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict) or payload.pop("metadata", None) is None:
            return None
        return dict(headers), json.dumps(payload, separators=(",", ":")).encode()
    if "thinking" in lowered and ("signature" in lowered or "redacted_thinking" in lowered):
        stripped = _without_thinking(body)
        return (dict(headers), stripped) if stripped is not None else None
    return None


def is_permission_denial(body: str) -> bool:
    """An IAM or RBAC deny rejects one model or feature; the key itself still works."""
    text = body.lower()
    return "is not authorized to perform" in text or "permissiondenied" in text


def is_unknown_model(status_code: int, body: str) -> bool:
    text = body.lower()
    if status_code not in {400, 404}:
        return False
    return any(term in text for term in ("invalid model", "model identifier is invalid", "deploymentnotfound", "deployment for this resource"))
