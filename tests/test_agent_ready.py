"""Agent-Ready Standard v1.0 Level 0-3 acceptance tests for QuorumRelay."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from starlette.testclient import TestClient

from civic_data_connectors import __version__
from civic_data_connectors.transports.agent_ready import (
    TOKEN_PREFIX,
    AgentAccessPolicy,
    AgentAccessStore,
    BearerAuthFailure,
    VerifiedAgentPrincipal,
    agent_principal,
    build_public_openapi,
    matches_public_path,
    strip_root_prefix,
)
from civic_data_connectors.transports.http import create_app
from civic_data_connectors.transports.mcp import ConfiguredTokenVerifier
from civic_data_connectors.transports.runtime import (
    OPERATIONS,
    READ_OPERATIONS,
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

        prefixed = TestClient(app, base_url="http://127.0.0.1", client=("198.51.100.51", 50000), root_path="/core/")
        for path in (
            "/core//api/v1/public/info",
            "/core//llms.txt",
            "/core//api/v1/public/openapi.json",
        ):
            response = prefixed.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["code"] == "public_agents_disabled"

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
    read_principal = agent_principal(VerifiedAgentPrincipal(token_id="t1", token_name="r", scopes=frozenset({"read"})))
    assert read_principal.operations == READ_OPERATIONS
    assert "commit_write" not in read_principal.operations
    assert "plan_write" not in read_principal.operations
    draft_principal = agent_principal(
        VerifiedAgentPrincipal(token_id="t2", token_name="d", scopes=frozenset({"read", "draft"}))
    )
    assert draft_principal.operations == READ_OPERATIONS | {"plan_write"}
    assert draft_principal.authorization == frozenset({"write:plan"})
    assert read_principal.authorization == frozenset()
    assert "commit_write" not in draft_principal.operations
    assert draft_principal.admin is False


def test_agent_token_lifecycle_mcp_scopes_gates_and_audit(tmp_path: Path) -> None:
    app, config = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        reader = _create_token(client, "reader", ["read"])
        draft = _create_token(client, "drafter", ["read", "draft"])
        reader_bearer = reader["bearer_token"]
        draft_bearer = draft["bearer_token"]
        assert reader_bearer.startswith(TOKEN_PREFIX)
        assert reader["token"]["scopes"] == ["read"]
        assert "secret" not in json.dumps(reader["token"]).lower()

        listed = client.get("/api/v1/agent/tokens", headers=ADMIN_HEADERS)
        assert listed.status_code == 200
        assert {t["name"] for t in listed.json()["tokens"]} == {"reader", "drafter"}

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

        # Read scope cannot call plan_write; draft scope can reach plan_write.
        plan_denied = _mcp(
            client,
            reader_bearer,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "plan_write", "arguments": {"request": {}}},
            },
        )
        assert plan_denied.status_code == 200
        plan_payload = plan_denied.json()["result"]["structuredContent"]
        assert plan_denied.json()["result"]["isError"] is True
        assert plan_payload["errors"][0]["code"] == "permission_denied"
        plan_draft = _mcp(
            client,
            draft_bearer,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "plan_write", "arguments": {"request": {}}},
            },
        )
        assert plan_draft.status_code == 200
        draft_payload = plan_draft.json()["result"]["structuredContent"]
        assert "permission_denied" not in {e["code"] for e in draft_payload.get("errors", [])}

        # Human-only gate: commit_write is blocked in MCP and /v1/*, and counted.
        commit_mcp = _mcp(
            client,
            draft_bearer,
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
            headers={"Authorization": "Bearer " + draft_bearer},
            json={},
        )
        assert commit_http.status_code == 403
        assert commit_http.json()["errors"][0]["code"] == "human_only_gate"

        # Agent tokens on /v1/*: read operations allowed, operator endpoints gated.
        info = client.get("/v1/info", headers={"Authorization": "Bearer " + reader_bearer})
        assert info.status_code == 200
        assert "commit_write" not in info.json()["data"]["operations"]
        assert "providers" in info.json()["data"]["operations"]
        providers_http = client.post(
            "/v1/operations/providers",
            headers={"Authorization": "Bearer " + reader_bearer},
            json={},
        )
        assert providers_http.status_code == 200
        assert providers_http.json()["status"] == "completed"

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
        assert ("mcp:tool:commit_write", "human_only_gate") in outcomes
        assert ("/v1/operations/commit_write", "human_only_gate") in outcomes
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

        # Revocation.
        revoked = client.delete(f"/api/v1/agent/tokens/{reader['token']['id']}", headers=ADMIN_HEADERS)
        assert revoked.status_code == 200
        after_revoke = _mcp(client, reader_bearer, {"jsonrpc": "2.0", "id": 12, "method": "ping"})
        assert after_revoke.status_code == 401
        assert after_revoke.json()["error"]["code"] == "agent_token_revoked"
        http_revoke = client.get("/v1/info", headers={"Authorization": "Bearer " + reader_bearer})
        assert http_revoke.status_code == 401
        assert http_revoke.json()["errors"][0]["code"] == "agent_token_revoked"

        # Missing/invalid tokens.
        missing = client.post("/api/v1/agent/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 13, "method": "ping"})
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "agent_token_required"
        invalid = _mcp(client, "tl_agent_deadbeef.badsecret", {"jsonrpc": "2.0", "id": 14, "method": "ping"})
        assert invalid.status_code == 401
        assert invalid.json()["error"]["code"] == "invalid_agent_token"

        # Agent token rate limit: once per minute audit entry for rate-limited calls.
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

        # /mcp SDK token verifier accepts agent tokens and rejects bad/revoked tokens.
        store = app.state.agent_access_store
        verifier_config = ServiceConfig(
            tokens=config.tokens,
            public_url="https://relay.example",
            issuer_url="https://relay.example",
        )
        verifier = ConfiguredTokenVerifier(verifier_config, agent_store=store)
        access = asyncio.run(verifier.verify_token(draft_bearer))
        assert access is not None
        assert access.client_id == "agent"
        assert access.subject == f"agent:{draft['token']['id']}"
        assert access.scopes == ["draft", "read"]
        assert access.claims["agent_token_id"] == draft["token"]["id"]
        assert access.claims["agent_token_name"] == "drafter"
        assert asyncio.run(verifier.verify_token(reader_bearer)) is None
        assert asyncio.run(verifier.verify_token("tl_agent_deadbeef.badsecret")) is None
        service_access = asyncio.run(verifier.verify_token(ADMIN_TOKEN))
        assert service_access is not None
        assert service_access.subject == "operator"


def test_agent_token_expiry_and_store_validation(tmp_path: Path) -> None:
    store = AgentAccessStore(
        tmp_path / "store.json",
        valid_scopes=("read", "draft"),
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
    try:
        store.create_token(name="bad", scopes=["commit_write"])
    except Exception as exc:  # noqa: BLE001
        assert "Unsupported scope" in str(exc)
    else:
        raise AssertionError("commit_write scope must be rejected")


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
