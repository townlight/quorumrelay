"""Starlette-native Level 0-3 Agent-Ready routes, middleware, and MCP binding."""

from __future__ import annotations

import json
import math
import os
import tempfile
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from ... import __version__
from .openapi import (
    DEFAULT_OPENAPI_EXACT,
    DEFAULT_PRIVATE_PREFIXES,
    DEFAULT_PUBLIC_PREFIXES,
    build_public_openapi,
    matches_public_path,
    strip_root_prefix,
)
from .policy import (
    SlidingWindowRateLimiter,
    env_public_agents_forced_off,
    load_policy_from_env,
    render_llms_txt,
    render_robots_txt,
)
from .store import (
    TOKEN_PREFIX,
    AgentAccessStore,
    AgentStoreError,
    BearerAuthFailure,
    VerifiedAgentPrincipal,
)

MCP_PROTOCOL_VERSION = "2025-06-18"
ENV_PREFIX = "QUORUMRELAY"
AGENT_ROUTES_PREFIX = "/api/v1/agent"
PUBLIC_ROUTES = (
    "/health",
    "/api/v1/public/info",
    "/api/v1/public/providers",
)
_DISCOVERY_EXACT_PATHS = frozenset(
    {
        "/health",
        "/robots.txt",
        "/llms.txt",
        "/api/v1/public/openapi.json",
    }
)
_SELF_HANDLED_PATHS = frozenset({"/robots.txt", "/health", "/healthz"})
_RATE_LIMITED_DISCOVERY_PATHS = frozenset({"/llms.txt", "/api/v1/public/openapi.json"})
_ALLOWED_EXACT = tuple(dict.fromkeys([*DEFAULT_OPENAPI_EXACT, *PUBLIC_ROUTES]))
_ALLOWED_PREFIXES = tuple(dict.fromkeys(DEFAULT_PUBLIC_PREFIXES))
_DENIED_PREFIXES = tuple(
    dict.fromkeys(
        [
            *DEFAULT_PRIVATE_PREFIXES,
            "/v1/",
            "/mcp",
            "/openapi.json",
        ]
    )
)
_OPERATOR_ROUTES = (
    "/api/v1/agent/policy",
    "/api/v1/agent/tokens",
    "DELETE /api/v1/agent/tokens/{id}",
    "/api/v1/agent/audit",
)
_LLMS_STATUS_SECTION = (
    "## Operator Control Surface Status\n"
    "- Agent Access policy, token, and audit controls are API-only on unreleased `main`; "
    "a dedicated Agent Access UI panel or CLI is pending. They require a trusted service "
    "token whose configured principal has `\"admin\": true` in the service `tokens` map "
    "(or a local principal configured with `\"admin\": true`).\n"
    "- Delegated agent tokens (`tl_agent_...`) are blocked from the operator endpoints and "
    "from `commit_write`; the only supported scope is `read` (all read operations except "
    "`import_bundle`, which persists imported data).\n"
    "- Turning public agent access off returns 403 `public_agents_disabled` on `/llms.txt`, "
    "`/api/v1/public/openapi.json`, `/api/v1/public/info`, and `/api/v1/public/providers`; "
    "`/health` and `/robots.txt` remain available. Setting `QUORUMRELAY_PUBLIC_AGENTS_ENABLED=false` "
    "forces public agent access off even when a persisted sidecar policy says on.\n"
    "- Public rate limiting uses one shared per-client bucket across discovery (`/llms.txt`, "
    "`/api/v1/public/openapi.json`) and the public routes (`/api/v1/public/info`, "
    "`/api/v1/public/providers`).\n"
    "- The official SDK `/mcp` endpoint applies the same agent token authentication, per-token "
    "rate limit, audit trail, and human-only gates as `/api/v1/agent/mcp`.\n"
)
_HUMAN_ONLY_NOTES = (
    "Operator policy, token administration, and audit endpoints require an admin service token and are blocked for agent Bearer tokens.",
    "`commit_write` provider mutations require a human operator service token and are blocked for delegated agent Bearer tokens.",
    "Provider credentials, tenant scopes, and write grants remain trusted operator configuration and are never accepted from agent requests.",
)


class HumanOnlyAccessError(Exception):
    """Raised when an agent Bearer token attempts to call a human-only gate."""

    def __init__(self, detail: str = "This operation requires a human operator session.") -> None:
        super().__init__(detail)
        self.status_code = 403
        self.detail = detail


def authorization_header_values(headers: Any) -> list[str]:
    """Return every Authorization header value from Starlette Headers or ASGI headers."""
    if headers is None:
        return []
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        try:
            return [str(value) for value in getlist("authorization")]
        except Exception:  # noqa: BLE001 — fall back to generic mapping access
            pass
    values: list[str] = []
    multi = getattr(headers, "multi_items", None)
    if callable(multi):
        for key, value in multi():
            if str(key).lower() == "authorization":
                values.append(str(value))
        return values
    items = getattr(headers, "items", None)
    if callable(items):
        for key, value in items():
            if str(key).lower() == "authorization":
                values.append(str(value))
    return values


def parse_agent_authorization(values: list[str]) -> tuple[str | None, bool]:
    """Return (agent_token, has_agent_marker) from Authorization header values.

    Any header part containing ``tl_agent_`` is treated as an agent token
    attempt. Only one clean ``Bearer tl_agent_...`` header is accepted; other
    schemes, duplicates, or mixed forms return ``(None, True)`` so callers
    reject instead of falling back to a local or service principal.
    """
    candidates: list[str] = []
    parts_total = 0
    has_marker = False
    invalid = False
    for raw in values:
        for part in str(raw).split(","):
            part = part.strip()
            if not part:
                continue
            parts_total += 1
            if TOKEN_PREFIX not in part.lower():
                continue
            has_marker = True
            pieces = part.split()
            if (
                len(pieces) == 2
                and pieces[0].lower() == "bearer"
                and pieces[1].lower().startswith(TOKEN_PREFIX)
            ):
                candidates.append(pieces[1])
            else:
                invalid = True
    if not has_marker:
        return None, False
    if invalid or len(candidates) != 1 or parts_total != 1:
        return None, True
    return candidates[0], True


def assert_human_only_route(request: Request) -> None:
    """Reject any delegated agent token form on human-only administrative actions."""
    values = authorization_header_values(request.headers)
    _, has_agent = parse_agent_authorization(values)
    if has_agent:
        raise HumanOnlyAccessError()


def agent_principal(verified: VerifiedAgentPrincipal):
    """Map a verified agent token's scopes to a least-privilege engine Principal."""
    from ..runtime import AGENT_READ_OPERATIONS, Principal

    operations = set(AGENT_READ_OPERATIONS) if "read" in verified.scopes else set()
    # plan_write, commit_write, and import_bundle are never granted to delegated agent tokens.
    operations.discard("plan_write")
    operations.discard("commit_write")
    operations.discard("import_bundle")
    return Principal(
        principal=f"agent:{verified.token_id}",
        client_id="agent",
        tenant=None,
        operations=frozenset(operations),
        authorization=frozenset(),
    )


def resolve_agent_access_path() -> Path:
    """Resolve the persistent AgentAccessStore sidecar path for QuorumRelay."""
    override = os.environ.get("QUORUMRELAY_AGENT_ACCESS_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    profile_root = os.environ.get("TOWNLIGHT_PROFILE_ROOT", "").strip()
    if profile_root:
        return Path(profile_root).expanduser() / "agent-access" / "quorumrelay.json"
    if os.environ.get("QUORUMRELAY_TESTING", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return Path(tempfile.gettempdir()) / "quorumrelay-agent-access" / (
            f"quorumrelay-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
        )
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app_data) / "QuorumRelay" / "agent-access" / "quorumrelay.json"
    return Path.home() / ".local" / "state" / "quorumrelay" / "agent-access" / "quorumrelay.json"


def _client_key(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _public_agents_disabled_response() -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "error": {
                "code": "public_agents_disabled",
                "message": "Public agent access is disabled by the operator.",
            }
        },
    )


def _rate_limit_response(retry_after: int) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "code": "public_rate_limited",
                "message": "Too many public agent requests. Please slow down.",
            }
        },
        headers={"Retry-After": str(retry_after)},
    )


class AgentPublicPolicyMiddleware:
    """Enforce the public-agent OFF switch and polite per-client rate limit."""

    def __init__(
        self,
        app: Any,
        *,
        store: AgentAccessStore,
        limiter: SlidingWindowRateLimiter,
    ) -> None:
        self.app = app
        self.store = store
        self.limiter = limiter

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        raw_path = scope.get("path") or ""
        root_path = scope.get("root_path") or ""
        root_norm = root_path.replace("\\", "/")
        app_path = strip_root_prefix(raw_path, root_path)
        canonical_raw = root_norm.rstrip("/") + app_path if root_path else app_path
        if app_path.rstrip("/") in _SELF_HANDLED_PATHS and raw_path in (
            app_path,
            canonical_raw,
            root_norm + app_path,
        ):
            return await self.app(scope, receive, send)
        if matches_public_path(
            raw_path,
            allowed_exact=_ALLOWED_EXACT,
            allowed_prefixes=_ALLOWED_PREFIXES,
            denied_prefixes=_DENIED_PREFIXES,
            root_path=root_path,
        ):
            policy = await run_in_threadpool(self.store.policy)
            if not policy.public_agents_enabled:
                return await _public_agents_disabled_response()(scope, receive, send)
            client = scope.get("client")
            client_key = client[0] if client else "unknown"
            allowed, retry_after = self.limiter.check(
                client_key,
                limit_per_minute=policy.rate_limit_per_minute,
            )
            if not allowed:
                return await _rate_limit_response(retry_after)(scope, receive, send)
            # Store this app's own limiter object (not a bare boolean) so a
            # parent app mounted around this one cannot skip this app's check.
            scope.setdefault("state", {})["agent_public_policy_checked"] = self.limiter
        return await self.app(scope, receive, send)


def _mcp_error(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _mcp_ok(rpc_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _sanitize_label(value: Any, limit: int = 80) -> str:
    text = value if isinstance(value, str) else str(value)
    cleaned = text.encode("utf-8", errors="replace").decode("utf-8")
    return cleaned[:limit]


def _valid_rpc_id(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _health_payload() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "quorumrelay",
        "version": __version__,
        "schema_version": "2.0.0",
        "api_version": "v1",
    }


def build_public_openapi_paths() -> dict[str, Any]:
    """Static OpenAPI description of the unauthenticated public GET routes."""
    ok = {
        "200": {
            "description": "JSON response.",
            "content": {"application/json": {"schema": {"type": "object"}}},
        }
    }
    return {
        "openapi": "3.1.0",
        "info": {"title": "QuorumRelay Public API", "version": __version__},
        "paths": {
            "/health": {
                "get": {
                    "operationId": "health",
                    "summary": "Service liveness, version, and schema version.",
                    "responses": ok,
                }
            },
            "/api/v1/public/info": {
                "get": {
                    "operationId": "public_info",
                    "summary": "Public service metadata, policy flags, and discovery links.",
                    "responses": ok,
                }
            },
            "/api/v1/public/providers": {
                "get": {
                    "operationId": "public_providers",
                    "summary": "Registered provider catalog and baseline formats (no credentials or tenant data).",
                    "responses": ok,
                }
            },
        },
    }


def build_agent_ready(
    *,
    engine: Any,
    config: Any,
    store: AgentAccessStore,
    limiter: SlidingWindowRateLimiter,
    product_name: str = "QuorumRelay",
    version: str = __version__,
    summary: str = (
        "Standalone civic-data connector engine for retrieving, normalizing, searching, "
        "exporting, and planning authorized writes against public meeting systems."
    ),
    docs_url: str = "https://github.com/townlight/quorumrelay/blob/main/docs/AGENT-API.md",
    repository_url: str = "https://github.com/townlight/quorumrelay",
) -> list[Route]:
    """Build Level 0-3 Agent-Ready Starlette routes."""

    def _check_public(request: Request) -> JSONResponse | None:
        policy = store.policy()
        if not policy.public_agents_enabled:
            return _public_agents_disabled_response()
        if request.scope.get("state", {}).get("agent_public_policy_checked") is not limiter:
            allowed, retry_after = limiter.check(
                _client_key(request),
                limit_per_minute=policy.rate_limit_per_minute,
            )
            if not allowed:
                return _rate_limit_response(retry_after)
        return None

    async def health(request: Request) -> Response:
        return JSONResponse(_health_payload())

    async def robots(request: Request) -> Response:
        policy = await run_in_threadpool(store.policy)
        return PlainTextResponse(
            render_robots_txt(
                policy,
                allow_paths=("/api/v1/public/", "/health", "/llms.txt"),
                disallow_paths=("/api/v1/agent/", "/v1/", "/mcp", "/openapi.json"),
            )
        )

    async def llms(request: Request) -> Response:
        denied = await run_in_threadpool(_check_public, request)
        if denied is not None:
            return denied
        policy = await run_in_threadpool(store.policy)
        return PlainTextResponse(
            render_llms_txt(
                product_name=product_name,
                version=version,
                summary=summary,
                public_routes=PUBLIC_ROUTES,
                mcp_path=AGENT_ROUTES_PREFIX + "/mcp",
                operator_routes=_OPERATOR_ROUTES,
                human_only_notes=_HUMAN_ONLY_NOTES,
                docs_url=docs_url,
                repository_url=repository_url,
                policy=policy,
                status_section=_LLMS_STATUS_SECTION,
            )
        )

    async def public_openapi(request: Request) -> Response:
        denied = await run_in_threadpool(_check_public, request)
        if denied is not None:
            return denied
        return JSONResponse(
            build_public_openapi(
                build_public_openapi_paths(),
                title=f"{product_name} Public API",
                version=version,
                allowed_exact=_ALLOWED_EXACT,
                allowed_prefixes=_ALLOWED_PREFIXES,
                denied_prefixes=_DENIED_PREFIXES,
            )
        )

    async def public_info(request: Request) -> Response:
        denied = await run_in_threadpool(_check_public, request)
        if denied is not None:
            return denied
        policy = await run_in_threadpool(store.policy)
        return JSONResponse(
            {
                "service": "quorumrelay",
                "version": version,
                "schema_version": "2.0.0",
                "api_version": "v1",
                "standard": "ForkCommons Agent-Ready Standard v1.0",
                "policy": {
                    "public_agents_enabled": policy.public_agents_enabled,
                    "ai_training_allowed": policy.ai_training_allowed,
                    "delegated_agents_enabled": policy.delegated_agents_enabled,
                },
                "endpoints": {
                    "health": "/health",
                    "llms_txt": "/llms.txt",
                    "openapi_public": "/api/v1/public/openapi.json",
                    "providers": "/api/v1/public/providers",
                    "mcp_agent": AGENT_ROUTES_PREFIX + "/mcp",
                },
                "docs": docs_url,
            }
        )

    async def public_providers(request: Request) -> Response:
        denied = await run_in_threadpool(_check_public, request)
        if denied is not None:
            return denied
        result = await run_in_threadpool(engine.providers)
        return JSONResponse(result.public_dict())

    def _require_operator(request: Request) -> tuple[Any, JSONResponse | None]:
        try:
            assert_human_only_route(request)
        except HumanOnlyAccessError as exc:
            store.record_rejected("human_only_gate")
            return None, JSONResponse(
                status_code=exc.status_code,
                content={"error": {"code": "human_only_gate", "message": exc.detail}},
            )
        header_values = authorization_header_values(request.headers)
        if len(header_values) > 1:
            return None, JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "code": "authentication_required",
                        "message": "A single trusted service bearer token is required.",
                    }
                },
            )
        header = header_values[0] if header_values else None
        principal = config.authenticate(header)
        if principal is None:
            return None, JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "code": "authentication_required",
                        "message": "A trusted service bearer token is required.",
                    }
                },
            )
        if not getattr(principal, "admin", False):
            return None, JSONResponse(
                status_code=403,
                content={
                    "error": {
                        "code": "operator_required",
                        "message": "An admin service token is required for Agent Access controls.",
                    }
                },
            )
        return principal, None

    async def get_policy(request: Request) -> Response:
        _, denied = await run_in_threadpool(_require_operator, request)
        if denied is not None:
            return denied
        return JSONResponse(asdict(await run_in_threadpool(store.policy)))

    async def put_policy(request: Request) -> Response:
        _, denied = await run_in_threadpool(_require_operator, request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "Policy body must be a JSON object."}},
            )
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "Policy body must be a JSON object."}},
            )
        allowed_keys = {
            "public_agents_enabled",
            "ai_training_allowed",
            "delegated_agents_enabled",
            "rate_limit_per_minute",
        }
        unknown = sorted(set(body) - allowed_keys)
        if unknown:
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "invalid_request",
                        "message": f"Unknown policy fields: {', '.join(unknown)}",
                    }
                },
            )
        for key in ("public_agents_enabled", "ai_training_allowed", "delegated_agents_enabled"):
            if key in body and not isinstance(body[key], bool):
                return JSONResponse(
                    status_code=422,
                    content={"error": {"code": "invalid_request", "message": f"{key} must be a boolean."}},
                )
        if "rate_limit_per_minute" in body:
            value = body["rate_limit_per_minute"]
            if isinstance(value, bool) or not isinstance(value, int):
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": {
                            "code": "invalid_request",
                            "message": "rate_limit_per_minute must be an integer.",
                        }
                    },
                )
        try:
            updated = await run_in_threadpool(
                store.update_policy,
                public_agents_enabled=body.get("public_agents_enabled"),
                ai_training_allowed=body.get("ai_training_allowed"),
                delegated_agents_enabled=body.get("delegated_agents_enabled"),
                rate_limit_per_minute=body.get("rate_limit_per_minute"),
            )
        except AgentStoreError as exc:
            return JSONResponse(
                status_code=422 if exc.kind == "validation" else 500,
                content={"error": {"code": "policy_update_failed", "message": str(exc)}},
            )
        return JSONResponse(asdict(updated))

    async def list_tokens(request: Request) -> Response:
        _, denied = await run_in_threadpool(_require_operator, request)
        if denied is not None:
            return denied
        tokens = await run_in_threadpool(store.list_tokens)
        return JSONResponse({"tokens": [asdict(t) for t in tokens]})

    async def create_token(request: Request) -> Response:
        operator, denied = await run_in_threadpool(_require_operator, request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "Token body must be a JSON object."}},
            )
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "Token body must be a JSON object."}},
            )
        unknown = sorted(set(body) - {"name", "scopes", "ttl_seconds"})
        if unknown:
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "invalid_request",
                        "message": f"Unknown token fields: {', '.join(unknown)}",
                    }
                },
            )
        name = body.get("name")
        scopes = body.get("scopes", [])
        ttl_seconds = body.get("ttl_seconds")
        if not isinstance(name, str):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "name must be a string."}},
            )
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "scopes must be a list of strings."}},
            )
        if ttl_seconds is not None and (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int)):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "invalid_request", "message": "ttl_seconds must be an integer."}},
            )
        actor = f"service:{getattr(operator, 'principal', 'operator')}"
        try:
            summary_obj, bearer = await run_in_threadpool(
                store.create_token,
                name=name,
                scopes=scopes,
                ttl_seconds=ttl_seconds,
                created_by=actor,
            )
        except AgentStoreError as exc:
            return JSONResponse(
                status_code=422 if exc.kind == "validation" else 500,
                content={"error": {"code": "token_create_failed", "message": str(exc)}},
            )
        return JSONResponse(
            status_code=201,
            content={"token": asdict(summary_obj), "bearer_token": bearer},
        )

    async def revoke_token(request: Request) -> Response:
        _, denied = await run_in_threadpool(_require_operator, request)
        if denied is not None:
            return denied
        token_id = request.path_params["token_id"]
        try:
            revoked = await run_in_threadpool(store.revoke_token, token_id)
        except AgentStoreError as exc:
            return JSONResponse(
                status_code=500,
                content={"error": {"code": "token_revoke_failed", "message": str(exc)}},
            )
        if revoked is None:
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "not_found", "message": "Agent token not found."}},
            )
        return JSONResponse({"token": asdict(revoked)})

    async def get_audit(request: Request) -> Response:
        _, denied = await run_in_threadpool(_require_operator, request)
        if denied is not None:
            return denied
        return JSONResponse(await run_in_threadpool(store.audit_snapshot))

    async def mcp_endpoint(request: Request) -> Response:
        if request.method != "POST":
            return JSONResponse(
                status_code=405,
                content={"error": {"code": "method_not_allowed", "message": "MCP endpoint supports only POST."}},
                headers={"Allow": "POST"},
            )
        auth_values = authorization_header_values(request.headers)
        agent_token, has_agent = parse_agent_authorization(auth_values)
        if has_agent:
            if agent_token is None:
                await run_in_threadpool(store.record_rejected, "invalid_agent_token")
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": {
                            "code": "invalid_agent_token",
                            "message": "Invalid agent token format.",
                        }
                    },
                )
            auth_header: str | None = "Bearer " + agent_token
        else:
            auth_header = auth_values[0] if len(auth_values) == 1 else None
        auth_result = await run_in_threadpool(store.authenticate_bearer, auth_header)
        if isinstance(auth_result, BearerAuthFailure):
            await run_in_threadpool(store.record_rejected, auth_result.code)
            headers = {"Retry-After": str(auth_result.retry_after_secs)} if auth_result.retry_after_secs else {}
            return JSONResponse(
                status_code=auth_result.status,
                content={"error": {"code": auth_result.code, "message": auth_result.message}},
                headers=headers,
            )

        async def _audit(path_or_tool: str, outcome: str, status_code: int) -> None:
            await run_in_threadpool(
                store.record_audit,
                token_id=auth_result.token_id,
                token_name=auth_result.token_name,
                method="POST",
                path_or_tool=path_or_tool,
                outcome=outcome,
                status_code=status_code,
            )

        def _audit_now(path_or_tool: str, outcome: str, status_code: int) -> None:
            """Synchronous audit for cancellation paths where awaiting is cancelled again."""
            store.record_audit(
                token_id=auth_result.token_id,
                token_name=auth_result.token_name,
                method="POST",
                path_or_tool=path_or_tool,
                outcome=outcome,
                status_code=status_code,
                lock_timeout_s=0.25,
            )

        retry_after = await run_in_threadpool(store.check_rate_limit, auth_result.token_id)
        if retry_after is not None:
            await run_in_threadpool(store.record_rejected, "agent_rate_limited")
            await run_in_threadpool(
                store.record_rate_limited_audit,
                token_id=auth_result.token_id,
                token_name=auth_result.token_name,
            )
            return JSONResponse(
                status_code=429,
                content={"error": {"code": "agent_rate_limited", "message": "Agent token rate limit exceeded."}},
                headers={"Retry-After": str(retry_after)},
            )

        try:
            payload = await request.json()
        except TimeoutError:
            _audit_now("mcp:body", "deadline_exceeded", 503)
            raise
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            if str(exc) == "transport_byte_limit":
                _audit_now("mcp:body", "size_limit", 413)
                raise
            await _audit("mcp:invalid_json", "parse_error", 400)
            return JSONResponse(status_code=400, content=_mcp_error(None, -32700, "Invalid JSON."))
        except BaseException as exc:
            deadline_scope = request.scope.get("state", {}).get("civic_request_deadline_scope")
            deadline_exceeded = bool(
                deadline_scope is not None and getattr(deadline_scope, "cancel_called", False)
            )
            if deadline_exceeded:
                _audit_now("mcp:body", "deadline_exceeded", 503)
            elif isinstance(exc, (anyio.get_cancelled_exc_class(), ClientDisconnect)):
                _audit_now("mcp:body", "cancelled", 499)
            else:
                _audit_now("mcp:body", "internal_error", 500)
            raise
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            raw_id = payload.get("id") if isinstance(payload, dict) else None
            safe_id = raw_id if _valid_rpc_id(raw_id) else None
            await _audit("mcp:invalid_request", "invalid_request", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_error(safe_id, -32600, "Invalid JSON-RPC 2.0 request."),
            )

        method = payload.get("method")
        has_id = "id" in payload
        rpc_id = payload.get("id")
        if not _valid_rpc_id(rpc_id):
            await _audit("mcp:invalid_request", "invalid_request", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_error(None, -32600, "Invalid JSON-RPC 2.0 request."),
            )
        safe_method = _sanitize_label(method, 80)
        if isinstance(method, str) and method.startswith("notifications/") and not has_id:
            await _audit(f"mcp:{safe_method}", "ok", 202)
            return Response(status_code=202)
        if method == "initialize":
            await _audit("mcp:initialize", "ok", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_ok(
                    rpc_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": product_name, "version": version},
                    },
                ),
            )
        if method == "ping":
            await run_in_threadpool(store.record_ping)
            return JSONResponse(status_code=200, content=_mcp_ok(rpc_id, {}))
        if method == "tools/list":
            await _audit("mcp:tools/list", "ok", 200)
            tools = [
                {
                    "name": "quorumrelay_health",
                    "description": "Return QuorumRelay health status, version, and schema version.",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
            from ..runtime import OPERATIONS

            for operation in OPERATIONS:
                tools.append(
                    {
                        "name": operation,
                        "description": f"Execute shared {operation}; return the complete schema 2.0.0 engine envelope.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"request": {"type": "object", "additionalProperties": True}},
                            "required": ["request"],
                        },
                    }
                )
            return JSONResponse(status_code=200, content=_mcp_ok(rpc_id, {"tools": tools}))
        if method == "tools/call":
            params = payload.get("params") or {}
            tool_name = params.get("name") if isinstance(params, dict) else None
            arguments = params.get("arguments") if isinstance(params, dict) else None
            if arguments is None:
                arguments = {}
            safe_tool_name = _sanitize_label(tool_name, 80)
            if tool_name == "quorumrelay_health":
                if "read" not in auth_result.scopes:
                    await _audit("mcp:tool:quorumrelay_health", "forbidden_scope", 200)
                    return JSONResponse(
                        status_code=200,
                        content=_mcp_ok(
                            rpc_id,
                            {
                                "content": [{"type": "text", "text": "Missing required scope 'read'."}],
                                "isError": True,
                            },
                        ),
                    )
                data = _health_payload()
                await _audit("mcp:tool:quorumrelay_health", "ok", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": json.dumps(data)}],
                            "structuredContent": data,
                            "isError": False,
                        },
                    ),
                )
            from ..runtime import OPERATIONS, bound_request, execute, failure
            from ..openapi import validate_result
            from dataclasses import replace

            if not isinstance(tool_name, str) or tool_name not in OPERATIONS:
                await _audit(f"mcp:tool:{safe_tool_name}", "unknown_tool", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_error(rpc_id, -32602, f"Unknown tool: {safe_tool_name}"),
                )
            if tool_name == "commit_write":
                gate = failure(
                    "human_only_gate",
                    "commit_write requires a human operator service token, not an agent Bearer token.",
                ).public_dict()
                await run_in_threadpool(store.record_rejected, "human_only_gate")
                await _audit(f"mcp:tool:{tool_name}", "human_only_gate", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": json.dumps(gate)}],
                            "structuredContent": gate,
                            "isError": True,
                        },
                    ),
                )
            principal = agent_principal(auth_result)
            if tool_name not in principal.operations:
                denied_payload = failure(
                    "permission_denied", "Operation is not permitted by the agent token scope."
                ).public_dict()
                await _audit(f"mcp:tool:{tool_name}", "forbidden_scope", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": json.dumps(denied_payload)}],
                            "structuredContent": denied_payload,
                            "isError": True,
                        },
                    ),
                )
            request_payload = arguments.get("request") if isinstance(arguments, dict) else None
            if not isinstance(request_payload, dict):
                invalid = failure(
                    "invalid_request", "Tool arguments must include a JSON object 'request'."
                ).public_dict()
                await _audit(f"mcp:tool:{tool_name}", "invalid_request", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": json.dumps(invalid)}],
                            "structuredContent": invalid,
                            "isError": True,
                        },
                    ),
                )
            try:
                bounded = bound_request(tool_name, request_payload, config)
            except (ValueError, TypeError) as exc:
                invalid = failure("invalid_request", str(exc)).public_dict()
                await _audit(f"mcp:tool:{tool_name}", "invalid_request", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": json.dumps(invalid)}],
                            "structuredContent": invalid,
                            "isError": True,
                        },
                    ),
                )
            context = principal.context()
            context.operation_id = uuid4().hex

            def _run() -> dict[str, Any]:
                result = execute(engine, principal, tool_name, bounded, context=context)
                result = replace(result, operation_id=context.operation_id)
                try:
                    return validate_result(result.public_dict())
                except (ValueError, TypeError):
                    return failure(
                        "invalid_result", "The operation returned a non-JSON result."
                    ).public_dict()

            try:
                result_payload = await anyio.to_thread.run_sync(_run, abandon_on_cancel=True)
            except TimeoutError:
                context.cancellation.set()
                with anyio.CancelScope(shield=True):
                    await _audit(f"mcp:tool:{tool_name}", "deadline_exceeded", 503)
                raise
            except Exception:  # noqa: BLE001 — tool callbacks must not leak internals
                result_payload = failure(
                    "internal_error", "The operation failed; inspect protected service diagnostics."
                ).public_dict()
            except BaseException:
                context.cancellation.set()
                deadline_scope = request.scope.get("state", {}).get("civic_request_deadline_scope")
                deadline_exceeded = bool(
                    deadline_scope is not None and getattr(deadline_scope, "cancel_called", False)
                )
                with anyio.CancelScope(shield=True):
                    await _audit(
                        f"mcp:tool:{tool_name}",
                        "deadline_exceeded" if deadline_exceeded else "cancelled",
                        503 if deadline_exceeded else 499,
                    )
                raise
            await _audit(f"mcp:tool:{tool_name}", str(result_payload.get("status", "failed")), 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_ok(
                    rpc_id,
                    {
                        "content": [
                            {"type": "text", "text": json.dumps(result_payload, ensure_ascii=False)}
                        ],
                        "structuredContent": result_payload,
                        "isError": result_payload.get("status") in {"failed", "unsupported"},
                    },
                ),
            )
        await _audit(f"mcp:{safe_method}", "method_not_found", 200)
        return JSONResponse(
            status_code=200,
            content=_mcp_error(rpc_id, -32601, f"Method not found: {safe_method}"),
        )

    return [
        Route("/health", health, methods=["GET"]),
        Route("/robots.txt", robots, methods=["GET"]),
        Route("/llms.txt", llms, methods=["GET"]),
        Route("/api/v1/public/openapi.json", public_openapi, methods=["GET"]),
        Route("/api/v1/public/info", public_info, methods=["GET"]),
        Route("/api/v1/public/providers", public_providers, methods=["GET"]),
        Route("/api/v1/agent/policy", get_policy, methods=["GET"]),
        Route("/api/v1/agent/policy", put_policy, methods=["PUT"]),
        Route("/api/v1/agent/tokens", list_tokens, methods=["GET"]),
        Route("/api/v1/agent/tokens", create_token, methods=["POST"]),
        Route("/api/v1/agent/tokens/{token_id}", revoke_token, methods=["DELETE"]),
        Route("/api/v1/agent/audit", get_audit, methods=["GET"]),
        Route(
            "/api/v1/agent/mcp",
            mcp_endpoint,
            methods=["GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS", "POST"],
        ),
    ]


def create_agent_store() -> AgentAccessStore:
    """Create the persistent AgentAccessStore with QuorumRelay scopes and env policy."""
    return AgentAccessStore(
        resolve_agent_access_path(),
        valid_scopes=("read",),
        default_policy=load_policy_from_env(ENV_PREFIX),
        force_public_agents_disabled=env_public_agents_forced_off(ENV_PREFIX),
    )
