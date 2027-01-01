"""Agent-Ready Standard v1.0 Level 0-3 acceptance tests for QuorumRelay."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient

from civic_data_connectors import __version__
from civic_data_connectors.models import OperationResult
from civic_data_connectors.transports.agent_ready import (
    TOKEN_PREFIX,
    AgentAccessPolicy,
    AgentAccessStore,
    BearerAuthFailure,
    VerifiedAgentPrincipal,
    agent_principal,
    build_public_openapi,
    load_policy_from_env,
    matches_public_path,
    strip_root_prefix,
)
from civic_data_connectors.transports.agent_ready.policy import env_public_agents_forced_off
from civic_data_connectors.transports.http import create_app
from civic_data_connectors.transports.mcp import ConfiguredTokenVerifier
from civic_data_connectors.transports.runtime import (
    AGENT_READ_OPERATIONS,
    OPERATIONS,
    Principal,
    ServiceConfig,
    build_engine,
)

ROOT = Path(__file__).resolve().parents[1]
ADMIN_TOKEN = "synthetic-admin-service-token-0001"
READER_TOKEN = "synthetic-reader-service-token-0002"
ADMIN_HEADERS = {"Authorization": "Bearer " + ADMIN_TOKEN}
READER_HEADERS = {"Authorization": "Bearer " + READER_TOKEN}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _config() -> ServiceConfig:
    return ServiceConfig(
        tokens={
            ADMIN_TOKEN: Principal(principal="operator", client_id="operator", admin=True),
            READER_TOKEN: Principal(principal="reader", client_id="reader"),
        }
    )


def _make_app(tmp_path: Path):
    engine = build_engine(database=tmp_path / "agent.sqlite")
    config = _config()
    return create_app(engine, config), config


def _mcp(client: TestClient, bearer: str, payload: dict, *, extra_headers: dict | None = None):
    headers = {"Authorization": "Bearer " + bearer, **MCP_HEADERS}
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/api/v1/agent/mcp", headers=headers, json=payload)


def _sdk_mcp(client: TestClient, bearer: str | None, payload: dict, *, extra_headers: dict | None = None):
    headers = dict(MCP_HEADERS)
    if bearer is not None:
        headers["Authorization"] = "Bearer " + bearer
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/mcp", headers=headers, json=payload)


def _sdk_initialize_body(rpc_id: int = 1) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    }


def _create_token(client: TestClient, name: str = "reader", scopes: list[str] | None = None) -> dict:
    body = {"name": name}
    if scopes is not None:
        body["scopes"] = scopes
    response = client.post("/api/v1/agent/tokens", headers=ADMIN_HEADERS, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _enable_delegated(client: TestClient, **extra) -> None:
    body = {"delegated_agents_enabled": True, **extra}
    response = client.put("/api/v1/agent/policy", headers=ADMIN_HEADERS, json=body)
    assert response.status_code == 200, response.text


def test_manifest_and_docs_match_implementation() -> None:
    manifest = json.loads((ROOT / "install-manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "1.0"
    assert manifest["product"] == "QuorumRelay"
    assert manifest["version"] == __version__ == "0.1.0.dev15"
    assert manifest["license"] == "Apache-2.0"
    assert manifest["repository"] == "https://github.com/townlight/quorumrelay"
    assert manifest["agent_readiness_level"] == 0
    assert manifest["unreleased_main_level"] == 3
    assert manifest["health_endpoints"] == ["/health"]
    endpoints = manifest["public_endpoints"]
    assert endpoints["robots_txt"] == "/robots.txt"
    assert endpoints["llms_txt"] == "/llms.txt"
    assert endpoints["openapi_public"] == "/api/v1/public/openapi.json"
    assert endpoints["api_base"] == "/api/v1/public"
    assert endpoints["mcp_public"] is None
    assert endpoints["mcp_agent"] == "/api/v1/agent/mcp"
    controls = manifest["operator_controls"]
    assert controls["public_agents_default"] is True
    assert controls["ai_training_default"] is False
    assert controls["delegated_agents_default"] is False
    assert controls["token_auth"] == "scoped-bearer"
    assert "/api/v1/agent/policy" in controls["policy_endpoints"]
    assert "/api/v1/agent/tokens" in controls["policy_endpoints"]
    assert controls["audit_endpoint"] == "/api/v1/agent/audit"
    assert manifest["human_only_gates"]
    platform = manifest["platforms"][0]
    assert platform["os"] == "cross-platform"
    assert platform["install_kind"] == "source"
    assert platform["download_url"].endswith(f"/v{__version__}/quorumrelay-{__version__}-py3-none-any.whl")
    assert platform["checksums_url"].endswith(f"/v{__version__}/SHA256SUMS")
    assert "AGPL-3.0-only" in platform["signature_note"]
    assert "dev15 has no /health or Agent-Ready routes" in platform["signature_note"]
    assert "[service]" in platform["silent_install"]
    assert "[service]" in platform["headless_bootstrap"]
    assert "read-only scope (excluding import_bundle)" in manifest["human_only_gates"][-1]

    agent_api = (ROOT / "docs/AGENT-API.md").read_text(encoding="utf-8")
    for marker in (
        __version__,
        "/api/v1/agent/mcp",
        "/api/v1/agent/policy",
        "/api/v1/agent/tokens",
        "/api/v1/agent/audit",
        "QUORUMRELAY_AGENT_ACCESS_PATH",
        TOKEN_PREFIX,
        "human_only_gate",
        "commit_write",
        "install-manifest.json",
        "only supported scope is `read`",
        "import_bundle",
        "deadline_exceeded",
    ):
        assert marker in agent_api, marker


def test_static_llms_txt_matches_live_output(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        live = client.get("/llms.txt")
        assert live.status_code == 200
        assert live.text == (ROOT / "docs/llms.txt").read_text(encoding="utf-8")
        assert "Version: " + __version__ in live.text
        assert "/api/v1/agent/mcp" in live.text
        assert "Operator Control Surface Status" in live.text


def test_discovery_public_openapi_and_operator_auth(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "service": "quorumrelay",
            "version": __version__,
            "schema_version": "2.0.0",
            "api_version": "v1",
        }
        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert "Content-Signal: search=yes, ai-input=yes, ai-train=no" in robots.text
        assert "Allow: /api/v1/public/" in robots.text
        assert "Disallow: /api/v1/agent/" in robots.text
        assert robots.text.index("Allow:") < robots.text.index("Disallow:")
        assert client.get("/llms.txt").status_code == 200

        public_openapi = client.get("/api/v1/public/openapi.json")
        assert public_openapi.status_code == 200
        doc = public_openapi.json()
        assert doc["openapi"] == "3.1.0"
        assert doc["info"]["title"] == "QuorumRelay Public API"
        assert doc["info"]["version"] == __version__
        assert set(doc["paths"]) == {
            "/health",
            "/api/v1/public/info",
            "/api/v1/public/providers",
        }
        assert "components" not in doc and "security" not in doc
        for path_item in doc["paths"].values():
            assert set(path_item) <= {"get", "head", "options"}
            for operation in path_item.values():
                assert "security" not in operation

        full_openapi = client.get("/openapi.json")
        assert full_openapi.status_code == 200
        assert "securitySchemes" in full_openapi.json().get("components", {})

        info = client.get("/api/v1/public/info")
        assert info.status_code == 200
        body = info.json()
        assert body["service"] == "quorumrelay"
        assert body["version"] == __version__
        assert body["policy"] == {
            "public_agents_enabled": True,
            "ai_training_allowed": False,
            "delegated_agents_enabled": False,
        }
        assert body["endpoints"]["mcp_agent"] == "/api/v1/agent/mcp"

        providers = client.get("/api/v1/public/providers")
        assert providers.status_code == 200
        provider_rows = providers.json()["data"]["providers"]
        assert len(provider_rows) == 33
        assert all("credentials" not in row and "tenant" not in row for row in provider_rows)

        assert client.get("/api/v1/agent/policy").status_code == 401
        assert client.get("/api/v1/agent/policy", headers=READER_HEADERS).status_code == 403
        assert client.get("/api/v1/agent/policy", headers=READER_HEADERS).json()["error"]["code"] == "operator_required"
        policy = client.get("/api/v1/agent/policy", headers=ADMIN_HEADERS)
        assert policy.status_code == 200
        assert policy.json() == {
            "public_agents_enabled": True,
            "ai_training_allowed": False,
            "delegated_agents_enabled": False,
            "rate_limit_per_minute": 60,
        }
        assert client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).status_code == 200


def test_public_agents_off_switch_and_rate_limit(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        off = client.put(
            "/api/v1/agent/policy", headers=ADMIN_HEADERS, json={"public_agents_enabled": False}
        )
        assert off.status_code == 200
        for path in (
            "/llms.txt",
            "/api/v1/public/openapi.json",
            "/api/v1/public/info",
            "/api/v1/public/providers",
        ):
            response = client.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"
        assert client.get("/health").status_code == 200
        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert "Content-Signal: search=no, ai-input=no, ai-train=no" in robots.text
        assert "Disallow: /" in robots.text

        on = client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"public_agents_enabled": True, "rate_limit_per_minute": 2},
        )
        assert on.status_code == 200
        assert client.get("/api/v1/public/info").status_code == 200
        assert client.get("/api/v1/public/providers").status_code == 200
        limited = client.get("/llms.txt")
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "public_rate_limited"
        assert int(limited.headers["Retry-After"]) >= 1
        assert client.get("/health").status_code == 200
        assert client.get("/robots.txt").status_code == 200


def test_trailing_newline_and_root_path_enforce_public_policy_and_rate_limit(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    assert strip_root_prefix("/foo\n", "") == "/foo"
    assert strip_root_prefix("//foo", "") == "/foo"
    assert strip_root_prefix("/core/api/v1/public/info\n", "/core/") == "/api/v1/public/info"
    kw = {
        "allowed_exact": ("/health", "/llms.txt"),
        "allowed_prefixes": ("/api/v1/public/",),
        "denied_prefixes": ("/api/v1/agent", "/v1/"),
    }
    assert matches_public_path("/api/v1/public/info\n", **kw) is True
    assert matches_public_path("/core/api/v1/public/info\n", root_path="/core/", **kw) is True
    assert matches_public_path("/core/health\n", root_path="/core/", **kw) is True

    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.put(
            "/api/v1/agent/policy", headers=ADMIN_HEADERS, json={"public_agents_enabled": False}
        ).status_code == 200
        for path in (
            "/api/v1/public/info%0A",
            "/llms.txt%0A",
            "/api/v1/public/openapi.json%0A",
        ):
            response = client.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"
        assert client.get("/health").status_code == 200
        for path in ("/health%0A", "/robots.txt%0A"):
            response = client.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"
        for path in ("/health/", "/robots.txt/"):
            assert client.get(path).status_code == 200, path

        mounted = TestClient(app, base_url="http://127.0.0.1", root_path="/core")
        for path in (
            "/core/api/v1/public/info",
            "/core/api/v1/public/info%0A",
            "/core/llms.txt%0A",
            "/core/api/v1/public/openapi.json%0A",
        ):
            response = mounted.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"
        assert mounted.get("/core/health").status_code == 200
        assert mounted.get("/core/health/").status_code == 200

        prefixed = TestClient(app, base_url="http://127.0.0.1", client=("198.51.100.51", 50000), root_path="/core/")
        for path in (
            "/core//api/v1/public/info",
            "/core//llms.txt",
            "/core//api/v1/public/openapi.json",
        ):
            response = prefixed.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"
        for path in ("/core//health", "/core//health/", "/core//robots.txt/"):
            assert prefixed.get(path).status_code == 200, path

        odd_root = TestClient(
            app, base_url="http://127.0.0.1", client=("198.51.100.56", 50000), root_path="core"
        )
        assert odd_root.get("/health").status_code == 200
        assert odd_root.get("/health/").status_code == 200
        double_root = TestClient(
            app, base_url="http://127.0.0.1", client=("198.51.100.57", 50000), root_path="/core//"
        )
        assert double_root.get("/health").status_code == 200
        assert double_root.get("/health/").status_code == 200

        assert client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
        ).status_code == 200
        limited = TestClient(app, base_url="http://127.0.0.1", client=("198.51.100.52", 50000))
        first = limited.get("/api/v1/public/info%0A")
        assert first.status_code in {200, 404}, first.text
        second = limited.get("/api/v1/public/info%0A")
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "public_rate_limited"

        limited_mounted = TestClient(
            app, base_url="http://127.0.0.1", client=("198.51.100.53", 50000), root_path="/core/"
        )
        first_m = limited_mounted.get("/core//api/v1/public/info")
        assert first_m.status_code in {200, 404}, first_m.text
        second_m = limited_mounted.get("/core//api/v1/public/info")
        assert second_m.status_code == 429
        assert second_m.json()["error"]["code"] == "public_rate_limited"

        limited_disc = TestClient(app, base_url="http://127.0.0.1", client=("198.51.100.54", 50000))
        first_d = limited_disc.get("/llms.txt%0A")
        assert first_d.status_code in {200, 404}, first_d.text
        second_d = limited_disc.get("/llms.txt%0A")
        assert second_d.status_code == 429

        limited_root = TestClient(
            app, base_url="http://127.0.0.1", client=("198.51.100.55", 50000), root_path="/core/"
        )
        first_r = limited_root.get("/core//llms.txt")
        assert first_r.status_code in {200, 404}, first_r.text
        second_r = limited_root.get("/core//llms.txt")
        assert second_r.status_code == 429


def test_health_and_robots_stay_exempt_when_proxy_strips_root_path_prefix(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    proxied = TestClient(app, base_url="http://127.0.0.1", root_path="/core")
    assert proxied.get("/health").status_code == 200
    assert proxied.get("/robots.txt").status_code == 200
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.put(
            "/api/v1/agent/policy", headers=ADMIN_HEADERS, json={"public_agents_enabled": False}
        ).status_code == 200
        assert proxied.get("/health").status_code == 200
        robots_off = proxied.get("/robots.txt")
        assert robots_off.status_code == 200
        assert "search=no" in robots_off.text
        for path in ("/health%0A", "/robots.txt%0A"):
            response = proxied.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"
        assert client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
        ).status_code == 200
        limited = TestClient(app, base_url="http://127.0.0.1", client=("198.51.100.61", 50000), root_path="/core")
        for _ in range(4):
            assert limited.get("/health").status_code == 200
            assert limited.get("/robots.txt").status_code == 200


def test_agent_principal_scopes_never_grant_commit_write() -> None:
    read_principal = agent_principal(
        VerifiedAgentPrincipal(token_id="t1", token_name="r", scopes=frozenset({"read"}))
    )
    assert read_principal.operations == AGENT_READ_OPERATIONS
    assert "import_bundle" not in read_principal.operations
    assert "commit_write" not in read_principal.operations
    assert "plan_write" not in read_principal.operations
    assert read_principal.authorization == frozenset()
    assert read_principal.admin is False
    legacy_draft_principal = agent_principal(
        VerifiedAgentPrincipal(token_id="t2", token_name="d", scopes=frozenset({"read", "draft"}))
    )
    assert legacy_draft_principal.operations == AGENT_READ_OPERATIONS
    assert legacy_draft_principal.authorization == frozenset()
    assert "commit_write" not in legacy_draft_principal.operations
    assert legacy_draft_principal.admin is False
    no_scope_principal = agent_principal(
        VerifiedAgentPrincipal(token_id="t3", token_name="n", scopes=frozenset())
    )
    assert no_scope_principal.operations == frozenset()


def test_agent_token_lifecycle_mcp_scopes_gates_and_audit(tmp_path: Path) -> None:
    app, config = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        assert reader_bearer.startswith(TOKEN_PREFIX)
        assert reader["token"]["scopes"] == ["read"]
        assert "secret" not in json.dumps(reader["token"]).lower()

        # The draft scope was removed: token creation rejects it with 422.
        draft_denied = client.post(
            "/api/v1/agent/tokens",
            headers=ADMIN_HEADERS,
            json={"name": "drafter", "scopes": ["read", "draft"]},
        )
        assert draft_denied.status_code == 422, draft_denied.text
        assert "Unsupported scope 'draft'" in draft_denied.text

        listed = client.get("/api/v1/agent/tokens", headers=ADMIN_HEADERS)
        assert listed.status_code == 200
        assert {t["name"] for t in listed.json()["tokens"]} == {"reader"}

        # Delegated agent access is off by default.
        disabled = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert disabled.status_code == 403
        assert disabled.json()["error"]["code"] == "delegated_agents_disabled"
        # Existing /v1/* routes also reject agent tokens while delegated access is off.
        assert client.get("/v1/info", headers={"Authorization": "Bearer " + reader_bearer}).status_code == 403

        _enable_delegated(client)

        # MCP JSON-RPC lifecycle.
        init = _mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert init.status_code == 200
        assert init.json()["result"]["protocolVersion"] == "2025-06-18"
        assert init.json()["result"]["serverInfo"] == {"name": "QuorumRelay", "version": __version__}

        note = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note.status_code == 202

        tools = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools.status_code == 200
        tool_names = [t["name"] for t in tools.json()["result"]["tools"]]
        assert "quorumrelay_health" in tool_names
        assert set(OPERATIONS) <= set(tool_names)
        assert len(tool_names) == len(OPERATIONS) + 1

        health_call = _mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "quorumrelay_health", "arguments": {}}},
        )
        assert health_call.status_code == 200
        health_result = health_call.json()["result"]
        assert health_result["isError"] is False
        assert health_result["structuredContent"]["status"] == "ok"

        providers_call = _mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
        )
        assert providers_call.status_code == 200
        assert providers_call.json()["result"]["isError"] is False
        assert providers_call.json()["result"]["structuredContent"]["status"] == "completed"

        # Read-only scope cannot reach plan_write or import_bundle.
        for rpc_id, tool_name in ((5, "plan_write"), (6, "import_bundle")):
            denied_call = _mcp(
                client,
                reader_bearer,
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {"request": {}}},
                },
            )
            assert denied_call.status_code == 200
            payload = denied_call.json()["result"]["structuredContent"]
            assert denied_call.json()["result"]["isError"] is True
            assert payload["errors"][0]["code"] == "permission_denied"

        # Human-only gate: commit_write is blocked in MCP and /v1/*, and counted.
        commit_mcp = _mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "commit_write", "arguments": {"request": {}}},
            },
        )
        assert commit_mcp.status_code == 200
        commit_payload = commit_mcp.json()["result"]
        assert commit_payload["isError"] is True
        assert commit_payload["structuredContent"]["errors"][0]["code"] == "human_only_gate"

        commit_http = client.post(
            "/v1/operations/commit_write",
            headers={"Authorization": "Bearer " + reader_bearer},
            json={},
        )
        assert commit_http.status_code == 403
        assert commit_http.json()["errors"][0]["code"] == "human_only_gate"

        # Agent tokens on /v1/*: read operations allowed, import_bundle/plan_write/operator endpoints gated.
        info = client.get("/v1/info", headers={"Authorization": "Bearer " + reader_bearer})
        assert info.status_code == 200
        assert info.json()["data"]["operations"] == sorted(AGENT_READ_OPERATIONS)
        assert "commit_write" not in info.json()["data"]["operations"]
        assert "plan_write" not in info.json()["data"]["operations"]
        assert "import_bundle" not in info.json()["data"]["operations"]
        assert "providers" in info.json()["data"]["operations"]
        providers_http = client.post(
            "/v1/operations/providers",
            headers={"Authorization": "Bearer " + reader_bearer},
            json={},
        )
        assert providers_http.status_code == 200
        assert providers_http.json()["status"] == "completed"
        for operation in ("import_bundle", "plan_write"):
            denied_http = client.post(
                f"/v1/operations/{operation}",
                headers={"Authorization": "Bearer " + reader_bearer},
                json={},
            )
            assert denied_http.status_code == 403, operation
            assert denied_http.json()["errors"][0]["code"] == "permission_denied"

        for method, path, kwargs in (
            ("get", "/api/v1/agent/policy", {}),
            ("get", "/api/v1/agent/tokens", {}),
            ("get", "/api/v1/agent/audit", {}),
            ("put", "/api/v1/agent/policy", {"json": {"public_agents_enabled": False}}),
            ("post", "/api/v1/agent/tokens", {"json": {"name": "x", "scopes": ["read"]}}),
        ):
            response = getattr(client, method)(path, headers={"Authorization": "Bearer " + reader_bearer}, **kwargs)
            assert response.status_code == 403, (method, path)
            assert response.json()["error"]["code"] == "human_only_gate"

        # Audit trail: entries recorded, ping not audited, rejected summary counts gates.
        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS)
        assert audit.status_code == 200
        snapshot = audit.json()
        outcomes = [(e["path_or_tool"], e["outcome"]) for e in snapshot["entries"]]
        assert ("mcp:tool:quorumrelay_health", "ok") in outcomes
        assert ("mcp:tool:providers", "completed") in outcomes
        assert ("mcp:tool:plan_write", "forbidden_scope") in outcomes
        assert ("mcp:tool:import_bundle", "forbidden_scope") in outcomes
        assert ("mcp:tool:commit_write", "human_only_gate") in outcomes
        assert ("/v1/operations/commit_write", "human_only_gate") in outcomes
        assert ("/v1/operations/import_bundle", "permission_denied") in outcomes
        assert ("/v1/operations/plan_write", "permission_denied") in outcomes
        assert ("/v1/info", "completed") in outcomes
        assert ("/v1/operations/providers", "completed") in outcomes
        assert snapshot["rejected_summary"]["human_only_gate"] == 7
        entries_before_ping = len(snapshot["entries"])
        ping = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "id": 8, "method": "ping"})
        assert ping.status_code == 200
        assert ping.json()["result"] == {}
        audit_after_ping = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        assert audit_after_ping["ping_count"] == 1
        assert len(audit_after_ping["entries"]) == entries_before_ping

        # JSON-RPC error handling and audit.
        bad_json = client.post(
            "/api/v1/agent/mcp",
            headers={"Authorization": "Bearer " + reader_bearer, "Content-Type": "application/json", **MCP_HEADERS},
            content="{not json",
        )
        assert bad_json.status_code == 400
        assert bad_json.json()["error"]["code"] == -32700
        invalid_req = _mcp(client, reader_bearer, {"jsonrpc": "1.0", "id": 9, "method": "ping"})
        assert invalid_req.status_code == 200
        assert invalid_req.json()["error"]["code"] == -32600
        unknown_method = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "id": 10, "method": "nope"})
        assert unknown_method.status_code == 200
        assert unknown_method.json()["error"]["code"] == -32601
        unknown_tool = _mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
        )
        assert unknown_tool.status_code == 200
        assert unknown_tool.json()["error"]["code"] == -32602
        assert client.get("/api/v1/agent/mcp", headers={"Authorization": "Bearer " + reader_bearer}).status_code == 405

        # /mcp SDK token verifier accepts agent tokens and rejects bad tokens.
        store = app.state.agent_access_store
        verifier_config = ServiceConfig(
            tokens=config.tokens,
            public_url="https://relay.example",
            issuer_url="https://relay.example",
        )
        verifier = ConfiguredTokenVerifier(verifier_config, agent_store=store)
        access = asyncio.run(verifier.verify_token(reader_bearer))
        assert access is not None
        assert access.client_id == "agent"
        assert access.subject == f"agent:{reader['token']['id']}"
        assert access.scopes == ["read"]
        assert access.claims["agent_token_id"] == reader["token"]["id"]
        assert access.claims["agent_token_name"] == "reader"
        assert asyncio.run(verifier.verify_token("tl_agent_deadbeef.badsecret")) is None
        wrong_secret = f"tl_agent_{reader['token']['id']}.badsecret"
        assert asyncio.run(verifier.verify_token(wrong_secret)) is None
        rejected_after_wrong = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()["rejected_summary"]
        assert rejected_after_wrong["auth_failed_401"] == 2
        service_access = asyncio.run(verifier.verify_token(ADMIN_TOKEN))
        assert service_access is not None
        assert service_access.subject == "operator"

        # Revocation.
        revoked = client.delete(f"/api/v1/agent/tokens/{reader['token']['id']}", headers=ADMIN_HEADERS)
        assert revoked.status_code == 200
        after_revoke = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "id": 12, "method": "ping"})
        assert after_revoke.status_code == 401
        assert after_revoke.json()["error"]["code"] == "agent_token_revoked"
        http_revoke = client.get("/v1/info", headers={"Authorization": "Bearer " + reader_bearer})
        assert http_revoke.status_code == 401
        assert http_revoke.json()["errors"][0]["code"] == "agent_token_revoked"
        assert asyncio.run(verifier.verify_token(reader_bearer)) is None
        rejected_after_revoke = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()["rejected_summary"]
        assert rejected_after_revoke["revoked_401"] == 3

        # Missing/invalid tokens.
        missing = client.post("/api/v1/agent/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 13, "method": "ping"})
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "agent_token_required"
        invalid = _mcp(client, "tl_agent_deadbeef.badsecret", {"jsonrpc": "2.0", "id": 14, "method": "ping"})
        assert invalid.status_code == 401
        assert invalid.json()["error"]["code"] == "invalid_agent_token"

        # Agent token rate limit on /api/v1/agent/mcp: once per minute audit entry for rate-limited calls.
        assert client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"delegated_agents_enabled": True, "rate_limit_per_minute": 1},
        ).status_code == 200
        limited_token = _create_token(client, "limited", ["read"])
        limited_bearer = limited_token["bearer_token"]
        first = _mcp(
            client,
            limited_bearer,
            {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "quorumrelay_health", "arguments": {}}},
        )
        assert first.status_code == 200
        second = _mcp(client, limited_bearer, {"jsonrpc": "2.0", "id": 16, "method": "ping"})
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "agent_rate_limited"
        assert int(second.headers["Retry-After"]) >= 1
        third = _mcp(client, limited_bearer, {"jsonrpc": "2.0", "id": 17, "method": "ping"})
        assert third.status_code == 429
        rate_audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        rate_entries = [e for e in rate_audit["entries"] if e["path_or_tool"] == "mcp:rate_limited"]
        assert len(rate_entries) == 1
        assert rate_entries[0]["outcome"] == "rate_limited"
        assert rate_audit["rejected_summary"]["rate_limited_429"] == 2

        # Agent token rate limit on /v1/* routes.
        limited_http_token = _create_token(client, "limited-http", ["read"])
        limited_http_bearer = limited_http_token["bearer_token"]
        first_http = client.post(
            "/v1/operations/providers",
            headers={"Authorization": "Bearer " + limited_http_bearer},
            json={},
        )
        assert first_http.status_code == 200
        second_http = client.get(
            "/v1/info",
            headers={"Authorization": "Bearer " + limited_http_bearer},
        )
        assert second_http.status_code == 429
        assert second_http.json()["errors"][0]["code"] == "agent_rate_limited"
        assert int(second_http.headers["Retry-After"]) >= 1
        rate_audit2 = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        assert rate_audit2["rejected_summary"]["rate_limited_429"] == 3
        rate_entries2 = [e for e in rate_audit2["entries"] if e["path_or_tool"] == "mcp:rate_limited"]
        assert len(rate_entries2) == 2


def test_agent_token_expiry_and_store_validation(tmp_path: Path) -> None:
    store = AgentAccessStore(
        tmp_path / "store.json",
        valid_scopes=("read",),
        default_policy=AgentAccessPolicy(delegated_agents_enabled=True),
    )
    summary, bearer = store.create_token(name="short", scopes=["read"], ttl_seconds=60, now_ms=1_000_000)
    verified = store.authenticate_bearer("Bearer " + bearer, now_ms=1_030_000)
    assert isinstance(verified, VerifiedAgentPrincipal)
    expired = store.authenticate_bearer("Bearer " + bearer, now_ms=1_060_000)
    assert isinstance(expired, BearerAuthFailure)
    assert expired.status == 401 and expired.code == "agent_token_expired"
    assert store.revoke_token(summary.id, now_ms=1_040_000).revoked_at_unix_ms == 1_040_000
    revoked = store.authenticate_bearer("Bearer " + bearer, now_ms=1_050_000)
    assert isinstance(revoked, BearerAuthFailure)
    assert revoked.status == 401 and revoked.code == "agent_token_revoked"
    for bad_scope in ("commit_write", "draft"):
        try:
            store.create_token(name="bad", scopes=[bad_scope])
        except Exception as exc:  # noqa: BLE001
            assert "Unsupported scope" in str(exc)
        else:
            raise AssertionError(f"{bad_scope} scope must be rejected")
    try:
        store.create_token(name="\ud800", scopes=["read"])
    except Exception as exc:  # noqa: BLE001
        assert "UTF-8" in str(exc)
    else:
        raise AssertionError("surrogate token name must be rejected")

    app, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(
            "/api/v1/agent/tokens",
            headers={**ADMIN_HEADERS, "Content-Type": "application/json"},
            content=b'{"name": "\\ud800"}',
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "token_create_failed"
        assert client.get("/api/v1/agent/tokens", headers=ADMIN_HEADERS).status_code == 200


def test_human_only_gate_header_variants(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        agent = "tl_agent_deadbeef.badsecret"
        variants = [
            {"Authorization": "Bearer " + agent},
            {"Authorization": f"Bearer\t{agent}"},
            {"Authorization": f"BEARER\t{agent}"},
            {"Authorization": f"Bearer \t {agent}"},
            {"Authorization": f"Bearer {ADMIN_TOKEN}, Bearer {agent}"},
            {"Authorization": f"Bearer    {agent}"},
        ]
        for headers in variants:
            response = client.get("/api/v1/agent/policy", headers=headers)
            assert response.status_code == 403, headers
            assert response.json()["error"]["code"] == "human_only_gate"
        duplicate = client.get(
            "/api/v1/agent/policy",
            headers=[("authorization", "Bearer " + ADMIN_TOKEN), ("authorization", "Bearer " + agent)],
        )
        assert duplicate.status_code == 403
        assert duplicate.json()["error"]["code"] == "human_only_gate"
        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        assert audit["rejected_summary"]["human_only_gate"] == len(variants) + 1


def test_public_openapi_filter_removes_private_routes() -> None:
    full = {
        "openapi": "3.1.0",
        "info": {"title": "Full", "version": "1.0.0"},
        "paths": {
            "/health": {"get": {"responses": {"200": {"description": "ok"}}}},
            "/api/v1/public/info": {"get": {"responses": {"200": {"description": "ok"}}}},
            "/api/v1/public/private": {"post": {"responses": {"200": {"description": "ok"}}}},
            "/v1/operations/providers": {"post": {"responses": {"200": {"description": "ok"}}}},
            "/api/v1/agent/policy": {"get": {"responses": {"200": {"description": "ok"}}}},
            "/openapi.json": {"get": {"responses": {"200": {"description": "ok"}}}},
        },
        "components": {"securitySchemes": {"serviceBearer": {"type": "http", "scheme": "bearer"}}},
    }
    filtered = build_public_openapi(
        full,
        title="Public",
        version=__version__,
        allowed_exact=("/health",),
        allowed_prefixes=("/api/v1/public/",),
        denied_prefixes=("/api/v1/agent", "/v1/"),
    )
    assert set(filtered["paths"]) == {"/health", "/api/v1/public/info"}
    assert "components" not in filtered
    assert "security" not in filtered


def test_corrupt_sidecar_fails_closed(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "access.json"
    path.write_bytes(b"{not json")
    monkeypatch.setenv("QUORUMRELAY_AGENT_ACCESS_PATH", str(path))
    app = create_app(build_engine(database=tmp_path / "agent.sqlite"), _config())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        llms = client.get("/llms.txt")
        assert llms.status_code == 403
        assert llms.json()["error"]["code"] == "public_agents_disabled"
        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert "search=no" in robots.text
        assert client.get("/health").status_code == 200
        mcp = _mcp(client, "tl_agent_deadbeef.badsecret", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert mcp.status_code == 403
        assert mcp.json()["error"]["code"] == "delegated_agents_disabled"
    backups = list(tmp_path.glob("access.json.corrupt.*"))
    assert backups
    closed = json.loads(path.read_text(encoding="utf-8"))
    assert closed["policy"]["public_agents_enabled"] is False
    assert closed["policy"]["delegated_agents_enabled"] is False
    assert closed["tokens"] == []


def test_env_public_agents_off_overrides_persisted_policy(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "access.json"
    monkeypatch.setenv("QUORUMRELAY_AGENT_ACCESS_PATH", str(path))
    first_app = create_app(build_engine(database=tmp_path / "first.sqlite"), _config())
    with TestClient(first_app, base_url="http://127.0.0.1") as client:
        assert client.get("/llms.txt").status_code == 200
        assert client.get("/api/v1/agent/policy", headers=ADMIN_HEADERS).json()["public_agents_enabled"] is True
        persisted_policy = client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"public_agents_enabled": True},
        )
        assert persisted_policy.status_code == 200
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["policy"]["public_agents_enabled"] is True

    monkeypatch.setenv("QUORUMRELAY_PUBLIC_AGENTS_ENABLED", "false")
    second_app = create_app(build_engine(database=tmp_path / "second.sqlite"), _config())
    with TestClient(second_app, base_url="http://127.0.0.1") as client:
        llms = client.get("/llms.txt")
        assert llms.status_code == 403
        assert llms.json()["error"]["code"] == "public_agents_disabled"
        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert "search=no" in robots.text
        policy = client.get("/api/v1/agent/policy", headers=ADMIN_HEADERS)
        assert policy.status_code == 200
        assert policy.json()["public_agents_enabled"] is False
        enable = client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"public_agents_enabled": True},
        )
        assert enable.status_code == 422
        assert enable.json()["error"]["code"] == "policy_update_failed"
        assert client.get("/health").status_code == 200

    # An unrecognized env value also forces public agent access off (fail closed).
    monkeypatch.setenv("QUORUMRELAY_PUBLIC_AGENTS_ENABLED", "maybe")
    third_app = create_app(build_engine(database=tmp_path / "third.sqlite"), _config())
    with TestClient(third_app, base_url="http://127.0.0.1") as client:
        assert client.get("/llms.txt").status_code == 403


def test_unwritable_settings_folder_fails_closed(monkeypatch, tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("QUORUMRELAY_AGENT_ACCESS_PATH", str(blocker / "access.json"))
    app = create_app(build_engine(database=tmp_path / "agent.sqlite"), _config())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        llms = client.get("/llms.txt")
        assert llms.status_code == 403
        assert llms.json()["error"]["code"] == "public_agents_disabled"
        assert client.get("/health").status_code == 200
        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert "search=no" in robots.text
        update = client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"public_agents_enabled": False},
        )
        assert update.status_code == 500
        assert update.json()["error"]["code"] == "policy_update_failed"


def test_v1_and_custom_agent_mcp_timeouts_are_audited(monkeypatch, tmp_path: Path) -> None:
    def slow_execute(engine, principal, operation, payload, context=None, content=None):
        time.sleep(1.0)
        return OperationResult("completed", data={})

    monkeypatch.setattr("civic_data_connectors.transports.http.execute", slow_execute)
    monkeypatch.setattr("civic_data_connectors.transports.runtime.execute", slow_execute)
    engine = build_engine(database=tmp_path / "agent.sqlite")
    config = ServiceConfig(tokens=_config().tokens, request_timeout=0.2)
    app = create_app(engine, config)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        _enable_delegated(client)

        v1_timeout = client.post(
            "/v1/operations/providers",
            headers={"Authorization": "Bearer " + reader_bearer},
            json={},
        )
        assert v1_timeout.status_code == 503, v1_timeout.text
        assert v1_timeout.json()["errors"][0]["code"] == "deadline_exceeded"

        mcp_timeout = _mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
        )
        assert mcp_timeout.status_code == 503, mcp_timeout.text
        assert mcp_timeout.json()["errors"][0]["code"] == "deadline_exceeded"

        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in audit["entries"]]
        assert ("/v1/operations/providers", "deadline_exceeded", 503) in entries
        assert ("mcp:tool:providers", "deadline_exceeded", 503) in entries


def test_sdk_mcp_timeout_is_audited(monkeypatch, tmp_path: Path) -> None:
    def slow_execute(engine, principal, operation, payload, context=None, content=None):
        time.sleep(1.0)
        return OperationResult("completed", data={})

    monkeypatch.setattr("civic_data_connectors.transports.mcp.execute", slow_execute)
    monkeypatch.setattr("civic_data_connectors.transports.runtime.execute", slow_execute)
    engine = build_engine(database=tmp_path / "agent.sqlite")
    config = ServiceConfig(mcp=True, request_timeout=0.2)
    app = create_app(engine, config)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        _enable_delegated(client)
        init = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(1))
        assert init.status_code == 200, init.text
        session_id = init.headers.get("mcp-session-id")
        assert session_id
        session_headers = {
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": "2025-11-25",
        }
        note = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            extra_headers=session_headers,
        )
        assert note.status_code == 202, note.text
        timed_out = _sdk_mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
            extra_headers=session_headers,
        )
        assert timed_out.status_code in {200, 503}, timed_out.text
        entries = []
        for _ in range(30):
            audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
            entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in audit["entries"]]
            if ("mcp:tool:providers", "deadline_exceeded", 503) in entries:
                break
            time.sleep(0.05)
        assert ("mcp:tool:providers", "deadline_exceeded", 503) in entries


def test_sdk_mcp_guard_auth_scopes_audit_and_rejected_counts(tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    app = create_app(engine, ServiceConfig(mcp=True))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        _enable_delegated(client)

        init = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(1))
        assert init.status_code == 200, init.text
        session_id = init.headers.get("mcp-session-id")
        assert session_id
        assert "quorumrelay" in init.text
        session_headers = {
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": "2025-11-25",
        }

        note = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            extra_headers=session_headers,
        )
        assert note.status_code == 202, note.text

        tools = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            extra_headers=session_headers,
        )
        assert tools.status_code == 200, tools.text
        assert "providers" in tools.text
        assert "quorumrelay_health" not in tools.text

        resources = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
            extra_headers=session_headers,
        )
        assert resources.status_code == 200, resources.text
        assert "resources" in resources.text

        providers_call = _sdk_mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
            extra_headers=session_headers,
        )
        assert providers_call.status_code == 200, providers_call.text
        assert "completed" in providers_call.text

        for rpc_id, tool_name, expected in (
            (5, "plan_write", "permission_denied"),
            (6, "import_bundle", "permission_denied"),
            (7, "commit_write", "human_only_gate"),
        ):
            call = _sdk_mcp(
                client,
                reader_bearer,
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {"request": {}}},
                },
                extra_headers=session_headers,
            )
            assert call.status_code == 200, call.text
            assert expected in call.text, (tool_name, call.text)

        unknown_method = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "id": 8, "method": "nope"},
            extra_headers=session_headers,
        )
        assert unknown_method.status_code == 200, unknown_method.text
        assert "-32601" in unknown_method.text

        unknown_tool = _sdk_mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "nope", "arguments": {}},
            },
            extra_headers=session_headers,
        )
        assert unknown_tool.status_code == 200, unknown_tool.text
        assert "Unknown tool" in unknown_tool.text

        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in audit["entries"]]
        assert ("mcp:initialize", "ok", 200) in entries
        assert ("mcp:notifications/initialized", "ok", 202) in entries
        assert ("mcp:tools/list", "ok", 200) in entries
        assert ("mcp:resources/list", "ok", 200) in entries
        assert ("mcp:tool:providers", "completed", 200) in entries
        assert ("mcp:tool:plan_write", "forbidden_scope", 200) in entries
        assert ("mcp:tool:import_bundle", "forbidden_scope", 200) in entries
        assert ("mcp:tool:commit_write", "human_only_gate", 200) in entries
        assert ("mcp:nope", "method_not_found", 200) in entries
        assert ("mcp:tool:nope", "unknown_tool", 200) in entries
        assert audit["rejected_summary"]["human_only_gate"] == 1

        # Wrong secret on a real token id, wrong scheme, mixed, and duplicate agent tokens are rejected.
        token_id = reader["token"]["id"]
        wrong_secret = _sdk_mcp(client, f"tl_agent_{token_id}.badsecret", _sdk_initialize_body(10))
        assert wrong_secret.status_code == 401, wrong_secret.text
        assert wrong_secret.json()["error"]["code"] == "invalid_agent_token"
        token_scheme = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": "Token " + reader_bearer},
            json=_sdk_initialize_body(11),
        )
        assert token_scheme.status_code == 401, token_scheme.text
        assert token_scheme.json()["error"]["code"] == "invalid_agent_token"
        mixed = client.post(
            "/mcp",
            headers={
                **MCP_HEADERS,
                "Authorization": f"Bearer {reader_bearer}, Bearer tl_agent_deadbeef.badsecret",
            },
            json=_sdk_initialize_body(12),
        )
        assert mixed.status_code == 401, mixed.text
        assert mixed.json()["error"]["code"] == "invalid_agent_token"
        duplicate = client.post(
            "/mcp",
            headers=[
                ("Accept", MCP_HEADERS["Accept"]),
                ("authorization", "Bearer " + reader_bearer),
                ("authorization", "Bearer tl_agent_deadbeef.badsecret"),
            ],
            json=_sdk_initialize_body(13),
        )
        assert duplicate.status_code == 401, duplicate.text
        assert duplicate.json()["error"]["code"] == "invalid_agent_token"
        rejected_auth = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()["rejected_summary"]
        assert rejected_auth["auth_failed_401"] == 4

        # Revocation.
        revoked = client.delete(f"/api/v1/agent/tokens/{token_id}", headers=ADMIN_HEADERS)
        assert revoked.status_code == 200
        after_revoke = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(14))
        assert after_revoke.status_code == 401, after_revoke.text
        assert after_revoke.json()["error"]["code"] == "agent_token_revoked"
        rejected_revoked = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()["rejected_summary"]
        assert rejected_revoked["revoked_401"] == 1

        # Rate limit on /mcp applies to every request (including initialize/tools/list),
        # and a spoofed internal guard header cannot bypass it.
        assert client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"delegated_agents_enabled": True, "rate_limit_per_minute": 1},
        ).status_code == 200
        limited = _create_token(client, "limited", ["read"])
        limited_bearer = limited["bearer_token"]
        first = _sdk_mcp(client, limited_bearer, _sdk_initialize_body(15))
        assert first.status_code == 200, first.text
        second = _sdk_mcp(
            client,
            limited_bearer,
            _sdk_initialize_body(16),
            extra_headers={"x-quorumrelay-mcp-guard": "1"},
        )
        assert second.status_code == 429, second.text
        assert second.json()["error"]["code"] == "agent_rate_limited"
        assert int(second.headers["Retry-After"]) >= 1
        third = _sdk_mcp(client, limited_bearer, _sdk_initialize_body(17))
        assert third.status_code == 429
        rate_audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        rate_entries = [e for e in rate_audit["entries"] if e["path_or_tool"] == "mcp:rate_limited"]
        assert len(rate_entries) == 1
        assert rate_entries[0]["outcome"] == "rate_limited"
        assert rate_audit["rejected_summary"]["rate_limited_429"] == 2


def test_sdk_mcp_with_configured_service_tokens(tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    config = ServiceConfig(
        tokens=_config().tokens,
        public_url="https://relay.example",
        issuer_url="https://relay.example",
        mcp=True,
    )
    app = create_app(engine, config)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        # An admin service token still works on /mcp and is not audited as an agent call.
        admin_init = _sdk_mcp(client, ADMIN_TOKEN, _sdk_initialize_body(1))
        assert admin_init.status_code == 200, admin_init.text
        assert admin_init.headers.get("mcp-session-id")
        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        assert audit["entries"] == []

        # Unauthenticated /mcp requests are rejected by the SDK verifier.
        no_auth = _sdk_mcp(client, None, _sdk_initialize_body(2))
        assert no_auth.status_code == 401, no_auth.text

        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        _enable_delegated(client)
        reader_init = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(3))
        assert reader_init.status_code == 200, reader_init.text
        assert reader_init.headers.get("mcp-session-id")
        audit_after_reader = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        assert ("mcp:initialize", "ok", 200) in [
            (e["path_or_tool"], e["outcome"], e["status_code"]) for e in audit_after_reader["entries"]
        ]

        wrong = _sdk_mcp(client, f"tl_agent_{reader['token']['id']}.badsecret", _sdk_initialize_body(4))
        assert wrong.status_code == 401, wrong.text
        assert wrong.json()["error"]["code"] == "invalid_agent_token"
        rejected = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()["rejected_summary"]
        assert rejected["auth_failed_401"] == 1

        revoked = client.delete(f"/api/v1/agent/tokens/{reader['token']['id']}", headers=ADMIN_HEADERS)
        assert revoked.status_code == 200
        after_revoke = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(5))
        assert after_revoke.status_code == 401, after_revoke.text
        assert after_revoke.json()["error"]["code"] == "agent_token_revoked"
        rejected2 = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()["rejected_summary"]
        assert rejected2["revoked_401"] == 1


def _asgi_request(
    app,
    *,
    method: str,
    path: str,
    headers: list[tuple[str, str]],
    body_chunks: list[bytes],
    delay: float = 0.0,
    timeout: float = 5.0,
):
    import anyio

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8765),
    }
    sent: list[dict] = []
    index = {"i": 0}

    async def receive():
        if delay:
            await anyio.sleep(delay)
        i = index["i"]
        index["i"] += 1
        if i < len(body_chunks):
            return {
                "type": "http.request",
                "body": body_chunks[i],
                "more_body": i < len(body_chunks) - 1,
            }
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def run():
        with anyio.fail_after(timeout):
            try:
                await app(scope, receive, send)
            except BaseException as exc:  # noqa: BLE001 — captured for assertions
                sent.append({"type": "exception", "exc": exc})

    anyio.run(run)
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    exc = next((m["exc"] for m in sent if m["type"] == "exception"), None)
    return status, body, exc


def test_local_mode_and_v1_reject_agent_tokens_in_any_header_form(tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    app = create_app(engine, ServiceConfig())  # local mode, no service tokens configured
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        token_id = reader["token"]["id"]
        _enable_delegated(client)

        # Operator routes reject agent tokens sent with any scheme or duplicate headers.
        for value in ("Token " + reader_bearer, "Bearer " + reader_bearer, reader_bearer):
            policy = client.get("/api/v1/agent/policy", headers={"Authorization": value})
            assert policy.status_code == 403, (value, policy.text)
            assert policy.json()["error"]["code"] == "human_only_gate"
            created = client.post(
                "/api/v1/agent/tokens", headers={"Authorization": value}, json={"name": "x"}
            )
            assert created.status_code == 403, (value, created.text)
            assert created.json()["error"]["code"] == "human_only_gate"

        # A revoked token is still rejected, never treated as the local owner.
        assert client.delete(f"/api/v1/agent/tokens/{token_id}", headers=ADMIN_HEADERS).status_code == 200
        revoked = client.get("/api/v1/agent/policy", headers={"Authorization": "Token " + reader_bearer})
        assert revoked.status_code == 403, revoked.text
        assert revoked.json()["error"]["code"] == "human_only_gate"

        # /v1 routes reject odd agent header forms and duplicate headers.
        for headers in (
            {"Authorization": "Token " + reader_bearer},
            {"Authorization": reader_bearer},
            [("Authorization", "x"), ("Authorization", "Bearer " + reader_bearer)],
            [("Authorization", "Bearer " + reader_bearer), ("Authorization", "Bearer " + reader_bearer)],
        ):
            resp = client.post("/v1/operations/providers", headers=headers, json={})
            assert resp.status_code == 401, (headers, resp.text)
            assert resp.json()["errors"][0]["code"] == "invalid_agent_token"
        duplicate_service = client.post(
            "/v1/operations/providers",
            headers=[("Authorization", "Bearer x"), ("Authorization", "Bearer y")],
            json={},
        )
        assert duplicate_service.status_code == 401, duplicate_service.text
        assert duplicate_service.json()["errors"][0]["code"] == "authentication_required"


def test_sdk_mcp_every_tool_call_and_bad_resource_is_audited_once(tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    app = create_app(engine, ServiceConfig(mcp=True))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        _enable_delegated(client)
        init = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(1))
        assert init.status_code == 200, init.text
        session_id = init.headers.get("mcp-session-id")
        assert session_id
        session_headers = {"Mcp-Session-Id": session_id, "MCP-Protocol-Version": "2025-11-25"}
        note = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            extra_headers=session_headers,
        )
        assert note.status_code == 202, note.text

        def audit_now():
            return client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()

        # A normal tool call records exactly one audit entry (no duplicate guard record).
        before = len(audit_now()["entries"])
        ok = _sdk_mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
            extra_headers=session_headers,
        )
        assert ok.status_code == 200, ok.text
        audit = audit_now()
        assert len(audit["entries"]) == before + 1, audit["entries"][:3]
        assert audit["entries"][0]["path_or_tool"] == "mcp:tool:providers"
        assert audit["entries"][0]["outcome"] == "completed"

        # No-argument tool calls still leave an audit record; commit_write counts the gate.
        for rpc_id, tool_name in ((3, "providers"), (4, "upload_begin"), (5, "commit_write")):
            before = len(audit_now()["entries"])
            resp = _sdk_mcp(
                client,
                reader_bearer,
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {}},
                },
                extra_headers=session_headers,
            )
            assert resp.status_code == 200, resp.text
            audit = audit_now()
            assert len(audit["entries"]) == before + 1, (tool_name, audit["entries"][:3])
            entry = audit["entries"][0]
            assert entry["path_or_tool"] == f"mcp:tool:{tool_name}"
            if tool_name == "commit_write":
                assert entry["outcome"] == "human_only_gate"
                assert audit["rejected_summary"]["human_only_gate"] == 1
            else:
                assert entry["outcome"] == "invalid_params"

        # A bad resource address still leaves an audit record.
        before = len(audit_now()["entries"])
        bad_resource = _sdk_mcp(
            client,
            reader_bearer,
            {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "civic-artifact://x"}},
            extra_headers=session_headers,
        )
        assert bad_resource.status_code == 200, bad_resource.text
        audit = audit_now()
        assert len(audit["entries"]) == before + 1, audit["entries"][:3]
        assert audit["entries"][0]["path_or_tool"] == "mcp:resource:artifact_chunk"

        # A tool call with no id still leaves an audit record.
        before = len(audit_now()["entries"])
        no_id = _sdk_mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
            extra_headers=session_headers,
        )
        assert no_id.status_code in {200, 202}, no_id.text
        audit = audit_now()
        assert len(audit["entries"]) == before + 1, audit["entries"][:3]
        assert audit["entries"][0]["path_or_tool"] == "mcp:tool:providers"


def test_sdk_mcp_guard_strips_spoofed_header_and_does_not_double_count_rate_limit(tmp_path: Path) -> None:
    from starlette.responses import JSONResponse

    from civic_data_connectors.transports.mcp import McpAgentGuardMiddleware

    store = AgentAccessStore(tmp_path / "state.json")
    store.update_policy(delegated_agents_enabled=True)
    _, bearer = store.create_token(name="reader", scopes=["read"])
    captured: dict = {}

    async def dummy_app(scope, receive, send):
        captured["headers"] = list(scope.get("headers") or [])
        await JSONResponse({"ok": True})(scope, receive, send)

    guard = McpAgentGuardMiddleware(dummy_app, config=ServiceConfig(), agent_store=store)
    status, _, _ = _asgi_request(
        guard,
        method="POST",
        path="/mcp",
        headers=[
            ("Host", "127.0.0.1"),
            ("Content-Type", "application/json"),
            ("Authorization", "Bearer " + bearer),
            ("x-quorumrelay-mcp-guard", "1"),
        ],
        body_chunks=[b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}'],
    )
    assert status == 200
    guard_values = [v for k, v in captured["headers"] if k.lower() == b"x-quorumrelay-mcp-guard"]
    assert guard_values == [b"1"], guard_values

    engine = build_engine(database=tmp_path / "agent.sqlite")
    app = create_app(engine, ServiceConfig(mcp=True))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        reader_bearer = reader["bearer_token"]
        assert client.put(
            "/api/v1/agent/policy",
            headers=ADMIN_HEADERS,
            json={"delegated_agents_enabled": True, "rate_limit_per_minute": 2},
        ).status_code == 200
        init = _sdk_mcp(client, reader_bearer, _sdk_initialize_body(1))
        assert init.status_code == 200, init.text
        session_headers = {
            "Mcp-Session-Id": init.headers["mcp-session-id"],
            "MCP-Protocol-Version": "2025-11-25",
        }
        call = _sdk_mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "providers", "arguments": {"request": {}}},
            },
            extra_headers=session_headers,
        )
        assert call.status_code == 200, call.text
        assert "agent_rate_limited" not in call.text, call.text
        assert "completed" in call.text, call.text


def test_slow_body_read_timeouts_are_audited(tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    config = ServiceConfig(mcp=True, request_timeout=0.2)
    app = create_app(engine, config)
    store = app.state.agent_access_store
    store.update_policy(delegated_agents_enabled=True)
    _, bearer = store.create_token(name="reader", scopes=["read"])

    for path, content_type, expected_target in (
        ("/v1/files", "application/octet-stream", "/v1/files"),
        ("/mcp", "application/json", "mcp:http:POST"),
        ("/api/v1/agent/mcp", "application/json", "mcp:body"),
    ):
        status, _, _ = _asgi_request(
            app,
            method="POST",
            path=path,
            headers=[
                ("Host", "127.0.0.1"),
                ("Content-Type", content_type),
                ("Authorization", "Bearer " + bearer),
                ("Accept", "application/json, text/event-stream"),
                ("X-File-Name", "slow.bin"),
            ],
            body_chunks=[b"", b"{}"],
            delay=0.5,
        )
        assert status == 503, (path, status)
        entries = [
            (e["path_or_tool"], e["outcome"], e["status_code"])
            for e in store.audit_snapshot()["entries"]
        ]
        assert (expected_target, "deadline_exceeded", 503) in entries, (path, entries[:5])


def test_body_too_large_records_size_limit_audit(monkeypatch, tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    config = ServiceConfig(mcp=True, json_bytes=64)
    app = create_app(engine, config)
    store = app.state.agent_access_store
    original_record_audit = store.record_audit
    audit_calls: list[dict] = []

    def spy_record_audit(**kwargs):
        audit_calls.append(kwargs)
        return original_record_audit(**kwargs)

    monkeypatch.setattr(store, "record_audit", spy_record_audit)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        bearer = reader["bearer_token"]
        _enable_delegated(client)
        big = {"pad": "x" * 200}
        v1 = client.post(
            "/v1/operations/providers",
            headers={"Authorization": "Bearer " + bearer},
            json=big,
        )
        assert v1.status_code == 413, v1.text
        mcp = _sdk_mcp(
            client,
            bearer,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "providers", "arguments": {"request": big}}},
        )
        assert mcp.status_code == 413, mcp.text
        mcp_agent = _mcp(
            client,
            bearer,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "providers", "arguments": {"request": big}}},
        )
        assert mcp_agent.status_code == 413, mcp_agent.text
        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in audit["entries"]]
        assert ("/v1/operations/providers", "size_limit", 413) in entries, entries
        assert ("mcp:http:POST", "size_limit", 413) in entries, entries
        assert ("mcp:body", "size_limit", 413) in entries, entries
    mcp_body_calls = [call for call in audit_calls if call.get("path_or_tool") == "mcp:body"]
    assert mcp_body_calls, audit_calls
    assert all(call.get("lock_timeout_s") == 0.25 for call in mcp_body_calls), mcp_body_calls


def test_v1_upload_audit_records_success_and_error(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        bearer = reader["bearer_token"]
        _enable_delegated(client)
        ok = client.post(
            "/v1/files",
            headers={
                "Authorization": "Bearer " + bearer,
                "Content-Type": "application/octet-stream",
                "X-File-Name": "notes.txt",
            },
            content=b"hello",
        )
        assert ok.status_code == 200, ok.text
        bad = client.post(
            "/v1/files",
            headers={"Authorization": "Bearer " + bearer, "Content-Type": "text/plain"},
            content=b"hello",
        )
        assert bad.status_code == 415, bad.text
        audit = client.get("/api/v1/agent/audit", headers=ADMIN_HEADERS).json()
        entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in audit["entries"]]
        assert ("/v1/files", "completed", 200) in entries, entries
        assert ("/v1/files", "content_type", 415) in entries, entries


def test_v1_cancelled_and_internal_error_are_audited(monkeypatch, tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    app = create_app(engine, _config())
    store = app.state.agent_access_store
    store.update_policy(delegated_agents_enabled=True)
    _, bearer = store.create_token(name="reader", scopes=["read"])
    headers = [
        ("Host", "127.0.0.1"),
        ("Content-Type", "application/json"),
        ("Authorization", "Bearer " + bearer),
    ]

    def cancel_execute(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr("civic_data_connectors.transports.http.execute", cancel_execute)
    _, _, exc = _asgi_request(
        app, method="POST", path="/v1/operations/providers", headers=headers, body_chunks=[b"{}"]
    )
    assert isinstance(exc, asyncio.CancelledError)
    entries = [
        (e["path_or_tool"], e["outcome"], e["status_code"]) for e in store.audit_snapshot()["entries"]
    ]
    assert ("/v1/operations/providers", "cancelled", 499) in entries, entries

    def boom_resolve(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("civic_data_connectors.transports.http.resolve_input", boom_resolve)
    _, _, exc = _asgi_request(
        app, method="POST", path="/v1/operations/providers", headers=headers, body_chunks=[b"{}"]
    )
    assert isinstance(exc, RuntimeError)
    entries = [
        (e["path_or_tool"], e["outcome"], e["status_code"]) for e in store.audit_snapshot()["entries"]
    ]
    assert ("/v1/operations/providers", "internal_error", 500) in entries, entries


def test_forced_off_is_not_persisted(tmp_path: Path) -> None:
    path = tmp_path / "agent-access.json"
    forced = AgentAccessStore(path, force_public_agents_disabled=True)
    assert forced.policy().public_agents_enabled is False
    forced.create_token(name="reader", scopes=["read"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["policy"]["public_agents_enabled"] is True
    assert AgentAccessStore(path).policy().public_agents_enabled is True
    updated = forced.update_policy(rate_limit_per_minute=5)
    assert updated.public_agents_enabled is False
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["policy"]["public_agents_enabled"] is True
    reopened = AgentAccessStore(path)
    assert reopened.policy().public_agents_enabled is True
    assert reopened.policy().rate_limit_per_minute == 5


def test_docs_do_not_claim_draft_scope_is_supported() -> None:
    forbidden = (
        "`read` or `draft`",
        "`read`/`draft`",
        "a `draft` scope also allows `plan_write`",
        "A `draft` token can also call `plan_write`",
        "a <code>draft</code> token can also call <code>plan_write</code>",
        "draft` additionally grants `plan_write`",
        "read</code> or <code>draft</code>",
        "service-token surface",
    )
    for rel in (
        "AGENTS.md",
        "README.md",
        "docs/DEVELOPER-GUIDE.md",
        "docs/INTERFACES.md",
        "docs/MCP.md",
        "docs/RELEASE-NOTES.md",
        "docs/USER-MANUAL.md",
        "docs/AGENT-API.md",
        "install-manifest.json",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for phrase in forbidden:
            assert phrase not in text, (rel, phrase)


def test_mcp_guard_does_not_write_ok_when_client_hangs_up_before_reply_completes(tmp_path: Path) -> None:
    from civic_data_connectors.transports.mcp import McpAgentGuardMiddleware, _claim_audit_state

    store = AgentAccessStore(tmp_path / "state.json")
    store.update_policy(delegated_agents_enabled=True)
    _, bearer = store.create_token(name="reader", scopes=["read"])
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "providers", "arguments": {"request": {}}},
    }
    body = json.dumps(payload).encode("utf-8")
    headers = [
        ("Host", "127.0.0.1"),
        ("Content-Type", "application/json"),
        ("Authorization", "Bearer " + bearer),
        ("Accept", "application/json, text/event-stream"),
    ]

    async def incomplete_app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({
            "type": "http.response.body",
            "body": b'{"jsonrpc": "2.0", "id": 1, "result": {"content": []}}',
            "more_body": True,
        })

    guard = McpAgentGuardMiddleware(incomplete_app, config=ServiceConfig(), agent_store=store)
    status, _, exc = _asgi_request(guard, method="POST", path="/mcp", headers=headers, body_chunks=[body])
    assert status == 200
    assert exc is None
    assert store.audit_snapshot()["entries"] == []

    state: dict = {}
    assert _claim_audit_state(state) is True
    assert _claim_audit_state(state) is False
    store.record_audit(
        token_id="tok-test",
        token_name="reader",
        method="POST",
        path_or_tool="mcp:tool:providers",
        outcome="provider_failed",
        status_code=200,
    )
    entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in store.audit_snapshot()["entries"]]
    assert entries == [("mcp:tool:providers", "provider_failed", 200)]

    complete_store = AgentAccessStore(tmp_path / "complete.json")
    complete_store.update_policy(delegated_agents_enabled=True)
    _, complete_bearer = complete_store.create_token(name="reader", scopes=["read"])

    async def complete_app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({
            "type": "http.response.body",
            "body": b'{"jsonrpc": "2.0", "id": 1, "result": {"content": []}}',
            "more_body": False,
        })

    complete_guard = McpAgentGuardMiddleware(complete_app, config=ServiceConfig(), agent_store=complete_store)
    complete_headers = [
        ("Host", "127.0.0.1"),
        ("Content-Type", "application/json"),
        ("Authorization", "Bearer " + complete_bearer),
        ("Accept", "application/json, text/event-stream"),
    ]
    status, _, exc = _asgi_request(complete_guard, method="POST", path="/mcp", headers=complete_headers, body_chunks=[body])
    assert status == 200
    assert exc is None
    entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in complete_store.audit_snapshot()["entries"]]
    assert entries == [("mcp:tool:providers", "ok", 200)]


def test_client_disconnect_during_body_read_is_recorded_as_cancelled(tmp_path: Path) -> None:
    engine = build_engine(database=tmp_path / "agent.sqlite")
    app = create_app(engine, ServiceConfig(mcp=True))
    store = app.state.agent_access_store
    store.update_policy(delegated_agents_enabled=True)
    _, bearer = store.create_token(name="reader", scopes=["read"])

    for path, content_type, expected_target in (
        ("/v1/operations/providers", "application/json", "/v1/operations/providers"),
        ("/v1/files", "application/octet-stream", "/v1/files"),
        ("/api/v1/agent/mcp", "application/json", "mcp:body"),
    ):
        before = len(store.audit_snapshot()["entries"])
        _, _, exc = _asgi_request(
            app,
            method="POST",
            path=path,
            headers=[
                ("Host", "127.0.0.1"),
                ("Content-Type", content_type),
                ("Authorization", "Bearer " + bearer),
                ("Accept", "application/json, text/event-stream"),
                ("X-File-Name", "empty.bin"),
            ],
            body_chunks=[],
        )
        assert isinstance(exc, ClientDisconnect), (path, exc)
        entries = [(e["path_or_tool"], e["outcome"], e["status_code"]) for e in store.audit_snapshot()["entries"]]
        assert len(entries) == before + 1, (path, entries)
        assert entries[0] == (expected_target, "cancelled", 499), (path, entries[:3])


def test_record_audit_lock_timeout_is_counted_not_raised(monkeypatch, tmp_path: Path) -> None:
    import importlib

    store_module = importlib.import_module("civic_data_connectors.transports.agent_ready.store")
    store = AgentAccessStore(tmp_path / "state.json")
    captured: dict = {}

    def busy_lock(lock_path, timeout_s=5.0):
        captured["timeout_s"] = timeout_s
        raise TimeoutError("lock busy")

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "_interprocess_lock", busy_lock)
        store.record_audit(
            token_id="tok-test",
            token_name="reader",
            method="POST",
            path_or_tool="mcp:tool:providers",
            outcome="ok",
            status_code=200,
            lock_timeout_s=0.25,
        )
    assert captured["timeout_s"] == 0.25
    snapshot = store.audit_snapshot()
    assert snapshot["entries"] == []
    assert snapshot["audit_persist_failures"] == 1


def test_operator_routes_reject_duplicate_service_authorization_headers(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    duplicate_headers = [
        ("Authorization", "Bearer " + ADMIN_TOKEN),
        ("Authorization", "Bearer " + READER_TOKEN),
    ]
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for path in ("/api/v1/agent/policy", "/api/v1/agent/tokens", "/api/v1/agent/audit"):
            response = client.get(path, headers=duplicate_headers)
            assert response.status_code == 401, (path, response.status_code, response.text)
            assert response.json()["error"]["code"] == "authentication_required", (path, response.text)


def test_forced_off_existing_sidecar_policy_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "agent-access.json"
    existing = AgentAccessStore(path)
    existing.update_policy(public_agents_enabled=True)
    forced = AgentAccessStore(path, force_public_agents_disabled=True)
    assert forced.policy().public_agents_enabled is False
    updated = forced.update_policy(rate_limit_per_minute=7)
    assert updated.public_agents_enabled is False
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["policy"]["public_agents_enabled"] is True
    assert data["policy"]["rate_limit_per_minute"] == 7
    reopened = AgentAccessStore(path)
    assert reopened.policy().public_agents_enabled is True
    assert reopened.policy().rate_limit_per_minute == 7


def test_forced_off_env_value_is_new_sidecar_default(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QUORUMRELAY_PUBLIC_AGENTS_ENABLED", "false")
    path = tmp_path / "env-agent-access.json"
    store = AgentAccessStore(
        path,
        valid_scopes=("read",),
        default_policy=load_policy_from_env("QUORUMRELAY"),
        force_public_agents_disabled=env_public_agents_forced_off("QUORUMRELAY"),
    )
    assert store.policy().public_agents_enabled is False
    store.create_token(name="reader", scopes=["read"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["policy"]["public_agents_enabled"] is False
    monkeypatch.delenv("QUORUMRELAY_PUBLIC_AGENTS_ENABLED")
    reopened = AgentAccessStore(path)
    assert reopened.policy().public_agents_enabled is False
