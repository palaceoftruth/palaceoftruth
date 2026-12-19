from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, NoReturn, cast
from urllib.parse import urlsplit, urlunsplit

import httpx
from mcp.server.auth.middleware.auth_context import (
    AuthenticatedUser,
    auth_context_var,
    get_access_token,
)
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.session import ServerSession
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.mcp_scopes import (
    ALL_MCP_OPERATION_SCOPES,
    DEFAULT_MCP_CLIENT_SCOPES,
    McpOperationScope,
    UnmappedMcpOperationError,
    destination_scope_for,
    required_scope_for_operation,
)
from app.services.codex_memory_privacy import scan_codex_memory_privacy


logger = logging.getLogger(__name__)

ScopeType = Literal["session", "agent", "workspace", "tenant_shared"]
MemoryFactKind = Literal["world", "experience", "observation"]
WakeupBriefScopeType = Literal["tenant", "wing"]
CheckpointScopeType = Literal["session", "agent", "workspace"]
CheckpointKind = Literal["stop", "precompact", "manual", "handoff"]
MemoryJobStatusFilter = Literal[
    "queued",
    "processing",
    "complete",
    "completed",
    "duplicate",
    "failed",
    "cancelled",
]


PALACE_API_KEY_ENVS = ("PALACEOFTRUTH_API_KEY", "SECONDBRAIN_API_KEY", "API_KEY")
PALACE_MCP_BEARER_TOKEN_ENVS = ("PALACEOFTRUTH_MCP_BEARER_TOKEN", "SECONDBRAIN_MCP_BEARER_TOKEN")
PALACE_MCP_OAUTH_CLIENT_SECRET_ENVS = (
    "PALACEOFTRUTH_MCP_OAUTH_CLIENT_SECRET",
    "SECONDBRAIN_MCP_OAUTH_CLIENT_SECRET",
)
PALACE_MCP_OAUTH_TOKEN_URL_ENVS = ("PALACEOFTRUTH_MCP_OAUTH_TOKEN_URL", "SECONDBRAIN_MCP_OAUTH_TOKEN_URL")
PALACE_MCP_OAUTH_RESOURCE_ENVS = ("PALACEOFTRUTH_MCP_OAUTH_RESOURCE", "SECONDBRAIN_MCP_OAUTH_RESOURCE")
PALACE_MCP_OAUTH_AUDIENCE_ENVS = ("PALACEOFTRUTH_MCP_OAUTH_AUDIENCE", "SECONDBRAIN_MCP_OAUTH_AUDIENCE")
PALACE_API_BASE_URL_ENVS = ("PALACEOFTRUTH_API_BASE_URL", "SECONDBRAIN_API_BASE_URL")
PALACE_MCP_TIMEOUT_ENVS = ("PALACEOFTRUTH_MCP_TIMEOUT_SECONDS", "SECONDBRAIN_MCP_TIMEOUT_SECONDS")
PALACE_MCP_TRANSPORT_ENVS = ("PALACEOFTRUTH_MCP_TRANSPORT", "SECONDBRAIN_MCP_TRANSPORT")
PALACE_MCP_HOST_ENVS = ("PALACEOFTRUTH_MCP_HOST", "SECONDBRAIN_MCP_HOST")
PALACE_MCP_PORT_ENVS = ("PALACEOFTRUTH_MCP_PORT", "SECONDBRAIN_MCP_PORT")
PALACE_MCP_PATH_ENVS = ("PALACEOFTRUTH_MCP_PATH", "SECONDBRAIN_MCP_PATH")
PALACE_MCP_ALLOWED_HOSTS_ENVS = ("PALACEOFTRUTH_MCP_ALLOWED_HOSTS", "SECONDBRAIN_MCP_ALLOWED_HOSTS")
PALACE_MCP_ALLOWED_ORIGINS_ENVS = ("PALACEOFTRUTH_MCP_ALLOWED_ORIGINS", "SECONDBRAIN_MCP_ALLOWED_ORIGINS")
PALACE_MCP_CLIENT_KEY_ENVS = ("PALACEOFTRUTH_MCP_CLIENT_KEY", "SECONDBRAIN_MCP_CLIENT_KEY")
PALACE_MCP_CLIENT_NAME_ENVS = ("PALACEOFTRUTH_MCP_CLIENT_NAME", "SECONDBRAIN_MCP_CLIENT_NAME")
PALACE_MCP_CLIENT_SCOPES_ENVS = ("PALACEOFTRUTH_MCP_CLIENT_SCOPES", "SECONDBRAIN_MCP_CLIENT_SCOPES")
PALACE_MCP_APP_VERSION_ENVS = ("PALACEOFTRUTH_MCP_APP_VERSION", "SECONDBRAIN_MCP_APP_VERSION")
PALACE_MCP_LEGACY_API_KEY_AUTH_ENABLED_ENVS = (
    "PALACEOFTRUTH_MCP_LEGACY_API_KEY_AUTH_ENABLED",
    "SECONDBRAIN_MCP_LEGACY_API_KEY_AUTH_ENABLED",
)
PALACE_MCP_FORWARD_CALLER_IDENTITY_ENVS = (
    "PALACEOFTRUTH_MCP_FORWARD_CALLER_IDENTITY",
    "SECONDBRAIN_MCP_FORWARD_CALLER_IDENTITY",
)
PALACE_DEFAULT_SCOPE_TYPE_ENVS = ("PALACEOFTRUTH_DEFAULT_SCOPE_TYPE", "SECONDBRAIN_DEFAULT_SCOPE_TYPE")
PALACE_DEFAULT_SCOPE_KEY_ENVS = ("PALACEOFTRUTH_DEFAULT_SCOPE_KEY", "SECONDBRAIN_DEFAULT_SCOPE_KEY")
PALACE_MCP_CHECKPOINT_DISABLED_ENVS = (
    "PALACEOFTRUTH_MCP_CHECKPOINT_CAPTURE_DISABLED",
    "SECONDBRAIN_MCP_CHECKPOINT_CAPTURE_DISABLED",
)

SESSION_CONTEXT_ENTRY_FIELDS = (
    "id",
    "item_id",
    "source_item_id",
    "title",
    "summary",
    "scope",
    "source",
    "source_url",
    "created_at",
    "updated_at",
    "tags",
)
SESSION_CONTEXT_WAKEUP_BRIEF_FIELDS = (
    "source_item_id",
    "title",
    "summary",
    "source_url",
    "day",
    "scope_type",
    "scope_key",
    "generation",
    "indexed_generation",
    "freshness",
    "stale",
    "room_count",
    "diary_count",
    "fact_count",
    "updated_at",
    "source_trust",
)
SESSION_CONTEXT_DECISION_CLAIM_FIELDS = (
    "id",
    "key",
    "decision",
    "support_state",
    "source_count",
    "source_pointers",
    "metadata",
)
SESSION_CONTEXT_DECISION_CLAIM_METADATA_FIELDS = (
    "review_action",
    "reviewed_at",
    "reviewed_by",
    "review_role",
    "source_item_id",
    "task_id",
    "pr_url",
    "run_id",
    "policy_limited",
    "policy_scope",
)
SECRET_PARAM_KEYS = {
    "api_key",
    "key_hash",
    "webhook_url",
    "body",
    "evidence_snippets",
    "query",
    "summary",
    "metadata",
}


def _env_value(names: tuple[str, ...], default: str | None = None) -> tuple[str | None, str | None]:
    for name in names:
        if name in os.environ:
            return os.environ[name].strip(), name
    return default, None


def _env_names_for_error(names: tuple[str, ...]) -> str:
    return ", ".join(names[:-1]) + f", or {names[-1]}"


def _default_palace_config_path() -> Path:
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        return Path(hermes_home).expanduser() / "palaceoftruth.json"
    return Path.home() / ".hermes" / "palaceoftruth.json"


def _load_palace_config_defaults() -> dict[str, str]:
    config_path = _default_palace_config_path()
    if not config_path.exists():
        return {}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Palace MCP config load failed from %s: %s", config_path, exc)
        return {}
    if not isinstance(raw, dict):
        logger.warning("Palace MCP config at %s is not a JSON object", config_path)
        return {}
    defaults: dict[str, str] = {}
    for key in ("scope_type", "scope_key"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            defaults[key] = value.strip()
    if "scope_key" in defaults and "scope_type" not in defaults:
        defaults["scope_type"] = "agent"
    scope_type = defaults.get("scope_type")
    scope_key = defaults.get("scope_key")
    if scope_type and scope_type not in {"agent", "workspace", "session", "tenant_shared"}:
        logger.warning(
            "Palace MCP config at %s has unsupported scope_type=%s; ignoring configured default scope",
            config_path,
            scope_type,
        )
        return {}
    if scope_type == "tenant_shared" and scope_key:
        defaults.pop("scope_key", None)
    if scope_type and scope_type != "tenant_shared" and not scope_key:
        logger.warning(
            "Palace MCP config at %s has scope_type=%s without scope_key; ignoring configured default scope",
            config_path,
            scope_type,
        )
        return {}
    return defaults


def _validate_iso8601(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank")
    try:
        datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO 8601 timestamp") from exc
    return cleaned


def _normalize_created_at(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return _validate_iso8601(value, "created_at")


def _normalize_optional_timestamp(field_name: str, value: str | None) -> str | None:
    if value is None:
        return None
    return _validate_iso8601(value, field_name)


def _validate_uuid_text(field_name: str, value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank")
    try:
        uuid.UUID(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a UUID") from exc
    return cleaned


def _build_scope(scope_type: ScopeType, scope_key: str | None) -> dict[str, str]:
    if scope_type == "tenant_shared":
        if scope_key is not None:
            raise ValueError("scope_key must be omitted when scope_type is tenant_shared")
        return {"type": "tenant_shared"}
    if scope_key is None or not scope_key.strip():
        raise ValueError(f"scope_key is required when scope_type is {scope_type}")
    return {"type": scope_type, "key": scope_key.strip()}


def _normalize_default_scope(
    *,
    scope_type: str | None,
    scope_type_env: str | None,
    scope_key: str | None,
    scope_key_env: str | None,
) -> tuple[ScopeType | None, str | None]:
    if scope_type is None and scope_key is None:
        return None, None
    label = scope_type_env or PALACE_DEFAULT_SCOPE_TYPE_ENVS[0]
    if scope_type is None or not scope_type.strip():
        raise RuntimeError(f"{label} is required when {scope_key_env or PALACE_DEFAULT_SCOPE_KEY_ENVS[0]} is set")
    cleaned_type = scope_type.strip()
    if cleaned_type not in {"agent", "workspace", "session", "tenant_shared"}:
        raise RuntimeError(f"{label} must be one of agent, workspace, session, or tenant_shared")
    typed_scope = cast(ScopeType, cleaned_type)
    cleaned_key = scope_key.strip() if scope_key is not None else None
    try:
        _build_scope(typed_scope, cleaned_key)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    return typed_scope, cleaned_key


def _resolve_write_scope(
    settings: "SecondBrainMcpSettings",
    *,
    scope_type: ScopeType | None,
    scope_key: str | None,
    fallback_scope_type: ScopeType,
    fallback_scope_key: str | None,
) -> tuple[ScopeType, str | None]:
    if scope_type is not None:
        _build_scope(scope_type, scope_key)
        return scope_type, scope_key
    resolved_type = settings.default_scope_type or fallback_scope_type
    if scope_key is not None:
        resolved_key = scope_key
    elif settings.default_scope_type is not None:
        resolved_key = settings.default_scope_key
    else:
        resolved_key = fallback_scope_key
    _build_scope(resolved_type, resolved_key)
    return resolved_type, resolved_key


def _scope_not_configured_outcome(*, field_name: str = "scope_type") -> dict[str, Any]:
    """Return the stable, non-retryable contract for missing agent-write scope."""
    return {
        "status": "rejected",
        "contract_status": "rejected",
        "reason_code": "scope_not_configured",
        "retryable": False,
        "message": (
            "palace_remember requires an explicit scope_type and scope_key, "
            "or a complete configured default scope; tenant_shared must be explicit"
        ),
        "field": field_name,
    }


def _resolve_remember_scope(
    settings: "SecondBrainMcpSettings",
    *,
    scope_type: ScopeType | None,
    scope_key: str | None,
) -> tuple[ScopeType, str | None] | dict[str, Any]:
    """Resolve agent-facing write scope without inferring shared or keyed destinations."""
    if scope_type is not None:
        _build_scope(scope_type, scope_key)
        return scope_type, scope_key
    if scope_key is not None:
        return _scope_not_configured_outcome(field_name="scope_type")
    if settings.default_scope_type is None:
        return _scope_not_configured_outcome()
    _build_scope(settings.default_scope_type, settings.default_scope_key)
    return settings.default_scope_type, settings.default_scope_key


def _resolve_remember_bulk_scope(
    settings: "SecondBrainMcpSettings",
    *,
    entries: list[dict[str, Any]],
    default_scope_type: ScopeType | None,
    default_scope_key: str | None,
) -> tuple[ScopeType, str | None] | dict[str, Any]:
    """Resolve the batch default without allowing any entry to infer a destination."""
    for raw_entry in entries:
        if isinstance(raw_entry, dict) and raw_entry.get("scope_key") is not None and raw_entry.get("scope_type") is None:
            return _scope_not_configured_outcome(field_name="entries[].scope_type")

    if default_scope_type is not None or default_scope_key is not None or settings.default_scope_type is not None:
        return _resolve_remember_scope(
            settings,
            scope_type=default_scope_type,
            scope_key=default_scope_key,
        )

    first_explicit_scope: tuple[ScopeType, str | None] | None = None
    for raw_entry in entries:
        if not isinstance(raw_entry, dict) or raw_entry.get("scope_type") is None:
            return _scope_not_configured_outcome()
        entry_scope_type = cast(ScopeType, raw_entry["scope_type"])
        entry_scope_key = cast(str | None, raw_entry.get("scope_key"))
        _build_scope(entry_scope_type, entry_scope_key)
        if first_explicit_scope is None:
            first_explicit_scope = (entry_scope_type, entry_scope_key)

    return first_explicit_scope or _scope_not_configured_outcome()


def _env_truthy(names: tuple[str, ...]) -> bool:
    raw, _ = _env_value(names)
    if raw is None:
        return False
    return raw.lower() in {"1", "true", "yes", "on"}


def _normalize_checkpoint_evidence(evidence_snippets: list[str], *, max_snippets: int = 12) -> list[str]:
    normalized: list[str] = []
    for snippet in evidence_snippets:
        cleaned = " ".join(snippet.strip().split())
        if cleaned:
            normalized.append(cleaned[:1000])
        if len(normalized) >= max_snippets:
            break
    return normalized


def _ensure_checkpoint_text_is_safe(*, summary: str, evidence_snippets: list[str], metadata: dict[str, Any] | None) -> None:
    parts = [summary, *evidence_snippets]
    if metadata is not None:
        parts.append(json.dumps(metadata, sort_keys=True, default=str))
    scan = scan_codex_memory_privacy("\n".join(parts))
    if scan.has_findings:
        kinds = sorted({finding.kind for finding in scan.findings})
        raise ValueError(
            "checkpoint capture rejected possible raw secret content; "
            f"finding_kinds={', '.join(kinds)}"
        )


def _checkpoint_idempotency_key(
    *,
    checkpoint_kind: CheckpointKind,
    title: str,
    summary: str,
    evidence_snippets: list[str],
    scope_type: CheckpointScopeType,
    scope_key: str,
    source_url: str | None,
    created_at: str | None,
) -> str:
    identity = {
        "checkpoint_kind": checkpoint_kind,
        "created_at": created_at,
        "evidence_sha256": hashlib.sha256("\n".join(evidence_snippets).encode()).hexdigest(),
        "scope_key": scope_key,
        "scope_type": scope_type,
        "source_url": source_url,
        "summary_sha256": hashlib.sha256(summary.encode()).hexdigest(),
        "title": title,
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return f"checkpoint:{hashlib.sha256(canonical.encode()).hexdigest()[:53]}"


def _build_checkpoint_body(*, summary: str, evidence_snippets: list[str]) -> str:
    lines = ["Summary:", summary.strip()]
    if evidence_snippets:
        lines.extend(["", "Evidence snippets:"])
        lines.extend(f"- {snippet}" for snippet in evidence_snippets)
    return "\n".join(lines)


def _join_tags(tags: list[str] | None) -> str | None:
    if not tags:
        return None
    cleaned = [tag.strip() for tag in tags if tag.strip()]
    return ",".join(cleaned) if cleaned else None


def _extract_error_detail(response: httpx.Response) -> str | dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        body = response.text.strip()
        return body or response.reason_phrase
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if isinstance(detail, dict):
            return detail
    return json.dumps(payload)


class PalaceApiError(RuntimeError):
    def __init__(self, *, status_code: int, method: str, path: str, detail: str | dict[str, Any]) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.detail = detail
        message = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True)
        super().__init__(f"Palace API error {status_code} for {method} {path}: {message}")


class McpToolOperationError(RuntimeError):
    """Stable public MCP failure that does not disclose provider internals."""

    def __init__(self, *, code: str, correlation_id: str) -> None:
        self.code = code
        self.correlation_id = correlation_id
        super().__init__(f"MCP operation failed: {code}; correlation_id={correlation_id}")


class McpHttpAuthError(Exception):
    def __init__(self, *, status_code: int, error: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.error = error
        self.detail = detail


@dataclass(frozen=True)
class McpHttpAuthResult:
    tenant_id: str
    client_id: str
    scopes: tuple[McpOperationScope, ...]
    # Verified credential of the HTTP caller. Backend calls made while serving
    # that caller reuse it, so the backend evaluates the caller's own grants
    # instead of the adapter's. Never logged and never put in an audit payload.
    credential_headers: tuple[tuple[str, str], ...] = ()


# Set for the duration of one streamable-HTTP MCP request by
# McpHttpAuthMiddleware. Unset on the stdio transport, where the adapter is the
# principal and there is no separate caller to impersonate.
_caller_credential_headers: ContextVar[tuple[tuple[str, str], ...] | None] = ContextVar(
    "palace_mcp_caller_credential_headers",
    default=None,
)
# Set only while a mapped MCP tool calls its backend method. This lets a
# forwarded API key declare the exact operation and destination scopes without
# inheriting the adapter's broader configured scope list.
_operation_required_scopes: ContextVar[tuple[McpOperationScope, ...] | None] = ContextVar(
    "palace_mcp_operation_required_scopes",
    default=None,
)


def _incoming_mcp_auth_headers(
    headers: Mapping[str, str],
    *,
    legacy_api_key_auth_enabled: bool,
) -> dict[str, str]:
    api_key = headers.get("x-api-key")
    if legacy_api_key_auth_enabled and api_key and api_key.strip():
        auth_headers = {"X-API-Key": api_key.strip()}
        mcp_scope = headers.get("x-mcp-scope")
        mcp_scopes = headers.get("x-mcp-scopes")
        if mcp_scope and mcp_scope.strip():
            auth_headers["X-MCP-Scope"] = mcp_scope.strip()
        if mcp_scopes and mcp_scopes.strip():
            auth_headers["X-MCP-Scopes"] = mcp_scopes.strip()
        return auth_headers

    authorization = headers.get("authorization")
    if authorization is None:
        raise McpHttpAuthError(
            status_code=401,
            error="invalid_token",
            detail="Missing API key or bearer token",
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise McpHttpAuthError(
            status_code=401,
            error="invalid_token",
            detail="Invalid Authorization header",
        )
    return {"Authorization": f"Bearer {token.strip()}"}


def _tenant_id_from_payload(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ValueError("whoami response was not an object")
    tenant_id = payload.get("tenant_id")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("whoami response did not include a tenant_id")
    return tenant_id.strip()


def _api_key_scopes_from_headers(credential_headers: Mapping[str, str]) -> tuple[McpOperationScope, ...]:
    scopes: list[McpOperationScope] = []
    for header_name in ("X-MCP-Scope", "X-MCP-Scopes"):
        raw_value = credential_headers.get(header_name)
        if raw_value is None:
            continue
        for part in raw_value.replace(",", " ").split():
            scope = part.strip()
            if not scope:
                continue
            if scope not in ALL_MCP_OPERATION_SCOPES:
                raise ValueError(f"API key MCP scope header included unsupported scope: {scope}")
            scopes.append(cast(McpOperationScope, scope))
    return tuple(dict.fromkeys(scopes))


def _auth_result_from_whoami(payload: Any, *, credential_headers: dict[str, str]) -> McpHttpAuthResult:
    tenant_id = _tenant_id_from_payload(payload)
    if "X-API-Key" in credential_headers:
        return McpHttpAuthResult(
            tenant_id=tenant_id,
            client_id="api-key",
            scopes=_api_key_scopes_from_headers(credential_headers),
            credential_headers=tuple(credential_headers.items()),
        )

    if not isinstance(payload, dict):
        raise ValueError("whoami response was not an object")
    if payload.get("auth_mode") != "mcp_oauth":
        raise ValueError("bearer whoami response did not include mcp_oauth auth_mode")
    raw_scopes = payload.get("allowed_scopes")
    if not isinstance(raw_scopes, list) or any(not isinstance(scope, str) for scope in raw_scopes):
        raise ValueError("bearer whoami response did not include valid allowed_scopes")
    scopes = tuple(scope for scope in raw_scopes if scope in ALL_MCP_OPERATION_SCOPES)
    if len(scopes) != len([scope for scope in raw_scopes if scope.strip()]):
        raise ValueError("bearer whoami response included unsupported allowed_scopes")
    client_id = payload.get("mcp_client_key")
    if not isinstance(client_id, str) or not client_id.strip():
        client_id = "mcp-oauth"
    return McpHttpAuthResult(
        tenant_id=tenant_id,
        client_id=client_id.strip(),
        scopes=scopes,
        credential_headers=tuple(credential_headers.items()),
    )


class McpHttpAuthVerifier:
    def __init__(
        self,
        settings: "SecondBrainMcpSettings",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport
        self._adapter_tenant_id: str | None = None

    async def verify(self, headers: Mapping[str, str]) -> McpHttpAuthResult:
        auth_headers = _incoming_mcp_auth_headers(
            headers,
            legacy_api_key_auth_enabled=self.settings.legacy_api_key_auth_enabled,
        )
        async with httpx.AsyncClient(
            base_url=self.settings.api_base_url,
            timeout=self.settings.timeout_seconds,
            headers={"User-Agent": "palaceoftruth-mcp-auth/0.1.0"},
            transport=self._transport,
        ) as client:
            auth_result = await self._auth_for_headers(client, auth_headers)
            adapter_tenant_id = await self._adapter_tenant(client)
        if auth_result.tenant_id != adapter_tenant_id:
            raise McpHttpAuthError(
                status_code=403,
                error="invalid_token",
                detail="MCP credential tenant does not match adapter tenant",
            )
        return auth_result

    async def _adapter_tenant(self, client: httpx.AsyncClient) -> str:
        if self._adapter_tenant_id is not None:
            return self._adapter_tenant_id
        try:
            payload = await SecondBrainApiClient(self.settings, client=client).whoami()
            tenant_id = _tenant_id_from_payload(payload)
        except Exception as exc:
            raise McpHttpAuthError(
                status_code=503,
                error="temporarily_unavailable",
                detail="MCP auth backend is unavailable",
            ) from exc
        self._adapter_tenant_id = tenant_id
        return tenant_id

    async def _auth_for_headers(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
    ) -> McpHttpAuthResult:
        validation_headers = {**headers, "X-Palace-Expected-Resource": "mcp"}
        try:
            response = await client.get("/api/v1/memory/whoami", headers=validation_headers)
        except httpx.HTTPError as exc:
            raise McpHttpAuthError(
                status_code=503,
                error="temporarily_unavailable",
                detail="MCP auth backend is unavailable",
            ) from exc

        if response.status_code in {401, 403}:
            raise McpHttpAuthError(
                status_code=403,
                error="invalid_token",
                detail="Invalid MCP credential",
            )
        if response.status_code >= 400:
            raise McpHttpAuthError(
                status_code=503,
                error="temporarily_unavailable",
                detail="MCP auth backend rejected validation",
            )
        try:
            return _auth_result_from_whoami(response.json(), credential_headers=headers)
        except (ValueError, json.JSONDecodeError) as exc:
            raise McpHttpAuthError(
                status_code=503,
                error="temporarily_unavailable",
                detail="MCP auth backend returned an invalid response",
            ) from exc


class McpHttpAuthMiddleware:
    def __init__(self, app: ASGIApp, verifier: McpHttpAuthVerifier) -> None:
        self.app = app
        self.verifier = verifier

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            auth_result = await self.verifier.verify(Headers(scope=scope))
        except McpHttpAuthError as exc:
            await self._send_auth_error(scope, receive, send, exc)
            return
        access_token = AccessToken(
            token="mcp-http-inbound",
            client_id=auth_result.client_id,
            scopes=list(auth_result.scopes),
        )
        context_token = auth_context_var.set(AuthenticatedUser(access_token))
        caller_token = _caller_credential_headers.set(auth_result.credential_headers or None)
        try:
            await self.app(scope, receive, send)
        finally:
            _caller_credential_headers.reset(caller_token)
            auth_context_var.reset(context_token)

    async def _send_auth_error(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        exc: McpHttpAuthError,
    ) -> None:
        headers_obj = Headers(scope=scope)
        host = headers_obj.get("host", "localhost")
        resource_metadata = f"https://{host}/.well-known/oauth-protected-resource/mcp"
        headers = {
            "WWW-Authenticate": (
                f'Bearer error="{exc.error}", '
                f'error_description="{exc.detail}", '
                f'resource_metadata="{resource_metadata}"'
            )
        }
        response = JSONResponse(
            {"error": exc.error, "error_description": exc.detail},
            status_code=exc.status_code,
            headers=headers,
        )
        await response(scope, receive, send)


@dataclass(slots=True)
class SecondBrainMcpSettings:
    api_base_url: str
    api_key: str | None
    bearer_token: str | None = None
    oauth_client_secret: str | None = None
    oauth_token_url: str | None = None
    oauth_resource: str | None = None
    oauth_audience: str | None = None
    timeout_seconds: float = 30.0
    client_key: str = "default"
    client_name: str = "Palace MCP adapter"
    client_scopes: tuple[McpOperationScope, ...] = DEFAULT_MCP_CLIENT_SCOPES
    app_version: str | None = None
    legacy_api_key_auth_enabled: bool = True
    # Forward the HTTP caller's own credential to the backend instead of the
    # adapter's. Set the env var to false only to fall back to the historic
    # adapter-as-principal behavior while diagnosing a rollout.
    forward_caller_identity: bool = True
    default_scope_type: ScopeType | None = None
    default_scope_key: str | None = None

    @classmethod
    def from_env(cls) -> "SecondBrainMcpSettings":
        api_key, _ = _env_value(PALACE_API_KEY_ENVS, "")
        bearer_token, _ = _env_value(PALACE_MCP_BEARER_TOKEN_ENVS)
        oauth_client_secret, _ = _env_value(PALACE_MCP_OAUTH_CLIENT_SECRET_ENVS)

        api_base_url, api_base_url_env = _env_value(PALACE_API_BASE_URL_ENVS, "http://127.0.0.1:8000")
        if not api_base_url:
            assert api_base_url_env is not None
            raise RuntimeError(f"{api_base_url_env} must not be blank")

        timeout_raw, timeout_env = _env_value(PALACE_MCP_TIMEOUT_ENVS, "30")
        assert timeout_raw is not None
        timeout_label = timeout_env or PALACE_MCP_TIMEOUT_ENVS[0]
        try:
            timeout_seconds = float(timeout_raw)
        except ValueError as exc:
            raise RuntimeError(f"{timeout_label} must be numeric") from exc
        if timeout_seconds <= 0:
            raise RuntimeError(f"{timeout_label} must be greater than zero")

        client_key, client_key_env = _env_value(PALACE_MCP_CLIENT_KEY_ENVS, "default")
        client_name, client_name_env = _env_value(PALACE_MCP_CLIENT_NAME_ENVS, "Palace MCP adapter")
        assert client_key is not None and client_name is not None
        if not client_key.strip():
            raise RuntimeError(f"{client_key_env or PALACE_MCP_CLIENT_KEY_ENVS[0]} must not be blank")
        if not client_name.strip():
            raise RuntimeError(f"{client_name_env or PALACE_MCP_CLIENT_NAME_ENVS[0]} must not be blank")

        scope_raw, scope_env = _env_value(PALACE_MCP_CLIENT_SCOPES_ENVS)
        client_scopes = DEFAULT_MCP_CLIENT_SCOPES
        if scope_raw is not None:
            cleaned_scopes = tuple(part.strip() for part in scope_raw.split(",") if part.strip())
            invalid = sorted(set(cleaned_scopes) - set(ALL_MCP_OPERATION_SCOPES))
            if invalid:
                label = scope_env or PALACE_MCP_CLIENT_SCOPES_ENVS[0]
                raise RuntimeError(f"{label} includes unsupported MCP scopes: {', '.join(invalid)}")
            client_scopes = cleaned_scopes or ALL_MCP_OPERATION_SCOPES

        app_version, _ = _env_value(PALACE_MCP_APP_VERSION_ENVS)
        legacy_api_key_auth_raw, legacy_api_key_auth_env = _env_value(
            PALACE_MCP_LEGACY_API_KEY_AUTH_ENABLED_ENVS,
            "true",
        )
        assert legacy_api_key_auth_raw is not None
        normalized_legacy_api_key_auth = legacy_api_key_auth_raw.strip().lower()
        if normalized_legacy_api_key_auth not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise RuntimeError(
                f"{legacy_api_key_auth_env or PALACE_MCP_LEGACY_API_KEY_AUTH_ENABLED_ENVS[0]} "
                "must be a boolean"
            )
        legacy_api_key_auth_enabled = normalized_legacy_api_key_auth in {"1", "true", "yes", "on"}
        forward_caller_identity_raw, forward_caller_identity_env = _env_value(
            PALACE_MCP_FORWARD_CALLER_IDENTITY_ENVS,
            "true",
        )
        assert forward_caller_identity_raw is not None
        normalized_forward_caller_identity = forward_caller_identity_raw.strip().lower()
        if normalized_forward_caller_identity not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise RuntimeError(
                f"{forward_caller_identity_env or PALACE_MCP_FORWARD_CALLER_IDENTITY_ENVS[0]} "
                "must be a boolean"
            )
        forward_caller_identity = normalized_forward_caller_identity in {"1", "true", "yes", "on"}
        config_defaults = _load_palace_config_defaults()
        default_scope_type_raw, default_scope_type_env = _env_value(
            PALACE_DEFAULT_SCOPE_TYPE_ENVS,
            config_defaults.get("scope_type"),
        )
        scope_key_default = None if default_scope_type_env is not None else config_defaults.get("scope_key")
        default_scope_key, default_scope_key_env = _env_value(
            PALACE_DEFAULT_SCOPE_KEY_ENVS,
            scope_key_default,
        )
        default_scope_type, default_scope_key = _normalize_default_scope(
            scope_type=default_scope_type_raw,
            scope_type_env=default_scope_type_env,
            scope_key=default_scope_key,
            scope_key_env=default_scope_key_env,
        )
        oauth_token_url, _ = _env_value(PALACE_MCP_OAUTH_TOKEN_URL_ENVS)
        if oauth_token_url is None:
            oauth_token_url = f"{api_base_url.rstrip('/')}/api/v1/memory/mcp/oauth/token"
        oauth_resource, _ = _env_value(PALACE_MCP_OAUTH_RESOURCE_ENVS)
        oauth_audience, _ = _env_value(PALACE_MCP_OAUTH_AUDIENCE_ENVS)
        if not api_key and not bearer_token and not oauth_client_secret:
            raise RuntimeError(
                f"{_env_names_for_error(PALACE_API_KEY_ENVS)}, "
                f"{_env_names_for_error(PALACE_MCP_BEARER_TOKEN_ENVS)}, or "
                f"{_env_names_for_error(PALACE_MCP_OAUTH_CLIENT_SECRET_ENVS)} is required for the MCP adapter"
            )
        return cls(
            api_base_url=api_base_url.rstrip("/"),
            api_key=api_key or None,
            bearer_token=bearer_token or None,
            oauth_client_secret=oauth_client_secret or None,
            oauth_token_url=oauth_token_url or None,
            oauth_resource=oauth_resource or None,
            oauth_audience=oauth_audience or None,
            timeout_seconds=timeout_seconds,
            client_key=client_key.strip(),
            client_name=client_name.strip(),
            client_scopes=client_scopes,  # type: ignore[arg-type]
            app_version=app_version or None,
            legacy_api_key_auth_enabled=legacy_api_key_auth_enabled,
            forward_caller_identity=forward_caller_identity,
            default_scope_type=default_scope_type,
            default_scope_key=default_scope_key,
        )


class OAuthClientCredentialsTokenClient:
    """Mint and cache MCP OAuth client-credentials tokens without exposing secrets."""

    _EXPIRY_MARGIN = timedelta(seconds=30)

    def __init__(
        self,
        settings: SecondBrainMcpSettings,
        client: httpx.AsyncClient,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._token: str | None = None
        self._expires_at: datetime | None = None

    async def get_token(self, *, resource: str) -> str:
        if self._token and (
            self._expires_at is None or self._expires_at > self._now() + self._EXPIRY_MARGIN
        ):
            return self._token
        if not self._settings.oauth_client_secret or not self._settings.oauth_token_url:
            raise RuntimeError("MCP bearer token or OAuth client secret is required")
        try:
            response = await self._client.post(
                self._settings.oauth_token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._settings.client_key,
                    "client_secret": self._settings.oauth_client_secret,
                    "scope": " ".join(self._settings.client_scopes),
                    "resource": resource,
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Palace OAuth token endpoint rejected client credentials (HTTP {exc.response.status_code})"
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError("Failed to reach Palace OAuth token endpoint") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError("Palace OAuth token endpoint returned a non-JSON response") from exc
        access_token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not isinstance(access_token, str) or not access_token.strip():
            raise RuntimeError("Palace OAuth token endpoint did not return access_token")
        if not isinstance(expires_in, int) or expires_in <= 0:
            raise RuntimeError("Palace OAuth token endpoint did not return a valid expires_in")
        self._token = access_token
        self._expires_at = self._now() + timedelta(seconds=expires_in)
        return access_token


class SecondBrainApiClient:
    def __init__(
        self,
        settings: SecondBrainMcpSettings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._client = client or httpx.AsyncClient(
            base_url=settings.api_base_url,
            timeout=settings.timeout_seconds,
            headers={"User-Agent": "palaceoftruth-mcp/0.1.0"},
        )
        self._owns_client = client is None
        self._tenant_id: str | None = None
        self._oauth_tokens = OAuthClientCredentialsTokenClient(settings, self._client)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        # Mandatory: every backend call has to state the scope it acts under, so
        # a new API method cannot silently send a request with no scope header.
        required_scope: McpOperationScope,
        use_caller_identity: bool = True,
    ) -> Any:
        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=await self._auth_headers(
                    required_scope=required_scope,
                    use_caller_identity=use_caller_identity,
                ),
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = _extract_error_detail(exc.response)
            raise PalaceApiError(
                status_code=exc.response.status_code,
                method=exc.request.method,
                path=exc.request.url.path,
                detail=detail,
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Failed to reach Palace API at {self.settings.api_base_url}: {exc}") from exc

        if response.content == b"":
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Palace API returned a non-JSON response for {method} {path}"
            ) from exc

    async def _auth_headers(
        self,
        *,
        required_scope: McpOperationScope,
        use_caller_identity: bool = True,
    ) -> dict[str, str]:
        caller_headers = self._caller_identity_headers(required_scope) if use_caller_identity else None
        if caller_headers is not None:
            return caller_headers
        if self.settings.bearer_token or self.settings.oauth_client_secret:
            token = await self._active_bearer_token()
            return {"Authorization": f"Bearer {token}"}
        if self.settings.api_key:
            # Both headers are narrowing requests against the grant stored on
            # the api_keys row; neither can add a scope the key does not hold.
            return {
                "X-API-Key": self.settings.api_key,
                "X-MCP-Scope": required_scope,
                "X-MCP-Scopes": ",".join(self.settings.client_scopes),
            }
        raise RuntimeError("MCP API key, bearer token, or OAuth client secret is required")

    def _caller_identity_headers(self, required_scope: McpOperationScope) -> dict[str, str] | None:
        """Credential of the HTTP caller this request is being served for.

        Returns None on the stdio transport, when forwarding is disabled, or
        when no caller credential was captured — the adapter's own credential
        is then used, as before.
        """
        if not self.settings.forward_caller_identity:
            return None
        captured = _caller_credential_headers.get()
        if not captured:
            return None
        headers = dict(captured)
        if "X-API-Key" in headers:
            # Narrow the forwarded key to the scope this one call acts under.
            headers["X-MCP-Scope"] = required_scope
            operation_scopes = _operation_required_scopes.get() or (required_scope,)
            headers.setdefault("X-MCP-Scopes", ",".join(operation_scopes))
        return headers

    def _selected_auth_mode(self) -> str:
        if self.settings.bearer_token:
            return "static_bearer"
        if self.settings.oauth_client_secret:
            return "oauth_client_credentials"
        if self.settings.api_key:
            return "api_key"
        return "missing"

    def _oauth_resource(self) -> str:
        token_url = self.settings.oauth_token_url
        if not token_url:
            token_url = f"{self.settings.api_base_url.rstrip('/')}/memory/mcp/oauth/token"
        parsed = urlsplit(token_url)
        configured_resource = self.settings.oauth_resource or self.settings.oauth_audience
        if configured_resource:
            configured = urlsplit(configured_resource)
            if configured.path.rstrip("/") != "/mcp":
                return configured_resource
            logger.warning("Ignoring legacy MCP OAuth resource %s for backend API calls", configured_resource)
        return urlunsplit((parsed.scheme, parsed.netloc, "/api/v1", "", ""))

    async def _active_bearer_token(self) -> str:
        if self.settings.bearer_token:
            return self.settings.bearer_token
        return await self._oauth_tokens.get_token(resource=self._oauth_resource())

    async def record_mcp_request_audit(
        self,
        *,
        operation: str,
        required_scope: McpOperationScope | None,
        params_summary: dict[str, Any],
        status: Literal["success", "error", "denied"],
        latency_ms: int | None,
        error_class: str | None,
    ) -> None:
        payload = {
            "client": {
                "client_key": self.settings.client_key,
                "display_name": self.settings.client_name,
                "allowed_scopes": list(self.settings.client_scopes),
                "metadata": {"transport": "mcp", "auth_mode": self._selected_auth_mode()},
            },
            "operation": operation,
            "required_scope": required_scope,
            "params_summary": params_summary,
            "status": status,
            "latency_ms": latency_ms,
            "error_class": error_class,
            "app_version": self.settings.app_version,
        }
        # Adapter telemetry, not a caller action: keep it on the adapter's own
        # credential so a read-only caller still produces an audit row.
        await self._request_json(
            "POST",
            "/api/v1/memory/mcp/audit",
            json_body=payload,
            required_scope="audit:write",
            use_caller_identity=False,
        )

    async def whoami(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/v1/memory/whoami", required_scope="read")
        tenant_id = payload.get("tenant_id")
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise RuntimeError("Palace API /memory/whoami did not return a tenant_id")
        self._tenant_id = tenant_id
        return payload

    async def tenant_id(self) -> str:
        if self._tenant_id is None:
            await self.whoami()
        assert self._tenant_id is not None
        return self._tenant_id

    async def promote_memory_to_shared(self, entry_id: str) -> dict[str, Any]:
        entry_id = str(uuid.UUID(entry_id))
        return await self._request_json(
            "POST", f"/api/v1/memory/entries/{entry_id}/promote-to-shared",
            json_body={}, required_scope="memory:promote_shared",
        )

    async def create_memory_entry(
        self,
        *,
        title: str,
        body: str,
        source: str,
        created_at: str | None,
        summary: str | None,
        tags: list[str] | None,
        scope_type: ScopeType,
        scope_key: str | None,
        source_url: str | None,
        created_by_role: str | None,
        metadata: dict[str, Any] | None,
        idempotency_key: str | None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        supersedes_entry_id: str | None = None,
        fact_kind: MemoryFactKind | None = None,
        webhook_url: str | None = None,
        enable_ai_enrichment: bool = False,
        relationship_policy: str = "immediate",
    ) -> dict[str, Any]:
        payload = {
            "tenant_id": await self.tenant_id(),
            "title": title,
            "body": body,
            "source": source,
            "created_at": _normalize_created_at(created_at),
            "summary": summary,
            "tags": tags or [],
            "scope": _build_scope(scope_type, scope_key),
            "source_url": source_url,
            "created_by_role": created_by_role,
            "metadata": metadata,
            "idempotency_key": idempotency_key,
            "valid_from": _normalize_optional_timestamp("valid_from", valid_from),
            "valid_until": _normalize_optional_timestamp("valid_until", valid_until),
            "supersedes_entry_id": (
                _validate_uuid_text("supersedes_entry_id", supersedes_entry_id)
                if supersedes_entry_id is not None
                else None
            ),
            "fact_kind": fact_kind,
            "webhook_url": webhook_url,
            "enable_ai_enrichment": enable_ai_enrichment,
            "relationship_policy": relationship_policy,
        }
        return await self._request_json("POST", "/api/v1/memory/entries", json_body=payload, required_scope="write")

    async def create_memory_entries_batch(
        self,
        *,
        entries: list[dict[str, Any]],
        default_source: str,
        default_scope_type: ScopeType,
        default_scope_key: str | None,
        default_relationship_policy: str,
    ) -> dict[str, Any]:
        tenant_id = await self.tenant_id()
        normalized_entries: list[dict[str, Any]] = []
        for index, raw_entry in enumerate(entries):
            if not isinstance(raw_entry, dict):
                raise ValueError("entries must contain objects")
            title = raw_entry.get("title")
            body = raw_entry.get("body")
            if not isinstance(title, str) or not title.strip():
                raise ValueError(f"entries[{index}].title must not be blank")
            if not isinstance(body, str) or not body.strip():
                raise ValueError(f"entries[{index}].body must not be blank")
            raw_scope_type = raw_entry.get("scope_type")
            scope_type = cast(ScopeType, raw_scope_type or default_scope_type)
            if "scope_key" in raw_entry:
                scope_key = cast(str | None, raw_entry.get("scope_key"))
            elif raw_scope_type is None or raw_scope_type == default_scope_type:
                scope_key = default_scope_key
            else:
                scope_key = None
            supersedes_entry_id = raw_entry.get("supersedes_entry_id")
            normalized_entries.append(
                {
                    "tenant_id": tenant_id,
                    "title": title,
                    "body": body,
                    "source": raw_entry.get("source") or default_source,
                    "created_at": _normalize_created_at(cast(str | None, raw_entry.get("created_at"))),
                    "summary": raw_entry.get("summary"),
                    "tags": raw_entry.get("tags") or [],
                    "scope": _build_scope(scope_type, scope_key),
                    "source_url": raw_entry.get("source_url"),
                    "created_by_role": raw_entry.get("created_by_role"),
                    "metadata": raw_entry.get("metadata"),
                    "idempotency_key": raw_entry.get("idempotency_key"),
                    "valid_from": _normalize_optional_timestamp(
                        "valid_from",
                        cast(str | None, raw_entry.get("valid_from")),
                    ),
                    "valid_until": _normalize_optional_timestamp(
                        "valid_until",
                        cast(str | None, raw_entry.get("valid_until")),
                    ),
                    "supersedes_entry_id": (
                        _validate_uuid_text("supersedes_entry_id", supersedes_entry_id)
                        if isinstance(supersedes_entry_id, str)
                        else None
                    ),
                    "fact_kind": raw_entry.get("fact_kind"),
                    "webhook_url": raw_entry.get("webhook_url"),
                    "enable_ai_enrichment": bool(raw_entry.get("enable_ai_enrichment", False)),
                    "relationship_policy": raw_entry.get("relationship_policy") or default_relationship_policy,
                }
            )
        return await self._request_json(
            "POST",
            "/api/v1/memory/entries:batch",
            json_body={"entries": normalized_entries},
            required_scope="write",
        )

    async def get_memory_job(self, job_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/api/v1/memory/jobs/{job_id}", required_scope="read")

    async def get_canon_digest(self) -> dict[str, Any]:
        return await self._request_json("GET", "/api/v1/canon/digest", required_scope="read")

    async def get_canon_page_slice(
        self,
        *,
        slug: str,
        max_chars: int | None,
        offset: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"offset": offset}
        if max_chars is not None:
            params["max_chars"] = max_chars
        return await self._request_json(
            "GET",
            f"/api/v1/canon/pages/{slug}/slice",
            params=params,
            required_scope="read",
        )

    async def search_canon(self, *, query: str, limit: int | None) -> dict[str, Any]:
        params: dict[str, Any] = {"q": query}
        if limit is not None:
            params["limit"] = limit
        return await self._request_json(
            "GET",
            "/api/v1/canon/search",
            params=params,
            required_scope="read",
        )

    async def list_memory_entries(
        self,
        *,
        scope_type: ScopeType,
        scope_key: str | None,
        tags: list[str] | None,
        tags_mode: Literal["any", "all"],
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        scope = _build_scope(scope_type, scope_key)
        params: dict[str, Any] = {
            "scope_type": scope["type"],
            "tags_mode": tags_mode,
            "limit": limit,
        }
        if "key" in scope:
            params["scope_key"] = scope["key"]
        if tags:
            params["tags"] = tags
        normalized_cursor = _normalize_optional_timestamp("cursor", cursor)
        if normalized_cursor:
            params["cursor"] = normalized_cursor
        return await self._request_json("GET", "/api/v1/memory/entries", params=params, required_scope="read")

    async def list_memory_scopes(
        self,
        *,
        limit: int,
        sample_limit: int,
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/memory/scopes",
            params={"limit": limit, "sample_limit": sample_limit},
            required_scope="read",
        )

    async def list_memory_jobs(
        self,
        *,
        status: MemoryJobStatusFilter | None,
        page: int,
        per_page: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
        }
        if status is not None:
            params["status"] = status
        return await self._request_json("GET", "/api/v1/memory/jobs", params=params, required_scope="read")

    async def list_taxonomy(
        self,
        *,
        kind: str | None,
        status: str | None,
        limit: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if kind is not None:
            params["kind"] = kind
        if status is not None:
            params["status"] = status
        return await self._request_json(
            "GET",
            "/api/v1/taxonomy/terms",
            params=params,
            required_scope="read",
        )

    async def get_graph(
        self,
        *,
        item_id: str | None,
        include_orphans: bool,
        node_limit: int,
        edge_limit: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "include_orphans": include_orphans,
            "node_limit": node_limit,
            "edge_limit": edge_limit,
        }
        if item_id is not None:
            params["item_id"] = _validate_uuid_text("item_id", item_id)
        return await self._request_json("GET", "/api/v1/graph", params=params, required_scope="read")

    async def get_item_relationships(self, *, item_id: str) -> dict[str, Any]:
        item_id = _validate_uuid_text("item_id", item_id)
        return await self._request_json("GET", f"/api/v1/items/{item_id}/related", required_scope="read")

    async def list_temporal_facts(
        self,
        *,
        current_only: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "current_only": current_only,
            "limit": limit,
        }
        return await self._request_json("GET", "/api/v1/palace/facts", params=params, required_scope="read")

    async def get_claim_support(
        self,
        *,
        status: str | None,
        limit: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if status is not None:
            params["status"] = status
        return await self._request_json("GET", "/api/v1/palace/claims/support", params=params, required_scope="read")

    async def get_answer_audit(
        self,
        *,
        claim_id: str | None,
        status: str | None,
        limit: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if claim_id is not None:
            params["claim_id"] = _validate_uuid_text("claim_id", claim_id)
        if status is not None:
            params["status"] = status
        return await self._request_json("GET", "/api/v1/palace/answers/audit", params=params, required_scope="read")

    async def get_palace_room(self, *, room_id: str) -> dict[str, Any]:
        room_id = _validate_uuid_text("room_id", room_id)
        return await self._request_json("GET", f"/api/v1/palace/rooms/{room_id}", required_scope="read")

    async def backfill_deferred_relationships(
        self,
        *,
        limit: int,
        defer_seconds: int,
    ) -> dict[str, Any]:
        payload = {
            "limit": limit,
            "defer_seconds": defer_seconds,
        }
        return await self._request_json(
            "POST",
            "/api/v1/memory/relationships/backfill",
            json_body=payload,
            required_scope="admin",
        )

    async def get_wakeup_brief(
        self,
        *,
        scope_type: WakeupBriefScopeType,
        scope_key: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"scope_type": scope_type}
        if scope_key is not None:
            params["scope_key"] = scope_key
        return await self._request_json("GET", "/api/v1/memory/wakeup-brief", params=params, required_scope="read")

    async def get_source_trust_summaries(
        self,
        *,
        item_ids: list[str],
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            "/api/v1/memory/source-trust-summaries",
            json_body={"item_ids": item_ids},
            required_scope="read",
        )

    async def retrieve_memory(
        self,
        *,
        query: str,
        limit: int,
        tags: list[str] | None,
        tags_mode: Literal["any", "all"],
        min_score: float | None,
        date_from: str | None,
        date_to: str | None,
        scope_type: ScopeType,
        scope_key: str | None,
        room_id: str | None,
        include_neighbor_chunks: bool = False,
        neighbor_chunk_window: int = 1,
        context_budget_chars: int | None = None,
    ) -> dict[str, Any]:
        payload = {
            "query": query,
            "limit": limit,
            "include_neighbor_chunks": include_neighbor_chunks,
            "neighbor_chunk_window": neighbor_chunk_window,
            "context_budget_chars": context_budget_chars,
            "tags": tags,
            "tags_mode": tags_mode,
            "min_score": min_score,
            "date_from": _normalize_optional_timestamp("date_from", date_from),
            "date_to": _normalize_optional_timestamp("date_to", date_to),
            "scope": _build_scope(scope_type, scope_key),
            "room_id": room_id,
        }
        return await self._request_json("POST", "/api/v1/memory/retrieve", json_body=payload, required_scope="read")

    async def retrieve_agent_memory(
        self,
        *,
        query: str,
        agent_scope_key: str | None,
        workspace_scope_keys: list[str] | None,
        session_scope_key: str | None,
        include_tenant_shared: bool,
        include_broad_corpus: bool,
        limit: int,
        candidate_limit: int | None,
        broad_candidate_limit: int | None,
        display_limit: int | None,
        context_budget_chars: int | None,
        tags: list[str] | None,
        tags_mode: Literal["any", "all"],
        min_score: float | None,
        date_from: str | None,
        date_to: str | None,
        room: str | None = None,
        wing: str | None = None,
        include_agent_scope_keys: list[str] | None = None,
        include_agent_scope_patterns: list[str] | None = None,
        agent_scope_pattern_limit: int = 5,
        include_all_permitted_agent_scopes: bool = False,
        access_reason: str | None = None,
        tenant_shared_policy: Literal["always", "fallback_only", "never"] = "always",
        broad_corpus_policy: Literal["default", "enabled", "disabled"] = "default",
        workspace_strict: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "query": query,
            "agent_scope_key": agent_scope_key,
            "include_agent_scope_keys": include_agent_scope_keys or [],
            "include_agent_scope_patterns": include_agent_scope_patterns or [],
            "agent_scope_pattern_limit": agent_scope_pattern_limit,
            "include_all_permitted_agent_scopes": include_all_permitted_agent_scopes,
            "access_reason": access_reason,
            "workspace_scope_keys": workspace_scope_keys or [],
            "session_scope_key": session_scope_key,
            "include_tenant_shared": include_tenant_shared,
            "tenant_shared_policy": tenant_shared_policy,
            "include_broad_corpus": include_broad_corpus,
            "broad_corpus_policy": broad_corpus_policy,
            "workspace_strict": workspace_strict,
            "limit": limit,
            "candidate_limit": candidate_limit,
            "broad_candidate_limit": broad_candidate_limit,
            "display_limit": display_limit,
            "context_budget_chars": context_budget_chars,
            "tags": tags,
            "tags_mode": tags_mode,
            "min_score": min_score,
            "date_from": _normalize_optional_timestamp("date_from", date_from),
            "date_to": _normalize_optional_timestamp("date_to", date_to),
        }
        if room is not None:
            payload["room"] = room
        if wing is not None:
            payload["wing"] = wing
        return await self._request_json("POST", "/api/v1/memory/retrieve-agent", json_body=payload, required_scope="read")

    async def semantic_recall_memory(
        self,
        *,
        query: str,
        scope_type: ScopeType,
        scope_key: str | None,
        top_k: int,
        candidate_limit: int | None,
        score_threshold: float | None,
        recall_max_tokens: int | None,
        context_budget_chars: int | None,
        valid_at: str | None,
        fact_kind_filter: list[MemoryFactKind] | None,
        date_from: str | None,
        date_to: str | None,
    ) -> dict[str, Any]:
        payload = {
            "query": query,
            "scope_type": scope_type,
            "scope_key": scope_key,
            "top_k": top_k,
            "candidate_limit": candidate_limit,
            "score_threshold": score_threshold,
            "recall_max_tokens": recall_max_tokens,
            "context_budget_chars": context_budget_chars,
            "valid_at": _normalize_optional_timestamp("valid_at", valid_at),
            "fact_kind_filter": fact_kind_filter,
            "date_from": _normalize_optional_timestamp("date_from", date_from),
            "date_to": _normalize_optional_timestamp("date_to", date_to),
        }
        return await self._request_json(
            "POST",
            "/api/v1/memory/semantic-recall",
            json_body=payload,
            required_scope="read",
        )

    async def retrieve_memory_trajectory(
        self,
        *,
        query: str,
        trajectory_subject: str | None,
        agent_scope_key: str | None,
        workspace_scope_keys: list[str] | None,
        session_scope_key: str | None,
        include_tenant_shared: bool,
        include_broad_corpus: bool,
        limit: int,
        candidate_limit: int | None,
        display_limit: int | None,
        context_budget_chars: int | None,
        tags: list[str] | None,
        tags_mode: Literal["any", "all"],
        min_score: float | None,
        date_from: str | None,
        date_to: str | None,
        include_agent_scope_keys: list[str] | None = None,
        include_all_permitted_agent_scopes: bool = False,
        access_reason: str | None = None,
        tenant_shared_policy: Literal["always", "fallback_only", "never"] = "always",
        broad_corpus_policy: Literal["default", "enabled", "disabled"] = "disabled",
        workspace_strict: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "query": query,
            "trajectory_subject": trajectory_subject,
            "agent_scope_key": agent_scope_key,
            "include_agent_scope_keys": include_agent_scope_keys or [],
            "include_all_permitted_agent_scopes": include_all_permitted_agent_scopes,
            "access_reason": access_reason,
            "workspace_scope_keys": workspace_scope_keys or [],
            "session_scope_key": session_scope_key,
            "include_tenant_shared": include_tenant_shared,
            "tenant_shared_policy": tenant_shared_policy,
            "include_broad_corpus": include_broad_corpus,
            "broad_corpus_policy": broad_corpus_policy,
            "workspace_strict": workspace_strict,
            "limit": limit,
            "candidate_limit": candidate_limit,
            "display_limit": display_limit,
            "context_budget_chars": context_budget_chars,
            "tags": tags,
            "tags_mode": tags_mode,
            "min_score": min_score,
            "date_from": _normalize_optional_timestamp("date_from", date_from),
            "date_to": _normalize_optional_timestamp("date_to", date_to),
        }
        return await self._request_json("POST", "/api/v1/memory/trajectory", json_body=payload, required_scope="read")

    async def get_retrieval_doctor(
        self,
        *,
        agent_scope_key: str | None,
        workspace_scope_keys: list[str] | None,
        session_scope_key: str | None,
        include_tenant_shared: bool,
        include_broad_corpus: bool,
        candidate_limit: int,
        broad_candidate_limit: int | None,
        display_limit: int,
        context_budget_chars: int | None,
        sample_probes: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        payload = {
            "agent_scope_key": agent_scope_key,
            "workspace_scope_keys": workspace_scope_keys or [],
            "session_scope_key": session_scope_key,
            "include_tenant_shared": include_tenant_shared,
            "include_broad_corpus": include_broad_corpus,
            "candidate_limit": candidate_limit,
            "broad_candidate_limit": broad_candidate_limit,
            "display_limit": display_limit,
            "context_budget_chars": context_budget_chars,
            "sample_probes": sample_probes or [],
        }
        return await self._request_json(
            "POST",
            "/api/v1/memory/retrieval-doctor",
            json_body=payload,
            required_scope="read",
        )

    async def search_items(
        self,
        *,
        query: str,
        limit: int,
        source_type: str | None,
        tags: list[str] | None,
        tags_mode: Literal["any", "all"],
        date_from: str | None,
        date_to: str | None,
        min_score: float | None,
    ) -> dict[str, Any]:
        payload = {
            "query": query,
            "limit": limit,
            "source_type": source_type,
            "tags": tags,
            "tags_mode": tags_mode,
            "date_from": _normalize_optional_timestamp("date_from", date_from),
            "date_to": _normalize_optional_timestamp("date_to", date_to),
            "min_score": min_score,
        }
        return await self._request_json("POST", "/api/v1/search", json_body=payload, required_scope="read")

    async def list_tags(self, *, prefix: str | None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if prefix is not None:
            params["q"] = prefix
        return await self._request_json("GET", "/api/v1/tags", params=params or None, required_scope="read")

    async def list_items(
        self,
        *,
        page: int,
        per_page: int,
        source_type: str | None,
        tags: list[str] | None,
        date_from: str | None,
        date_to: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
        }
        if source_type:
            params["source_type"] = source_type
        joined_tags = _join_tags(tags)
        if joined_tags:
            params["tags"] = joined_tags
        normalized_date_from = _normalize_optional_timestamp("date_from", date_from)
        normalized_date_to = _normalize_optional_timestamp("date_to", date_to)
        if normalized_date_from:
            params["date_from"] = normalized_date_from
        if normalized_date_to:
            params["date_to"] = normalized_date_to
        return await self._request_json("GET", "/api/v1/items", params=params, required_scope="read")


@dataclass(slots=True)
class SecondBrainMcpRuntime:
    settings: SecondBrainMcpSettings
    api: SecondBrainApiClient


@asynccontextmanager
async def app_lifespan(_: FastMCP) -> AsyncIterator[SecondBrainMcpRuntime]:
    settings = SecondBrainMcpSettings.from_env()
    api = SecondBrainApiClient(settings)
    try:
        yield SecondBrainMcpRuntime(settings=settings, api=api)
    finally:
        await api.aclose()


def _runtime(ctx: Context[ServerSession, SecondBrainMcpRuntime]) -> SecondBrainMcpRuntime:
    return ctx.request_context.lifespan_context


def _resolve_default_agent_scope_key(
    runtime: SecondBrainMcpRuntime,
    agent_scope_key: str | None,
    *,
    fallback: str = "codex",
) -> str | None:
    if agent_scope_key:
        return agent_scope_key
    if runtime.settings.default_scope_type == "agent" and runtime.settings.default_scope_key:
        return runtime.settings.default_scope_key
    return fallback


def _operation_scope(operation: str) -> McpOperationScope:
    """Required scope for one operation, from the table in app.mcp_scopes.

    Unmapped operations raise. A tool that ships without an authorization
    decision must fail, not silently collapse to "read".
    """
    return required_scope_for_operation(operation)


def _required_scopes_for_call(operation: str, params: dict[str, Any]) -> tuple[McpOperationScope, ...]:
    """Every scope this specific call needs, base operation plus destination.

    A write to an explicitly requested agent, workspace, or session scope also
    needs the matching write:<destination> scope. Only an explicit scope_type
    counts: an omitted one falls back to the client's configured default, which
    the client already holds by definition.
    """
    base_scope = _operation_scope(operation)
    scopes: list[McpOperationScope] = [base_scope]
    if operation == "palace_promote_to_shared":
        scopes.extend(("write", "write:agent"))
    if operation == "capture_checkpoint" and params.get("queue_relationship_backfill") is True:
        scopes.append("admin")
    if base_scope.startswith("write"):
        requested_types: list[str] = []
        requested_type = params.get("scope_type")
        if isinstance(requested_type, str):
            requested_types.append(requested_type)
        raw_types = params.get("scope_types")
        if isinstance(raw_types, (list, tuple, set, frozenset)):
            requested_types.extend(item for item in raw_types if isinstance(item, str))
        for scope_type in dict.fromkeys(requested_types):
            destination_scope = destination_scope_for(scope_type)
            if destination_scope is not None and destination_scope not in scopes:
                scopes.append(destination_scope)
    return tuple(scopes)


def _summarize_params(values: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for key, value in values.items():
        if key == "ctx":
            continue
        if key in SECRET_PARAM_KEYS:
            summary[key] = {"redacted": True, "present": value is not None}
        elif isinstance(value, str):
            summary[key] = value if len(value) <= 80 else {"length": len(value)}
        elif isinstance(value, list):
            summary[key] = {"count": len(value)}
        elif isinstance(value, dict):
            summary[key] = {"keys": sorted(str(item) for item in value.keys())}
        else:
            summary[key] = value
    return summary


def _summarize_trace_for_audit(trace: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = (
        "searched_scopes",
        "caller_agent_scope_key",
        "requested_agent_scope_keys",
        "authorized_agent_scope_keys",
        "denied_agent_scope_keys",
        "delegated_agent_policy_id",
        "delegated_agent_policy_source",
        "delegated_agent_decision",
        "delegated_agent_deny_reasons",
        "access_reason_required",
        "access_reason_present",
        "result_counts_by_scope",
        "workspace_strict",
        "workspace_scope_exhausted",
        "tenant_shared_policy",
        "tenant_shared_fallback_used",
        "broad_corpus_policy",
        "broad_corpus_searched",
        "broad_corpus_skipped_reason",
        "selected_scope_query_count",
        "selected_scope_result_count",
        "broad_result_count",
        "deduped_result_count",
        "context_budget_chars",
        "budget_truncated",
        "context_budget_truncated",
        "completeness_warnings",
    )
    return {
        key: trace[key]
        for key in allowed_keys
        if key in trace and trace[key] not in (None, [], {})
    }


def _summarize_result_for_audit(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    summary: dict[str, Any] = {}
    returned_item_ids: list[str] = []
    containers = [result]
    if isinstance(result.get("recent_memory"), dict):
        containers.append(result["recent_memory"])
    for container in containers:
        for collection_key in ("results", "items", "entries"):
            rows = container.get(collection_key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                item_id = row.get("item_id") or row.get("entry_id") or row.get("id")
                if item_id is not None and str(item_id) not in returned_item_ids:
                    returned_item_ids.append(str(item_id))
    if returned_item_ids:
        summary["returned_item_ids"] = returned_item_ids[:50]
    trace = result.get("trace")
    if isinstance(trace, dict):
        trace_summary = _summarize_trace_for_audit(trace)
        if trace_summary:
            summary["trace"] = trace_summary
    if "total" in result:
        summary["total"] = result["total"]
    results = result.get("results")
    if isinstance(results, list):
        summary["returned_result_count"] = len(results)
        scope_labels = []
        for row in results:
            if not isinstance(row, dict):
                continue
            label = row.get("retrieved_scope_label") or row.get("source_project")
            if isinstance(label, str) and label and label not in scope_labels:
                scope_labels.append(label)
        if scope_labels:
            summary["returned_scope_labels"] = scope_labels[:20]
    items = result.get("items")
    if isinstance(items, list):
        summary["returned_item_count"] = len(items)
        scope_labels = []
        for row in items:
            if not isinstance(row, dict):
                continue
            scope = row.get("scope")
            if not isinstance(scope, dict):
                continue
            scope_type = scope.get("type")
            scope_key = scope.get("key")
            if not isinstance(scope_type, str):
                continue
            label = scope_type if not scope_key else f"{scope_type}/{scope_key}"
            if label not in scope_labels:
                scope_labels.append(label)
        if scope_labels:
            summary["returned_scope_labels"] = scope_labels[:20]
    return summary


def _compact_memory_entries(payload: dict[str, Any], *, limit: int) -> dict[str, Any]:
    entries = payload.get("entries")
    if not isinstance(entries, list):
        entries = []
    compact_entries = []
    for entry in entries[:limit]:
        if not isinstance(entry, dict):
            continue
        compact_entries.append(
            {
                key: entry[key]
                for key in SESSION_CONTEXT_ENTRY_FIELDS
                if key in entry and entry[key] not in (None, [], {})
            }
        )
    return {
        "entries": compact_entries,
        "total": payload.get("total", len(compact_entries)),
        "limit": payload.get("limit", limit),
        "next_cursor": payload.get("next_cursor"),
    }


def _compact_source_trust_summary(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    compact = {
        key: value
        for key, value in payload.items()
        if key
        in {
            "item_id",
            "state",
            "source_record_id",
            "source_status",
            "chunk_count",
            "stale_reason",
            "warning",
            "source_title",
            "source_url",
        }
        and value not in (None, [], {})
    }
    return compact or None


def _compact_wakeup_brief(payload: dict[str, Any]) -> dict[str, Any]:
    compact = {
        key: payload[key]
        for key in SESSION_CONTEXT_WAKEUP_BRIEF_FIELDS
        if key in payload and payload[key] not in (None, [], {})
    }
    if "source_trust" in compact:
        source_trust = _compact_source_trust_summary(compact["source_trust"])
        if source_trust is not None:
            compact["source_trust"] = source_trust
        else:
            compact.pop("source_trust", None)
    return compact


def _compact_startup_decision_claims(payload: dict[str, Any]) -> dict[str, Any]:
    """Separate authoritative promoted decisions from warning-only audit results.

    The answer-audit endpoint is already tenant-bounded and redacts source bodies.
    Keep this projection narrower still: startup context needs decision text and
    stable source pointers, never source spans, previews, or raw source content.
    """
    items = payload.get("items")
    if not isinstance(items, list):
        items = []
    authoritative: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        source_pointers = []
        for source in item.get("sources", []):
            if not isinstance(source, dict):
                continue
            pointer = {
                key: source[key]
                for key in ("source_record_id", "source_chunk_id", "source_item_id", "support_role")
                if source.get(key) not in (None, [], {})
            }
            if pointer:
                source_pointers.append(pointer)
        raw_metadata = item.get("metadata")
        safe_metadata = (
            {key: raw_metadata[key] for key in SESSION_CONTEXT_DECISION_CLAIM_METADATA_FIELDS if key in raw_metadata}
            if isinstance(raw_metadata, dict)
            else {}
        )
        compact = {
            "id": item.get("object_id"),
            "key": item.get("object_key"),
            "decision": item.get("object_text"),
            "support_state": item.get("support_state"),
            "source_count": item.get("source_count", len(source_pointers)),
            "source_pointers": source_pointers,
            "metadata": safe_metadata,
        }
        compact = {key: value for key, value in compact.items() if value not in (None, [], {})}
        is_authoritative = (
            item.get("claim_status") == "active"
            and item.get("promotion_status") == "promoted"
            and item.get("support_state") == "source_backed"
            and item.get("audit_state") == "curated"
        )
        if is_authoritative:
            authoritative.append(compact)
        else:
            warning = item.get("warning") or item.get("audit_state") or "decision_claim_not_authoritative"
            warnings.append(
                {
                    "id": item.get("object_id"),
                    "key": item.get("object_key"),
                    "claim_status": item.get("claim_status"),
                    "support_state": item.get("support_state"),
                    "warning": warning,
                }
            )
    return {
        "status": "ok",
        "authoritative": authoritative,
        "warnings": warnings,
        "authoritative_count": len(authoritative),
        "warning_count": len(warnings),
        "entry_fields": list(SESSION_CONTEXT_DECISION_CLAIM_FIELDS),
    }


def _entry_item_id(entry: dict[str, Any]) -> str | None:
    raw_item_id = entry.get("source_item_id") or entry.get("item_id")
    if not isinstance(raw_item_id, str) or not raw_item_id.strip():
        return None
    try:
        return str(uuid.UUID(raw_item_id.strip()))
    except ValueError:
        return None


async def _attach_source_trust_to_scope(runtime: SecondBrainMcpRuntime, scope_payload: dict[str, Any]) -> None:
    entries = scope_payload.get("entries")
    if not isinstance(entries, list) or not entries:
        scope_payload["source_trust"] = {"status": "not_applicable", "entry_count": 0}
        return

    item_ids = list(
        dict.fromkeys(
            item_id
            for entry in entries
            if isinstance(entry, dict)
            for item_id in [_entry_item_id(entry)]
            if item_id is not None
        )
    )
    if not item_ids:
        scope_payload["source_trust"] = {"status": "not_applicable", "entry_count": 0}
        return

    try:
        payload = await runtime.api.get_source_trust_summaries(item_ids=item_ids)
    except Exception as exc:
        scope_payload["source_trust"] = {
            "status": "error",
            "warning": "source_trust_unavailable",
            "entry_count": len(item_ids),
            "error": {"class": type(exc).__name__, "message": str(exc)},
        }
        return

    summaries = payload.get("summaries") if isinstance(payload, dict) else None
    if not isinstance(summaries, list):
        summaries = []
    summaries_by_item_id = {
        str(summary["item_id"]): summary
        for summary in summaries
        if isinstance(summary, dict) and isinstance(summary.get("item_id"), str)
    }

    attached_count = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item_id = _entry_item_id(entry)
        if item_id is None:
            continue
        summary = summaries_by_item_id.get(item_id)
        if summary is None:
            continue
        compact_summary = _compact_source_trust_summary(summary)
        if compact_summary is None:
            continue
        entry["source_trust"] = compact_summary
        attached_count += 1

    status = "ok" if attached_count == len(item_ids) else "partial"
    scope_payload["source_trust"] = {
        "status": status,
        "entry_count": len(item_ids),
        "attached_count": attached_count,
        **({"warning": "source_trust_partial"} if status == "partial" else {}),
    }


async def _list_context_scope(
    runtime: SecondBrainMcpRuntime,
    *,
    scope_type: ScopeType,
    scope_key: str | None,
    tags: list[str] | None,
    tags_mode: Literal["any", "all"],
    limit: int,
) -> dict[str, Any]:
    try:
        payload = await runtime.api.list_memory_entries(
            scope_type=scope_type,
            scope_key=scope_key,
            tags=tags,
            tags_mode=tags_mode,
            limit=limit,
            cursor=None,
        )
        status = "ok"
        error = None
    except Exception as exc:
        payload = {"entries": [], "total": 0, "limit": limit, "next_cursor": None}
        status = "error"
        error = {"class": type(exc).__name__, "message": str(exc)}
    result = _compact_memory_entries(payload, limit=limit)
    result.update(
        {
            "status": status,
            "scope": _build_scope(scope_type, scope_key),
            "tags": tags or [],
            "tags_mode": tags_mode,
        }
    )
    if error:
        result["error"] = error
    return result


def _session_context_freshness(wakeup_brief: dict[str, Any], scopes: list[dict[str, Any]]) -> dict[str, Any]:
    warnings: list[str] = []
    if wakeup_brief.get("stale") is True:
        warnings.append("wakeup_brief_stale")
    freshness = wakeup_brief.get("freshness")
    if isinstance(freshness, str) and freshness.lower() not in {"fresh", "current", "ok"}:
        warnings.append(f"wakeup_brief_{freshness.lower()}")
    failed_scopes = [
        f"{scope.get('scope', {}).get('type')}/{scope.get('scope', {}).get('key', '')}".rstrip("/")
        for scope in scopes
        if scope.get("status") != "ok"
    ]
    if failed_scopes:
        warnings.append("partial_scope_context")
    source_trust_warning_scopes = [
        f"{scope.get('scope', {}).get('type')}/{scope.get('scope', {}).get('key', '')}".rstrip("/")
        for scope in scopes
        if isinstance(scope.get("source_trust"), dict)
        and scope["source_trust"].get("status") in {"error", "partial"}
    ]
    if source_trust_warning_scopes:
        warnings.append("source_trust_partial")
    empty_scopes = [
        f"{scope.get('scope', {}).get('type')}/{scope.get('scope', {}).get('key', '')}".rstrip("/")
        for scope in scopes
        if scope.get("status") == "ok" and not scope.get("entries")
    ]
    return {
        "status": "partial" if failed_scopes or source_trust_warning_scopes else "ready",
        "freshness": freshness,
        "stale": bool(wakeup_brief.get("stale")),
        "warnings": list(dict.fromkeys(warnings)),
        "empty_scopes": list(dict.fromkeys(empty_scopes)),
        "failed_scopes": failed_scopes,
        "source_trust_warning_scopes": list(dict.fromkeys(source_trust_warning_scopes)),
    }


def _session_context_follow_up_probes(
    *,
    agent_scope_key: str | None,
    workspace_scope_keys: list[str] | None,
    session_scope_key: str | None,
    include_tenant_shared: bool,
) -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = [
        {
            "purpose": "Focused recall across the same startup scopes.",
            "tool": "palace_search",
            "arguments": {
                "query": "<specific task or question>",
                "agent_scope_key": agent_scope_key,
                "workspace_scope_keys": workspace_scope_keys or [],
                "session_scope_key": session_scope_key,
                "include_tenant_shared": include_tenant_shared,
                "include_broad_corpus": False,
                "display_limit": 5,
                "context_budget_chars": 6000,
            },
        },
        {
            "purpose": "Inspect deterministic recent memory pointers for one scope.",
            "tool": "list_memory_entries",
            "arguments": {
                "scope_type": "agent",
                "scope_key": agent_scope_key,
                "limit": 10,
            },
        },
        {
            "purpose": "Inspect safe source support for startup decision claims before relying on a warning-only claim.",
            "tool": "get_claim_support",
            "arguments": {
                "status": "active",
                "limit": 25,
            },
        },
        {
            "purpose": "Write a resumable checkpoint only after reviewing the session state.",
            "tool": "capture_checkpoint",
            "arguments": {
                "title": "<checkpoint title>",
                "summary": "<concise summary>",
                "evidence_snippets": ["<non-sensitive evidence pointer>"],
                "scope_type": "agent",
                "scope_key": agent_scope_key,
                "dry_run": True,
            },
        },
    ]
    return probes


async def _record_audit_safely(
    runtime: SecondBrainMcpRuntime,
    *,
    operation: str,
    required_scope: McpOperationScope | None,
    params_summary: dict[str, Any],
    status: Literal["success", "error", "denied"],
    latency_ms: int | None,
    error_class: str | None,
) -> None:
    try:
        await runtime.api.record_mcp_request_audit(
            operation=operation,
            required_scope=required_scope,
            params_summary=params_summary,
            status=status,
            latency_ms=latency_ms,
            error_class=error_class,
        )
    except Exception:
        # Audit is best-effort from the adapter side so a logging outage does not
        # break existing local MCP clients. The server-side endpoint remains durable.
        return


async def _run_mcp_operation(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    *,
    operation: str,
    params: dict[str, Any],
    call: Callable[[], Awaitable[Any]],
) -> Any:
    runtime = _runtime(ctx)
    params_summary = _summarize_params(params)
    correlation_id = str(uuid.uuid4())
    params_summary["audit_request_id"] = correlation_id
    start = time.monotonic()
    try:
        required_scopes = _required_scopes_for_call(operation, params)
    except UnmappedMcpOperationError as exc:
        # Fail closed: an operation with no entry in MCP_OPERATION_SCOPES has
        # never had an authorization decision made for it.
        await _record_audit_safely(
            runtime,
            operation=operation,
            required_scope=None,
            params_summary=params_summary,
            status="denied",
            latency_ms=int((time.monotonic() - start) * 1000),
            error_class="UnmappedMcpOperationError",
        )
        raise PermissionError(str(exc)) from exc
    # The first entry is the operation scope; it is what the audit row records.
    required_scope = required_scopes[0]
    params_summary["required_scopes"] = list(required_scopes)

    async def _deny(message: str, missing: McpOperationScope) -> NoReturn:
        await _record_audit_safely(
            runtime,
            operation=operation,
            required_scope=missing,
            params_summary=params_summary,
            status="denied",
            latency_ms=int((time.monotonic() - start) * 1000),
            error_class="PermissionError",
        )
        raise PermissionError(message)

    client_scopes = set(runtime.settings.client_scopes)
    for scope in required_scopes:
        if scope not in client_scopes:
            await _deny(
                f"MCP client is not allowed to call {operation}; missing {scope} scope",
                scope,
            )
    caller_token = get_access_token()
    if caller_token is not None:
        params_summary["http_client_id"] = caller_token.client_id
        caller_scopes = set(caller_token.scopes)
        for scope in required_scopes:
            if scope not in caller_scopes:
                await _deny(
                    f"MCP HTTP caller is not allowed to call {operation}; missing {scope} scope",
                    scope,
                )
    operation_scope_token = _operation_required_scopes.set(required_scopes)
    try:
        result = await call()
    except Exception as exc:
        latency_ms = int((time.monotonic() - start) * 1000)
        await _record_audit_safely(
            runtime,
            operation=operation,
            required_scope=required_scope,
            params_summary=params_summary,
            status="error",
            latency_ms=latency_ms,
            error_class=type(exc).__name__,
        )
        if isinstance(exc, PalaceApiError) and exc.status_code < 500:
            raise
        if isinstance(exc, (PermissionError, ValueError, McpToolOperationError)):
            raise
        code = "upstream_failure" if isinstance(exc, (PalaceApiError, httpx.HTTPError)) else "internal_failure"
        logger.exception(
            "MCP operation failed operation=%s correlation_id=%s public_code=%s",
            operation,
            correlation_id,
            code,
        )
        raise McpToolOperationError(code=code, correlation_id=correlation_id) from exc
    finally:
        _operation_required_scopes.reset(operation_scope_token)
    latency_ms = int((time.monotonic() - start) * 1000)
    if operation in {"retrieve_agent_memory", "palace_context"}:
        result_summary = _summarize_result_for_audit(result)
        if result_summary:
            params_summary["result_summary"] = result_summary
    await _record_audit_safely(
        runtime,
        operation=operation,
        required_scope=required_scope,
        params_summary=params_summary,
        status="success",
        latency_ms=latency_ms,
        error_class=None,
    )
    return result


mcp = FastMCP(
    "Palace of Truth",
    instructions=(
        "Palace of Truth MCP adapter over the canonical REST memory and search API. "
        "PRECEDENCE: tenant canon outranks derived memory. Call palace_canon(action='digest') "
        "before answering questions about this tenant's identity, rules, naming, or procedures. "
        "Cite the page slug and revision. If canon is silent, say so before using derived recall. "
        "Order: canon > tenant_shared memory entries > derived room snapshots and temporal facts. "
        "Canon is read-only here; propose changes as candidate_canon_edit artifacts. "
        "Use palace_search, palace_remember, palace_checkpoint, and palace_context "
        "as Codex-friendly aliases for common agent memory workflows. "
        "Use create_memory_entry for durable memory writes, retrieve_memory for scoped recall, "
        "capture_checkpoint for safe Codex/Hermes checkpoint writes, "
        "list_memory_entries for deterministic scoped memory enumeration, "
        "get_wakeup_context for compact session-start recall, "
        "list_memory_scopes, retrieve_agent_memory, and retrieve_memory_trajectory for route-aware agent recall, "
        "get_wakeup_brief for startup context, list_memory_jobs for read-only job health, "
        "get_graph/get_item_relationships/list_temporal_facts/get_claim_support/get_answer_audit/get_palace_room "
        "for read-only graph, fact, claim-support, answer-audit, relationship, and room/tunnel inspection, "
        "backfill_deferred_relationships after bulk deferred memory writes, "
        "and search_items/list_items/list_tags for corpus discovery."
    ),
    json_response=True,
    stateless_http=True,
    lifespan=app_lifespan,
)


async def _connection_info_json(ctx: Context[ServerSession, SecondBrainMcpRuntime]) -> str:
    async def call() -> str:
        runtime = _runtime(ctx)
        tenant = await runtime.api.tenant_id()
        return json.dumps(
            {
                "api_base_url": runtime.settings.api_base_url,
                "tenant_id": tenant,
            },
            indent=2,
        )

    return await _run_mcp_operation(
        ctx,
        operation="connection_info",
        params={},
        call=call,
    )


@mcp.resource("palaceoftruth://connection")
async def palace_connection_info(ctx: Context[ServerSession, SecondBrainMcpRuntime]) -> str:
    """Return the active Palace API target and authenticated tenant."""
    return await _connection_info_json(ctx)


@mcp.resource("secondbrain://connection")
async def connection_info(ctx: Context[ServerSession, SecondBrainMcpRuntime]) -> str:
    """Compatibility alias for the active Palace API target and authenticated tenant."""
    return await _connection_info_json(ctx)


@mcp.tool()
async def whoami(ctx: Context[ServerSession, SecondBrainMcpRuntime]) -> dict[str, Any]:
    """Validate the configured API key and return the authenticated tenant."""
    return await _run_mcp_operation(
        ctx,
        operation="whoami",
        params={},
        call=lambda: _runtime(ctx).api.whoami(),
    )


@mcp.tool()
async def create_memory_entry(
    title: str,
    body: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    source: str = "mcp",
    created_at: str | None = None,
    summary: str | None = None,
    tags: list[str] | None = None,
    scope_type: ScopeType | None = None,
    scope_key: str | None = None,
    source_url: str | None = None,
    created_by_role: str | None = None,
    metadata: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    supersedes_entry_id: str | None = None,
    fact_kind: MemoryFactKind | None = None,
    webhook_url: str | None = None,
    enable_ai_enrichment: bool = False,
    relationship_policy: str = "immediate",
) -> dict[str, Any]:
    """Store durable agent memory in Palace without requiring the caller to provide tenant_id."""
    runtime = _runtime(ctx)
    resolved_scope_type, resolved_scope_key = _resolve_write_scope(
        runtime.settings,
        scope_type=scope_type,
        scope_key=scope_key,
        fallback_scope_type="tenant_shared",
        fallback_scope_key=None,
    )
    params = {
        "title": title,
        "body": body,
        "source": source,
        "created_at": created_at,
        "summary": summary,
        "tags": tags,
        "scope_type": resolved_scope_type,
        "scope_key": resolved_scope_key,
        "source_url": source_url,
        "created_by_role": created_by_role,
        "metadata": metadata,
        "idempotency_key": idempotency_key,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "supersedes_entry_id": supersedes_entry_id,
        "fact_kind": fact_kind,
        "webhook_url": webhook_url,
        "enable_ai_enrichment": enable_ai_enrichment,
        "relationship_policy": relationship_policy,
    }
    return await _run_mcp_operation(
        ctx,
        operation="create_memory_entry",
        params=params,
        call=lambda: runtime.api.create_memory_entry(
            title=title,
            body=body,
            source=source,
            created_at=created_at,
            summary=summary,
            tags=tags,
            scope_type=resolved_scope_type,
            scope_key=resolved_scope_key,
            source_url=source_url,
            created_by_role=created_by_role,
            metadata=metadata,
            idempotency_key=idempotency_key,
            valid_from=valid_from,
            valid_until=valid_until,
            supersedes_entry_id=supersedes_entry_id,
            fact_kind=fact_kind,
            webhook_url=webhook_url,
            enable_ai_enrichment=enable_ai_enrichment,
            relationship_policy=relationship_policy,
        ),
    )


@mcp.tool()
async def capture_checkpoint(
    title: str,
    summary: str,
    evidence_snippets: list[str],
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    scope_type: CheckpointScopeType,
    scope_key: str,
    checkpoint_kind: CheckpointKind = "manual",
    source: str = "mcp-checkpoint",
    created_at: str | None = None,
    tags: list[str] | None = None,
    source_url: str | None = None,
    created_by_role: str | None = "agent",
    metadata: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    relationship_policy: Literal["deferred", "immediate", "skip"] = "deferred",
    queue_relationship_backfill: bool = False,
    backfill_limit: int = 25,
    backfill_defer_seconds: int = 15,
    dry_run: bool = False,
    read_after_write: bool = True,
    enable_ai_enrichment: bool = False,
) -> dict[str, Any]:
    """Capture a safe Codex/Hermes checkpoint summary as scoped Palace memory."""

    async def call() -> dict[str, Any]:
        if _env_truthy(PALACE_MCP_CHECKPOINT_DISABLED_ENVS):
            raise RuntimeError("checkpoint capture is disabled by PALACEOFTRUTH_MCP_CHECKPOINT_CAPTURE_DISABLED")

        cleaned_summary = summary.strip()
        if not cleaned_summary:
            raise ValueError("summary must not be blank")
        normalized_evidence = _normalize_checkpoint_evidence(evidence_snippets)
        if not normalized_evidence:
            raise ValueError("evidence_snippets must include at least one non-blank snippet")
        cleaned_scope = _build_scope(scope_type, scope_key)
        cleaned_scope_key = cleaned_scope["key"]
        _ensure_checkpoint_text_is_safe(
            summary=cleaned_summary,
            evidence_snippets=normalized_evidence,
            metadata=metadata,
        )
        checkpoint_tags = [
            "checkpoint",
            "codex-checkpoint",
            f"checkpoint-{checkpoint_kind}",
            *(tags or []),
        ]
        deduped_tags = list(dict.fromkeys(tag.strip() for tag in checkpoint_tags if tag.strip()))
        final_idempotency_key = idempotency_key or _checkpoint_idempotency_key(
            checkpoint_kind=checkpoint_kind,
            title=title,
            summary=cleaned_summary,
            evidence_snippets=normalized_evidence,
            scope_type=scope_type,
            scope_key=cleaned_scope_key,
            source_url=source_url,
            created_at=created_at,
        )
        if len(final_idempotency_key) > 64:
            raise ValueError("idempotency_key must be 64 characters or fewer")

        checkpoint_metadata = {
            "checkpoint": {
                "schema_version": 1,
                "kind": checkpoint_kind,
                "evidence_snippet_count": len(normalized_evidence),
                "relationship_backfill_requested": queue_relationship_backfill and relationship_policy == "deferred",
            },
            "client_metadata": metadata or {},
        }
        body = _build_checkpoint_body(summary=cleaned_summary, evidence_snippets=normalized_evidence)
        request_summary = {
            "title": title,
            "scope": cleaned_scope,
            "tags": deduped_tags,
            "idempotency_key": final_idempotency_key,
            "relationship_policy": relationship_policy,
            "evidence_snippet_count": len(normalized_evidence),
        }
        if dry_run:
            return {
                "status": "dry_run",
                "accepted": False,
                "would_write": request_summary,
                "relationship_backfill": {"queued": False, "reason": "dry_run"},
            }

        runtime = _runtime(ctx)
        accepted = await runtime.api.create_memory_entry(
            title=title,
            body=body,
            source=source,
            created_at=created_at,
            summary=cleaned_summary,
            tags=deduped_tags,
            scope_type=scope_type,
            scope_key=cleaned_scope_key,
            source_url=source_url,
            created_by_role=created_by_role,
            metadata=checkpoint_metadata,
            idempotency_key=final_idempotency_key,
            webhook_url=None,
            enable_ai_enrichment=enable_ai_enrichment,
            relationship_policy=relationship_policy,
        )
        job_id = accepted.get("job_id")
        source_item_id = accepted.get("source_item_id")
        replayed = accepted.get("replayed") is True
        job_ack: dict[str, Any] | None = None
        should_read_after_write = read_after_write and isinstance(job_id, str) and job_id.strip()
        if replayed:
            should_read_after_write = should_read_after_write and isinstance(source_item_id, str) and source_item_id.strip()
        if should_read_after_write:
            job_ack = await runtime.api.get_memory_job(job_id)

        relationship_backfill: dict[str, Any] = {"queued": False}
        if replayed:
            relationship_backfill = {"queued": False, "reason": "replayed_duplicate"}
        elif queue_relationship_backfill and relationship_policy == "deferred":
            relationship_backfill = await runtime.api.backfill_deferred_relationships(
                limit=backfill_limit,
                defer_seconds=backfill_defer_seconds,
            )

        return {
            "status": accepted.get("status", "accepted"),
            "contract_status": accepted.get("contract_status", "accepted"),
            "replayed": replayed,
            "accepted": True,
            "job_id": job_id,
            "source_item_id": source_item_id,
            "accepted_as": accepted.get("accepted_as"),
            "scope": accepted.get("scope", cleaned_scope),
            "idempotency_key": final_idempotency_key,
            "poll_url": accepted.get("poll_url"),
            "poll_after_seconds": accepted.get("poll_after_seconds"),
            "retryable": accepted.get("retryable", False),
            "memory_job": job_ack,
            "relationship_backfill": relationship_backfill,
        }

    return await _run_mcp_operation(
        ctx,
        operation="capture_checkpoint",
        params={key: value for key, value in locals().items() if key != "call"},
        call=call,
    )


@mcp.tool()
async def palace_checkpoint(
    title: str,
    summary: str,
    evidence_snippets: list[str],
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    scope_type: CheckpointScopeType = "agent",
    scope_key: str = "codex",
    checkpoint_kind: CheckpointKind = "manual",
    source: str = "mcp-checkpoint",
    created_at: str | None = None,
    tags: list[str] | None = None,
    source_url: str | None = None,
    created_by_role: str | None = "agent",
    metadata: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    relationship_policy: Literal["deferred", "immediate", "skip"] = "deferred",
    queue_relationship_backfill: bool = False,
    backfill_limit: int = 25,
    backfill_defer_seconds: int = 15,
    dry_run: bool = False,
    read_after_write: bool = True,
    enable_ai_enrichment: bool = False,
) -> dict[str, Any]:
    """Codex-friendly alias for capture_checkpoint with agent/codex defaults."""
    return await capture_checkpoint(
        title=title,
        summary=summary,
        evidence_snippets=evidence_snippets,
        ctx=ctx,
        scope_type=scope_type,
        scope_key=scope_key,
        checkpoint_kind=checkpoint_kind,
        source=source,
        created_at=created_at,
        tags=tags,
        source_url=source_url,
        created_by_role=created_by_role,
        metadata=metadata,
        idempotency_key=idempotency_key,
        relationship_policy=relationship_policy,
        queue_relationship_backfill=queue_relationship_backfill,
        backfill_limit=backfill_limit,
        backfill_defer_seconds=backfill_defer_seconds,
        dry_run=dry_run,
        read_after_write=read_after_write,
        enable_ai_enrichment=enable_ai_enrichment,
    )


@mcp.tool()
async def palace_canon(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    action: Literal["digest", "get", "search"] = "digest",
    slug: str | None = None,
    query: str | None = None,
    max_chars: int | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> dict[str, Any]:
    """Read the tenant's authored canon. Canon is the top memory tier.

    Precedence: tenant canon outranks derived memory. Read the digest before
    answering questions about this tenant's identity, rules, naming, or
    procedures. Cite the page slug and revision. If canon is silent, say so
    before using derived recall.

    Order: canon > tenant_shared memory entries > derived room snapshots and
    temporal facts.

    Actions:
    - `digest` (default): the always-served tier. Identity, rules, and a capped
      page index. Call this on connect. A truncated digest returns `next`.
    - `get`: one page window. Requires `slug`. Defaults to a 6000 character
      window and never exceeds 12000; pass `offset` to continue a cut window.
      The whole page is never returned by default.
    - `search`: at most 8 hits of slug, section, and a 300 character snippet.
      Requires `query`. Bodies arrive as snippets only.

    Canon is authored by a human and is read-only through MCP. To propose a
    change, file a `candidate_canon_edit` artifact for human review.
    """
    if action == "digest":
        return await _run_mcp_operation(
            ctx,
            operation="canon_digest",
            params={"action": action},
            call=lambda: _runtime(ctx).api.get_canon_digest(),
        )
    if action == "get":
        if not slug:
            raise ValueError("palace_canon(action='get') requires a slug")
        return await _run_mcp_operation(
            ctx,
            operation="canon_get",
            params={"action": action, "slug": slug, "max_chars": max_chars, "offset": offset},
            call=lambda: _runtime(ctx).api.get_canon_page_slice(
                slug=slug,
                max_chars=max_chars,
                offset=offset,
            ),
        )
    if action == "search":
        if not query:
            raise ValueError("palace_canon(action='search') requires a query")
        return await _run_mcp_operation(
            ctx,
            operation="canon_search",
            params={"action": action, "query": query, "limit": limit},
            call=lambda: _runtime(ctx).api.search_canon(query=query, limit=limit),
        )
    raise ValueError(
        f"unknown palace_canon action: {action!r}. Use 'digest', 'get', or 'search'."
    )


@mcp.tool()
async def get_memory_job(
    job_id: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
) -> dict[str, Any]:
    """Poll a previously accepted memory job until it reaches a terminal state."""
    return await _run_mcp_operation(
        ctx,
        operation="get_memory_job",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_memory_job(job_id),
    )


@mcp.tool()
async def list_memory_entries(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    scope_type: ScopeType = "tenant_shared",
    scope_key: str | None = None,
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    limit: int = 20,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List recent memory entries for a scope without requiring a search query."""
    return await _run_mcp_operation(
        ctx,
        operation="list_memory_entries",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_memory_entries(
            scope_type=scope_type,
            scope_key=scope_key,
            tags=tags,
            tags_mode=tags_mode,
            limit=limit,
            cursor=cursor,
        ),
    )


@mcp.tool()
async def list_memory_scopes(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    limit: int = 50,
    sample_limit: int = 8,
) -> dict[str, Any]:
    """Discover available tenant memory scopes without returning raw memory content."""
    return await _run_mcp_operation(
        ctx,
        operation="list_memory_scopes",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_memory_scopes(
            limit=limit,
            sample_limit=sample_limit,
        ),
    )


@mcp.tool()
async def list_memory_jobs(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    status: MemoryJobStatusFilter | None = None,
    page: int = 1,
    per_page: int = 20,
) -> dict[str, Any]:
    """List recent memory jobs for read-only operational visibility; retry stays REST/UI-only."""
    return await _run_mcp_operation(
        ctx,
        operation="list_memory_jobs",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_memory_jobs(
            status=status,
            page=page,
            per_page=per_page,
        ),
    )


@mcp.tool()
async def list_taxonomy(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    kind: str | None = None,
    status: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Read the tenant's canonical vocabulary with aliases and merge targets.

    Use this before tagging so a tag matches a term instead of inventing a near
    duplicate. Read-only: the vocabulary is written by a human session only.
    """
    return await _run_mcp_operation(
        ctx,
        operation="list_taxonomy",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_taxonomy(
            kind=kind,
            status=status,
            limit=limit,
        ),
    )


@mcp.tool()
async def get_graph(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    item_id: str | None = None,
    include_orphans: bool = True,
    node_limit: int = 50,
    edge_limit: int = 100,
) -> dict[str, Any]:
    """Return a bounded tenant graph; pass item_id for a focused relationship neighborhood."""
    return await _run_mcp_operation(
        ctx,
        operation="get_graph",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_graph(
            item_id=item_id,
            include_orphans=include_orphans,
            node_limit=node_limit,
            edge_limit=edge_limit,
        ),
    )


@mcp.tool()
async def get_item_relationships(
    item_id: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
) -> dict[str, Any]:
    """Inspect read-only graph relationships around one visible item by source item id."""
    return await _run_mcp_operation(
        ctx,
        operation="get_item_relationships",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_item_relationships(item_id=item_id),
    )


@mcp.tool()
async def list_temporal_facts(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    current_only: bool = True,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """List traceable temporal facts with source item ids; no fact insertion or purge is exposed."""
    return await _run_mcp_operation(
        ctx,
        operation="list_temporal_facts",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_temporal_facts(
            current_only=current_only,
            limit=limit,
        ),
    )


@mcp.tool()
async def get_claim_support(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    status: Literal["draft", "active", "stale", "conflicted", "rejected", "superseded"] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Inspect compact read-only source support for decision claims."""
    return await _run_mcp_operation(
        ctx,
        operation="get_claim_support",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_claim_support(
            status=status,
            limit=limit,
        ),
    )


@mcp.tool()
async def get_answer_audit(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    claim_id: str | None = None,
    status: Literal["draft", "active", "stale", "conflicted", "rejected", "superseded"] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Inspect compact read-only answer audit state for decision claims."""
    return await _run_mcp_operation(
        ctx,
        operation="get_answer_audit",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_answer_audit(
            claim_id=claim_id,
            status=status,
            limit=limit,
        ),
    )


@mcp.tool()
async def get_palace_room(
    room_id: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
) -> dict[str, Any]:
    """Inspect a Palace room, memberships, representative items, and tunnel context by room id."""
    return await _run_mcp_operation(
        ctx,
        operation="get_palace_room",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_palace_room(room_id=room_id),
    )


@mcp.tool()
async def backfill_deferred_relationships(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    limit: int = 50,
    defer_seconds: int = 15,
) -> dict[str, Any]:
    """Queue relationship extraction for deferred memory writes; job retry remains REST/UI-only."""
    return await _run_mcp_operation(
        ctx,
        operation="backfill_deferred_relationships",
        params=locals(),
        call=lambda: _runtime(ctx).api.backfill_deferred_relationships(
            limit=limit,
            defer_seconds=defer_seconds,
        ),
    )


@mcp.tool()
async def get_wakeup_brief(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    scope_type: WakeupBriefScopeType = "tenant",
    scope_key: str | None = None,
) -> dict[str, Any]:
    """Load the latest Palace wake-up brief for session-start context."""
    return await _run_mcp_operation(
        ctx,
        operation="get_wakeup_brief",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_wakeup_brief(
            scope_type=scope_type,
            scope_key=scope_key,
        ),
    )


@mcp.tool()
async def retrieve_memory(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    limit: int = 5,
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    min_score: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    scope_type: ScopeType = "tenant_shared",
    scope_key: str | None = None,
    room_id: str | None = None,
    include_neighbor_chunks: bool = False,
    neighbor_chunk_window: int = 1,
    context_budget_chars: int | None = None,
) -> dict[str, Any]:
    """Retrieve scoped memory entries using the canonical Palace memory contract."""
    return await _run_mcp_operation(
        ctx,
        operation="retrieve_memory",
        params=locals(),
        call=lambda: _runtime(ctx).api.retrieve_memory(
            query=query,
            limit=limit,
            tags=tags,
            tags_mode=tags_mode,
            min_score=min_score,
            date_from=date_from,
            date_to=date_to,
            scope_type=scope_type,
            scope_key=scope_key,
            room_id=room_id,
            include_neighbor_chunks=include_neighbor_chunks,
            neighbor_chunk_window=neighbor_chunk_window,
            context_budget_chars=context_budget_chars,
        ),
    )


@mcp.tool()
async def retrieve_agent_memory(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    agent_scope_key: str | None = None,
    include_agent_scope_keys: list[str] | None = None,
    include_agent_scope_patterns: list[str] | None = None,
    agent_scope_pattern_limit: int = 5,
    include_all_permitted_agent_scopes: bool = False,
    access_reason: str | None = None,
    workspace_scope_keys: list[str] | None = None,
    session_scope_key: str | None = None,
    include_tenant_shared: bool = True,
    tenant_shared_policy: Literal["always", "fallback_only", "never"] = "always",
    include_broad_corpus: bool = True,
    broad_corpus_policy: Literal["default", "enabled", "disabled"] = "default",
    workspace_strict: bool = False,
    limit: int = 5,
    candidate_limit: int | None = None,
    broad_candidate_limit: int | None = None,
    display_limit: int | None = None,
    context_budget_chars: int | None = None,
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    min_score: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    room: str | None = None,
    wing: str | None = None,
) -> dict[str, Any]:
    """Retrieve agent context across allowed own-agent, selected workspace, shared, and public corpus routes."""
    runtime = _runtime(ctx)
    resolved_agent_scope_key = _resolve_default_agent_scope_key(runtime, agent_scope_key)
    params = {
        key: value
        for key, value in locals().items()
        if key not in {"runtime", "resolved_agent_scope_key", "params"}
    }
    params["agent_scope_key"] = resolved_agent_scope_key
    return await _run_mcp_operation(
        ctx,
        operation="retrieve_agent_memory",
        params=params,
        call=lambda: runtime.api.retrieve_agent_memory(
            query=query,
            agent_scope_key=resolved_agent_scope_key,
            include_agent_scope_keys=include_agent_scope_keys,
            include_agent_scope_patterns=include_agent_scope_patterns,
            agent_scope_pattern_limit=agent_scope_pattern_limit,
            include_all_permitted_agent_scopes=include_all_permitted_agent_scopes,
            access_reason=access_reason,
            workspace_scope_keys=workspace_scope_keys,
            session_scope_key=session_scope_key,
            include_tenant_shared=include_tenant_shared,
            tenant_shared_policy=tenant_shared_policy,
            include_broad_corpus=include_broad_corpus,
            broad_corpus_policy=broad_corpus_policy,
            workspace_strict=workspace_strict,
            limit=limit,
            candidate_limit=candidate_limit,
            broad_candidate_limit=broad_candidate_limit,
            display_limit=display_limit,
            context_budget_chars=context_budget_chars,
            tags=tags,
            tags_mode=tags_mode,
            min_score=min_score,
            date_from=date_from,
            date_to=date_to,
            room=room,
            wing=wing,
        ),
    )


@mcp.tool()
async def retrieve_memory_trajectory(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    trajectory_subject: str | None = None,
    agent_scope_key: str | None = "codex",
    include_agent_scope_keys: list[str] | None = None,
    include_all_permitted_agent_scopes: bool = False,
    access_reason: str | None = None,
    workspace_scope_keys: list[str] | None = None,
    session_scope_key: str | None = None,
    include_tenant_shared: bool = True,
    tenant_shared_policy: Literal["always", "fallback_only", "never"] = "always",
    include_broad_corpus: bool = False,
    broad_corpus_policy: Literal["default", "enabled", "disabled"] = "disabled",
    workspace_strict: bool = False,
    limit: int = 10,
    candidate_limit: int | None = None,
    display_limit: int | None = None,
    context_budget_chars: int | None = None,
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    min_score: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Return an ordered, source-spanned timeline from scoped conversation facts."""
    return await _run_mcp_operation(
        ctx,
        operation="retrieve_memory_trajectory",
        params=locals(),
        call=lambda: _runtime(ctx).api.retrieve_memory_trajectory(
            query=query,
            trajectory_subject=trajectory_subject,
            agent_scope_key=agent_scope_key,
            include_agent_scope_keys=include_agent_scope_keys,
            include_all_permitted_agent_scopes=include_all_permitted_agent_scopes,
            access_reason=access_reason,
            workspace_scope_keys=workspace_scope_keys,
            session_scope_key=session_scope_key,
            include_tenant_shared=include_tenant_shared,
            tenant_shared_policy=tenant_shared_policy,
            include_broad_corpus=include_broad_corpus,
            broad_corpus_policy=broad_corpus_policy,
            workspace_strict=workspace_strict,
            limit=limit,
            candidate_limit=candidate_limit,
            display_limit=display_limit,
            context_budget_chars=context_budget_chars,
            tags=tags,
            tags_mode=tags_mode,
            min_score=min_score,
            date_from=date_from,
            date_to=date_to,
        ),
    )


@mcp.tool()
async def palace_search(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    agent_scope_key: str | None = None,
    include_agent_scope_keys: list[str] | None = None,
    include_agent_scope_patterns: list[str] | None = None,
    agent_scope_pattern_limit: int = 5,
    include_all_permitted_agent_scopes: bool = False,
    access_reason: str | None = None,
    workspace_scope_keys: list[str] | None = None,
    session_scope_key: str | None = None,
    include_tenant_shared: bool = True,
    tenant_shared_policy: Literal["always", "fallback_only", "never"] = "always",
    include_broad_corpus: bool = False,
    broad_corpus_policy: Literal["default", "enabled", "disabled"] = "default",
    workspace_strict: bool = False,
    limit: int = 5,
    candidate_limit: int | None = None,
    broad_candidate_limit: int | None = None,
    display_limit: int | None = None,
    context_budget_chars: int | None = None,
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    min_score: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    room: str | None = None,
    wing: str | None = None,
) -> dict[str, Any]:
    """Codex-friendly alias for route-aware Palace memory recall."""
    return await retrieve_agent_memory(
        query=query,
        ctx=ctx,
        agent_scope_key=agent_scope_key,
        include_agent_scope_keys=include_agent_scope_keys,
        include_agent_scope_patterns=include_agent_scope_patterns,
        agent_scope_pattern_limit=agent_scope_pattern_limit,
        include_all_permitted_agent_scopes=include_all_permitted_agent_scopes,
        access_reason=access_reason,
        workspace_scope_keys=workspace_scope_keys,
        session_scope_key=session_scope_key,
        include_tenant_shared=include_tenant_shared,
        tenant_shared_policy=tenant_shared_policy,
        include_broad_corpus=include_broad_corpus,
        broad_corpus_policy=broad_corpus_policy,
        workspace_strict=workspace_strict,
        limit=limit,
        candidate_limit=candidate_limit,
        broad_candidate_limit=broad_candidate_limit,
        display_limit=display_limit,
        context_budget_chars=context_budget_chars,
        tags=tags,
        tags_mode=tags_mode,
        min_score=min_score,
        date_from=date_from,
        date_to=date_to,
        room=room,
        wing=wing,
    )


@mcp.tool()
async def palace_fact_recall(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    scope_type: ScopeType | None = None,
    scope_key: str | None = None,
    top_k: int = 8,
    candidate_limit: int | None = None,
    score_threshold: float | None = None,
    recall_max_tokens: int | None = 1500,
    context_budget_chars: int | None = None,
    valid_at: str | None = None,
    fact_kind_filter: list[MemoryFactKind] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Strict-scope curated fact recall with temporal filters and provenance."""
    runtime = _runtime(ctx)
    resolved_scope_type, resolved_scope_key = _resolve_write_scope(
        runtime.settings,
        scope_type=scope_type,
        scope_key=scope_key,
        fallback_scope_type="tenant_shared",
        fallback_scope_key=None,
    )
    params = {
        "query": query,
        "scope_type": resolved_scope_type,
        "scope_key": resolved_scope_key,
        "top_k": top_k,
        "candidate_limit": candidate_limit,
        "score_threshold": score_threshold,
        "recall_max_tokens": recall_max_tokens,
        "context_budget_chars": context_budget_chars,
        "valid_at": valid_at,
        "fact_kind_filter": fact_kind_filter,
        "date_from": date_from,
        "date_to": date_to,
    }
    return await _run_mcp_operation(
        ctx,
        operation="palace_fact_recall",
        params=params,
        call=lambda: runtime.api.semantic_recall_memory(
            query=query,
            scope_type=resolved_scope_type,
            scope_key=resolved_scope_key,
            top_k=top_k,
            candidate_limit=candidate_limit,
            score_threshold=score_threshold,
            recall_max_tokens=recall_max_tokens,
            context_budget_chars=context_budget_chars,
            valid_at=valid_at,
            fact_kind_filter=fact_kind_filter,
            date_from=date_from,
            date_to=date_to,
        ),
    )


@mcp.tool()
async def palace_semantic_recall(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    scope_type: ScopeType | None = None,
    scope_key: str | None = None,
    top_k: int = 8,
    candidate_limit: int | None = None,
    score_threshold: float | None = None,
    recall_max_tokens: int | None = 1500,
    context_budget_chars: int | None = None,
    valid_at: str | None = None,
    fact_kind_filter: list[MemoryFactKind] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """One-release compatibility alias for palace_fact_recall."""
    runtime = _runtime(ctx)
    resolved_scope_type, resolved_scope_key = _resolve_write_scope(
        runtime.settings,
        scope_type=scope_type,
        scope_key=scope_key,
        fallback_scope_type="tenant_shared",
        fallback_scope_key=None,
    )
    params = {
        "query": query,
        "scope_type": resolved_scope_type,
        "scope_key": resolved_scope_key,
        "top_k": top_k,
        "candidate_limit": candidate_limit,
        "score_threshold": score_threshold,
        "recall_max_tokens": recall_max_tokens,
        "context_budget_chars": context_budget_chars,
        "valid_at": valid_at,
        "fact_kind_filter": fact_kind_filter,
        "date_from": date_from,
        "date_to": date_to,
    }
    return await _run_mcp_operation(
        ctx,
        operation="palace_semantic_recall",
        params=params,
        call=lambda: runtime.api.semantic_recall_memory(
            query=query,
            scope_type=resolved_scope_type,
            scope_key=resolved_scope_key,
            top_k=top_k,
            candidate_limit=candidate_limit,
            score_threshold=score_threshold,
            recall_max_tokens=recall_max_tokens,
            context_budget_chars=context_budget_chars,
            valid_at=valid_at,
            fact_kind_filter=fact_kind_filter,
            date_from=date_from,
            date_to=date_to,
        ),
    )


@mcp.tool()
async def palace_promote_to_shared(
    entry_id: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
) -> dict[str, Any]:
    """Copy an existing own-agent memory to tenant_shared, preserving the source.

    Requires a bound agent and the explicit memory:promote_shared, write, and
    write:agent grants. Use a memory entry UUID, not a source item or job UUID.
    Repeat calls replay the same promotion; the normal job contract applies.
    """
    entry_id = str(uuid.UUID(entry_id))
    return await _run_mcp_operation(
        ctx,
        operation="palace_promote_to_shared",
        params={"entry_id": entry_id},
        call=lambda: _runtime(ctx).api.promote_memory_to_shared(entry_id),
    )


@mcp.tool()
async def palace_remember(
    title: str,
    body: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    source: str = "codex",
    created_at: str | None = None,
    summary: str | None = None,
    tags: list[str] | None = None,
    scope_type: ScopeType | None = None,
    scope_key: str | None = None,
    source_url: str | None = None,
    created_by_role: str | None = "agent",
    metadata: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    supersedes_entry_id: str | None = None,
    fact_kind: MemoryFactKind | None = None,
    webhook_url: str | None = None,
    enable_ai_enrichment: bool = False,
    relationship_policy: str = "immediate",
    placement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write durable memory only to an explicit or configured scoped destination.

    Returns ``scope_not_configured`` with ``retryable=false`` without writing when
    no complete destination is supplied. ``tenant_shared`` is allowed only when
    requested explicitly with ``scope_type=\"tenant_shared\"``.
    """
    runtime = _runtime(ctx)
    resolved_scope = _resolve_remember_scope(
        runtime.settings,
        scope_type=scope_type,
        scope_key=scope_key,
    )
    if isinstance(resolved_scope, dict):
        return resolved_scope
    resolved_scope_type, resolved_scope_key = resolved_scope
    if placement is not None:
        # An explicit placement beats every derived signal. It rides in the
        # item metadata under the key the placement router reads first, and it
        # is optional, so a caller that never sends it behaves as before.
        if not isinstance(placement, dict):
            raise ValueError("placement must be an object with wing and/or room")
        placement_wing = str(placement.get("wing") or "").strip()
        placement_room = str(placement.get("room") or "").strip()
        if not placement_wing and not placement_room:
            raise ValueError("placement needs a wing or a room")
        metadata = {
            **(metadata or {}),
            "palace": {
                "wing": placement_wing or None,
                "room": placement_room or None,
            },
        }
    return await create_memory_entry(
        title=title,
        body=body,
        ctx=ctx,
        source=source,
        created_at=created_at,
        summary=summary,
        tags=tags,
        scope_type=resolved_scope_type,
        scope_key=resolved_scope_key,
        source_url=source_url,
        created_by_role=created_by_role,
        metadata=metadata,
        idempotency_key=idempotency_key,
        valid_from=valid_from,
        valid_until=valid_until,
        supersedes_entry_id=supersedes_entry_id,
        fact_kind=fact_kind,
        webhook_url=webhook_url,
        enable_ai_enrichment=enable_ai_enrichment,
        relationship_policy=relationship_policy,
    )


@mcp.tool()
async def palace_remember_bulk(
    entries: list[dict[str, Any]],
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    default_source: str = "codex",
    default_scope_type: ScopeType | None = None,
    default_scope_key: str | None = None,
    default_relationship_policy: str = "immediate",
) -> dict[str, Any]:
    """Batch durable memory writes only with explicit or configured destinations.

    Returns ``scope_not_configured`` with ``retryable=false`` before any write
    when the batch default or an entry relies on scope-key-only inference.
    """
    runtime = _runtime(ctx)
    resolved_scope = _resolve_remember_bulk_scope(
        runtime.settings,
        entries=entries,
        default_scope_type=default_scope_type,
        default_scope_key=default_scope_key,
    )
    if isinstance(resolved_scope, dict):
        return resolved_scope
    resolved_scope_type, resolved_scope_key = resolved_scope
    explicit_scope_types = {
        scope_type
        for entry in entries
        if isinstance(entry, dict)
        for scope in [entry.get("scope")]
        if isinstance(scope, dict)
        for scope_type in [scope.get("type")]
        if isinstance(scope_type, str)
    }
    return await _run_mcp_operation(
        ctx,
        operation="create_memory_entries_batch",
        params={
            "entries": entries,
            "default_source": default_source,
            "scope_type": resolved_scope_type,
            "scope_types": sorted(explicit_scope_types | {resolved_scope_type}),
            "default_scope_key": resolved_scope_key,
            "default_relationship_policy": default_relationship_policy,
        },
        call=lambda: runtime.api.create_memory_entries_batch(
            entries=entries,
            default_source=default_source,
            default_scope_type=resolved_scope_type,
            default_scope_key=resolved_scope_key,
            default_relationship_policy=default_relationship_policy,
        ),
    )


@mcp.tool()
async def palace_context(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    memory_scope_type: ScopeType = "agent",
    memory_scope_key: str | None = "codex",
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    limit: int = 10,
    cursor: str | None = None,
    wakeup_scope_type: WakeupBriefScopeType = "tenant",
    wakeup_scope_key: str | None = None,
) -> dict[str, Any]:
    """Load startup wake-up context plus recent scoped memory metadata."""
    async def call() -> dict[str, Any]:
        wakeup_brief = await get_wakeup_brief(
            ctx=ctx,
            scope_type=wakeup_scope_type,
            scope_key=wakeup_scope_key,
        )
        recent_memory = await list_memory_entries(
            ctx=ctx,
            scope_type=memory_scope_type,
            scope_key=memory_scope_key,
            tags=tags,
            tags_mode=tags_mode,
            limit=limit,
            cursor=cursor,
        )
        return {
            "wakeup_brief": wakeup_brief,
            "recent_memory": recent_memory,
        }

    return await _run_mcp_operation(
        ctx,
        operation="palace_context",
        params={key: value for key, value in locals().items() if key != "call"},
        call=call,
    )


@mcp.tool()
async def get_wakeup_context(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    agent_scope_key: str | None = "codex",
    workspace_scope_keys: list[str] | None = None,
    session_scope_key: str | None = None,
    include_tenant_shared: bool = True,
    wakeup_scope_type: WakeupBriefScopeType = "tenant",
    wakeup_scope_key: str | None = None,
    memory_limit_per_scope: int = 5,
    checkpoint_limit_per_scope: int = 3,
    include_recent_jobs: bool = True,
) -> dict[str, Any]:
    """Return compact session-start memory context with provenance pointers and readiness signals."""

    async def call() -> dict[str, Any]:
        if memory_limit_per_scope < 0:
            raise ValueError("memory_limit_per_scope must be 0 or greater")
        if checkpoint_limit_per_scope < 0:
            raise ValueError("checkpoint_limit_per_scope must be 0 or greater")

        runtime = _runtime(ctx)
        tenant = await runtime.api.whoami()
        wakeup_brief = _compact_wakeup_brief(
            await runtime.api.get_wakeup_brief(
                scope_type=wakeup_scope_type,
                scope_key=wakeup_scope_key,
            )
        )

        selected_scopes: list[tuple[ScopeType, str | None]] = []
        if agent_scope_key:
            selected_scopes.append(("agent", agent_scope_key))
        for workspace_scope_key in workspace_scope_keys or []:
            if workspace_scope_key:
                selected_scopes.append(("workspace", workspace_scope_key))
        if session_scope_key:
            selected_scopes.append(("session", session_scope_key))
        if include_tenant_shared:
            selected_scopes.append(("tenant_shared", None))

        scope_summaries = [
            await _list_context_scope(
                runtime,
                scope_type=scope_type,
                scope_key=scope_key,
                tags=None,
                tags_mode="any",
                limit=memory_limit_per_scope,
            )
            for scope_type, scope_key in selected_scopes
        ]
        checkpoint_pointers = [
            await _list_context_scope(
                runtime,
                scope_type=scope_type,
                scope_key=scope_key,
                tags=["checkpoint"],
                tags_mode="any",
                limit=checkpoint_limit_per_scope,
            )
            for scope_type, scope_key in selected_scopes
        ]
        for scope_payload in [*scope_summaries, *checkpoint_pointers]:
            if scope_payload.get("status") == "ok":
                await _attach_source_trust_to_scope(runtime, scope_payload)
        try:
            decision_claims = _compact_startup_decision_claims(
                await runtime.api.get_answer_audit(claim_id=None, status=None, limit=25)
            )
        except Exception as exc:
            decision_claims = {
                "status": "error",
                "error": {"class": type(exc).__name__, "message": str(exc)},
                "authoritative": [],
                "warnings": [],
            }
        recent_jobs = None
        if include_recent_jobs:
            try:
                recent_jobs = await runtime.api.list_memory_jobs(status=None, page=1, per_page=5)
            except Exception as exc:
                recent_jobs = {"status": "error", "error": {"class": type(exc).__name__, "message": str(exc)}}

        readiness = _session_context_freshness(wakeup_brief, [*scope_summaries, *checkpoint_pointers])
        if recent_jobs is not None and isinstance(recent_jobs, dict) and recent_jobs.get("status") == "error":
            readiness["status"] = "partial"
            readiness["warnings"] = list(dict.fromkeys([*readiness["warnings"], "recent_jobs_unavailable"]))
        if decision_claims.get("status") == "error":
            readiness["status"] = "partial"
            readiness["warnings"] = list(dict.fromkeys([*readiness["warnings"], "decision_claims_unavailable"]))

        return {
            "schema_version": 1,
            "tenant": {
                "tenant_id": tenant.get("tenant_id"),
                "auth_mode": tenant.get("auth_mode"),
            },
            "readiness": readiness,
            "wakeup_brief": wakeup_brief,
            "selected_scopes": [
                {"type": scope_type, **({"key": scope_key} if scope_key else {})}
                for scope_type, scope_key in selected_scopes
            ],
            "scope_summaries": scope_summaries,
            "checkpoint_pointers": checkpoint_pointers,
            "decision_claims": decision_claims,
            "recent_jobs": recent_jobs,
            "follow_up_probes": _session_context_follow_up_probes(
                agent_scope_key=agent_scope_key,
                workspace_scope_keys=workspace_scope_keys,
                session_scope_key=session_scope_key,
                include_tenant_shared=include_tenant_shared,
            ),
            "privacy": {
                "raw_memory_bodies_included": False,
                "entry_fields": list(SESSION_CONTEXT_ENTRY_FIELDS),
                "decision_claim_fields": list(SESSION_CONTEXT_DECISION_CLAIM_FIELDS),
            },
        }

    return await _run_mcp_operation(
        ctx,
        operation="get_wakeup_context",
        params={key: value for key, value in locals().items() if key != "call"},
        call=call,
    )


@mcp.tool()
async def get_retrieval_doctor(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    agent_scope_key: str | None = None,
    workspace_scope_keys: list[str] | None = None,
    session_scope_key: str | None = None,
    include_tenant_shared: bool = True,
    include_broad_corpus: bool = False,
    candidate_limit: int = 10,
    broad_candidate_limit: int | None = None,
    display_limit: int = 5,
    context_budget_chars: int | None = None,
    sample_probes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a read-only redacted retrieval diagnostic report for remote Codex/Hermes debugging."""
    return await _run_mcp_operation(
        ctx,
        operation="get_retrieval_doctor",
        params=locals(),
        call=lambda: _runtime(ctx).api.get_retrieval_doctor(
            agent_scope_key=agent_scope_key,
            workspace_scope_keys=workspace_scope_keys,
            session_scope_key=session_scope_key,
            include_tenant_shared=include_tenant_shared,
            include_broad_corpus=include_broad_corpus,
            candidate_limit=candidate_limit,
            broad_candidate_limit=broad_candidate_limit,
            display_limit=display_limit,
            context_budget_chars=context_budget_chars,
            sample_probes=sample_probes,
        ),
    )


@mcp.tool()
async def search_items(
    query: str,
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    limit: int = 10,
    source_type: str | None = None,
    tags: list[str] | None = None,
    tags_mode: Literal["any", "all"] = "any",
    date_from: str | None = None,
    date_to: str | None = None,
    min_score: float | None = None,
) -> dict[str, Any]:
    """Search the shared Palace corpus across notes, docs, media, and feeds."""
    return await _run_mcp_operation(
        ctx,
        operation="search_items",
        params=locals(),
        call=lambda: _runtime(ctx).api.search_items(
            query=query,
            limit=limit,
            source_type=source_type,
            tags=tags,
            tags_mode=tags_mode,
            date_from=date_from,
            date_to=date_to,
            min_score=min_score,
        ),
    )


@mcp.tool()
async def list_tags(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    prefix: str | None = None,
) -> dict[str, Any]:
    """List known ready-item tags, optionally filtered by prefix."""
    return await _run_mcp_operation(
        ctx,
        operation="list_tags",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_tags(prefix=prefix),
    )


@mcp.tool()
async def list_items(
    ctx: Context[ServerSession, SecondBrainMcpRuntime],
    page: int = 1,
    per_page: int = 20,
    source_type: str | None = None,
    tags: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Browse non-failed items in the authenticated tenant's library."""
    return await _run_mcp_operation(
        ctx,
        operation="list_items",
        params=locals(),
        call=lambda: _runtime(ctx).api.list_items(
            page=page,
            per_page=per_page,
            source_type=source_type,
            tags=tags,
            date_from=date_from,
            date_to=date_to,
        ),
    )


def _parse_args() -> argparse.Namespace:
    transport, _ = _env_value(PALACE_MCP_TRANSPORT_ENVS, "stdio")
    host, _ = _env_value(PALACE_MCP_HOST_ENVS, "127.0.0.1")
    path, _ = _env_value(PALACE_MCP_PATH_ENVS, "/mcp")
    parser = argparse.ArgumentParser(description="Run the Palace of Truth MCP adapter.")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=transport,
        help="MCP transport to expose. Defaults to stdio.",
    )
    parser.add_argument(
        "--host",
        default=host,
        help="Host for streamable HTTP transport. Defaults to 127.0.0.1.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_port_from_env(PALACE_MCP_PORT_ENVS, 8765),
        help="Port for streamable HTTP transport. Defaults to 8765.",
    )
    parser.add_argument(
        "--path",
        default=path,
        help="Mount path for streamable HTTP transport. Defaults to /mcp.",
    )
    return parser.parse_args()


def _port_from_env(names: str | tuple[str, ...], default: int) -> int:
    env_names = (names,) if isinstance(names, str) else names
    raw_value, _ = _env_value(env_names)
    if raw_value is None:
        return default
    try:
        return int(raw_value)
    except ValueError:
        # Kubernetes injects SERVICE_PORT-style env vars like tcp://host:port for
        # Services whose names overlap our own env names. Ignore those and keep the
        # intended listen port default unless the caller provides a numeric value.
        return default


def _csv_env(names: str | tuple[str, ...]) -> list[str]:
    env_names = (names,) if isinstance(names, str) else names
    raw_value, _ = _env_value(env_names, "")
    assert raw_value is not None
    return [item.strip() for item in raw_value.split(",") if item.strip()]


def _streamable_http_transport_security(host: str) -> TransportSecuritySettings:
    loopback_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    loopback_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]

    allowed_hosts = _csv_env(PALACE_MCP_ALLOWED_HOSTS_ENVS)
    allowed_origins = _csv_env(PALACE_MCP_ALLOWED_ORIGINS_ENVS)
    if allowed_hosts or allowed_origins:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[*loopback_hosts, *allowed_hosts],
            allowed_origins=[*loopback_origins, *allowed_origins],
        )

    if host in {"127.0.0.1", "localhost", "::1"}:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=loopback_hosts,
            allowed_origins=loopback_origins,
        )

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[*loopback_hosts, f"{host}:*"],
        allowed_origins=[*loopback_origins, f"https://{host}:*", f"http://{host}:*"],
    )


def _streamable_http_app_with_auth() -> ASGIApp:
    settings = SecondBrainMcpSettings.from_env()
    return McpHttpAuthMiddleware(
        mcp.streamable_http_app(),
        McpHttpAuthVerifier(settings),
    )


async def _run_streamable_http_with_auth_async() -> None:
    import uvicorn

    config = uvicorn.Config(
        _streamable_http_app_with_auth(),
        host=mcp.settings.host,
        port=mcp.settings.port,
        log_level=mcp.settings.log_level.lower(),
    )
    server = uvicorn.Server(config)
    await server.serve()


def main() -> None:
    args = _parse_args()
    if args.transport == "streamable-http":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        mcp.settings.streamable_http_path = args.path
        mcp.settings.transport_security = _streamable_http_transport_security(args.host)
        import anyio

        anyio.run(_run_streamable_http_with_auth_async)
        return
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
