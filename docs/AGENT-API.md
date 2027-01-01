# QuorumRelay Agent API guide

QuorumRelay follows the [ForkCommons Agent-Ready Standard v1.0](https://github.com/forkcommons/.github/blob/main/docs/AGENT-READY-STANDARD.md).

- **Package version:** `0.1.0.dev15` (schema `2.0.0`, API `v1`).
- **Release status:** the published `v0.1.0.dev15` artifacts predate the Agent-Ready rollout (`agent_readiness_level: 0`). The Level 3 agent surface described here is on unreleased `main` (`unreleased_main_level: 3`) and ships in the next tagged release. The manifest describes the tagged `v0.1.0.dev15` package; the discovery and agent endpoints listed here are on unreleased `main` (dev15 has no `/health` or Agent-Ready routes).
- **Manifest:** [`install-manifest.json`](../install-manifest.json).
- **Static discovery copy:** [`docs/llms.txt`](llms.txt) (identical to the live `/llms.txt`).

QuorumRelay is a standalone connector engine. The Agent-Ready surface is Starlette-native inside the `civic_data_connectors.transports.agent_ready` package (also re-exported from `quorumrelay.transports.agent_ready`); it does not depend on `townlight-core`.

## Public discovery surface

| Route | Auth | Notes |
|---|---|---|
| `GET /health` | none | Liveness, package version, schema version. Exempt from the public-agents OFF switch and public rate limit. |
| `GET /robots.txt` | none | `Content-Signal: search=yes, ai-input=yes, ai-train=no`; `Allow` rules precede `Disallow` rules. Exempt from the OFF switch and public rate limit. |
| `GET /llms.txt` | none | Machine-readable summary. Returns `403 public_agents_disabled` when the OFF switch is set; rate limited. |
| `GET /api/v1/public/openapi.json` | none | Filtered public-only OpenAPI 3.1 document. Contains only `GET` operations for public routes; no `securitySchemes`, no private prefixes. Returns `403 public_agents_disabled` when OFF; rate limited. |
| `GET /api/v1/public/info` | none | Service metadata, policy flags, and endpoint links. Returns `403 public_agents_disabled` when OFF; rate limited. |
| `GET /api/v1/public/providers` | none | Registered provider catalog and baseline formats (no credentials or tenant data). Returns `403 public_agents_disabled` when OFF; rate limited. |

The public-agents switch defaults to on. When the operator turns it off, `/llms.txt`, `/api/v1/public/openapi.json`, `/api/v1/public/info`, and `/api/v1/public/providers` return `403` with `{"error": {"code": "public_agents_disabled"}}`; `/health` and `/robots.txt` stay available. A polite per-client sliding-window rate limit (default 60 requests/minute) returns `429 public_rate_limited` with `Retry-After`. Discovery routes (`/llms.txt`, `/api/v1/public/openapi.json`) and public routes (`/api/v1/public/info`, `/api/v1/public/providers`) share one per-client bucket.

The existing full OpenAPI document at `GET /openapi.json` is served without authentication (it is a service description document) and the public OpenAPI intentionally omits it. Authenticated service routes (`/v1/*`, `/mcp`) accept either a service token or an enabled scoped agent token (see below).

## Operator controls

Operator endpoints require a trusted service bearer token whose configured principal has `"admin": true` (in local-only mode with no configured service tokens, non-agent local requests use the local principal; agent tokens `tl_agent_...` are still authenticated and gated). Delegated agent tokens (`tl_agent_...`) are always rejected with `403 human_only_gate`. The operator screen is API-only on unreleased `main`; a dedicated Agent Access UI or CLI is pending.

| Route | Method | Purpose |
|---|---|---|
| `/api/v1/agent/policy` | `GET`, `PUT` | Read or update `public_agents_enabled`, `ai_training_allowed`, `delegated_agents_enabled`, `rate_limit_per_minute`. |
| `/api/v1/agent/tokens` | `GET`, `POST` | List tokens or mint a scoped bearer token (`name`, `scopes`, optional `ttl_seconds`). The secret is returned once. |
| `/api/v1/agent/tokens/{token_id}` | `DELETE` | Revoke a token. |
| `/api/v1/agent/audit` | `GET` | Audit entries, rejected-call summary, ping count, and audit persistence failures. |

Agent tokens use the format `tl_agent_<id>.<secret>`. The only supported scope is `read` (token creation with any other scope, including `draft`, returns `422`):

- `read` grants all read operations except `import_bundle` (which persists imported data and is not granted to agent tokens): `providers`, `capabilities`, `identify`, `validate_source`, `discover`, `fetch`, `normalize`, `search`, `import_preview`, `export`, `receipt`, `status`, `cancel`.
- `plan_write` and `commit_write` are never granted to agent tokens; `commit_write` is a human-only gate.
- Token names must be 1..=80 valid UTF-8 characters.

Delegated agent access is off by default (`delegated_agents_default: false`). Until the operator enables `delegated_agents_enabled`, agent-token requests return `403 delegated_agents_disabled`.

## Agent MCP endpoint

`POST /api/v1/agent/mcp` is a JSON-RPC 2.0 MCP endpoint authenticated with an agent bearer token (`Authorization: Bearer tl_agent_<id>.<secret>`). Only `POST` is accepted (`405` with `Allow: POST` otherwise). Methods: `initialize`, `notifications/*`, `ping`, `tools/list`, `tools/call`.

Tools: `quorumrelay_health` (requires `read` scope) plus one tool per engine operation (`providers`, `capabilities`, `identify`, `validate_source`, `discover`, `fetch`, `normalize`, `search`, `import_preview`, `import_bundle`, `export`, `plan_write`, `commit_write`, `receipt`, `status`, `cancel`). Operation tools take `{"request": {...}}` and return the complete schema `2.0.0` engine envelope.

- `commit_write` returns `isError: true` with `code: human_only_gate` for agent tokens and is recorded in the audit trail.
- `ping` is counted in memory and does not write an audit entry, so a client cannot flood the bounded audit log.
- Per-token rate limiting returns HTTP `429` with `Retry-After` and `{"error": {"code": "agent_rate_limited"}}`; the rate-limited audit entry is written at most once per token per minute.
- Every other MCP request is audited with token id, name, method, path/tool label, outcome, and status code.

When `config.mcp` is enabled, the official SDK Streamable HTTP endpoint at `/mcp` is wrapped by the same agent guard: agent tokens are authenticated, rate-limited, and audited on every request (including `initialize`, `tools/list`, `resources/list`, and invalid-token attempts, which increment the rejected-call summary); `tools/call` and artifact resource reads enforce the same scopes, human-only gate, and audit trail. A `tl_agent_` token in any Authorization header form (including non-Bearer schemes or mixed headers) is rejected rather than falling back to a local or service principal. The stdio MCP server keeps its local-principal behavior.

## Agent tokens on the HTTP API

When an agent bearer token is presented to the existing service routes, it is accepted with the token's scopes:

- `GET /v1/info` returns the operations allowed for the token.
- `POST /v1/operations/{operation}` and `POST /v1/jobs/{operation}` run allowed operations; `commit_write` returns `403 human_only_gate` and `import_bundle` returns `403 permission_denied`.
- `POST /v1/files` and `GET /v1/files/{handle}` follow the token's read/export operations.

Each agent-authenticated HTTP call is audited, including calls that time out or are cancelled (`deadline_exceeded` / `cancelled`). Per-token rate limiting returns `429 agent_rate_limited` with `Retry-After`. Invalid, revoked, or expired tokens increment the rejected-call summary; repeated invalid attempts are throttled (`429 agent_auth_rate_limited` with `Retry-After`).

## Human-only gates

- `commit_write` on HTTP, agent MCP, and `/mcp` requires a human operator service token; agent tokens are rejected (`403 human_only_gate` or an `isError` tool result).
- Agent Access policy, token, and audit administration require an admin service token; agent tokens are rejected.
- Provider credentials, tenant scopes, and write grants remain trusted operator configuration and are never accepted from agent request bodies.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `QUORUMRELAY_PUBLIC_AGENTS_ENABLED` | `true` | Public-agents OFF switch default for a new sidecar. When set to false, it also forces public agent access off even when a persisted sidecar policy says on. |
| `QUORUMRELAY_AI_TRAINING_ALLOWED` | `false` | AI-training policy flag. |
| `QUORUMRELAY_DELEGATED_AGENTS_ENABLED` | `false` | Delegated agent token policy default. |
| `QUORUMRELAY_AGENT_RATE_LIMIT_PER_MINUTE` | `60` | Per-client public and per-token agent rate limit (clamped 1..600). |
| `QUORUMRELAY_AGENT_ACCESS_PATH` | platform default | Explicit path to the agent-access sidecar JSON. |
| `TOWNLIGHT_PROFILE_ROOT` | unset | Uses `<root>/agent-access/quorumrelay.json` when the explicit path is unset. |
| `QUORUMRELAY_TESTING` | unset | When truthy and no path override is set, uses a per-process temporary sidecar path. |

Default sidecar path outside testing: `%LOCALAPPDATA%\QuorumRelay\agent-access\quorumrelay.json` on Windows, `~/.local/state/quorumrelay/agent-access/quorumrelay.json` elsewhere. If the sidecar is corrupt, unreadable, or its directory cannot be created, the store fails closed in memory (public and delegated agent access off, no tokens) and logs a warning.

Service tokens and their principals are configured in the existing `ServiceConfig` JSON (`tokens` map). Add `"admin": true` to a trusted service principal to allow operator controls, for example:

```json
{
  "tokens": {
    "operator-service-token-at-least-16-chars": {
      "principal": "operator",
      "client_id": "operator",
      "admin": true
    }
  }
}
```

## Examples

```sh
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/robots.txt
curl -s http://127.0.0.1:8765/llms.txt
curl -s http://127.0.0.1:8765/api/v1/public/openapi.json
```

Create an agent token (operator admin token) and enable delegated agents:

```sh
curl -s -X PUT http://127.0.0.1:8765/api/v1/agent/policy \
  -H "Authorization: Bearer $OPERATOR_TOKEN" -H "Content-Type: application/json" \
  -d '{"delegated_agents_enabled": true}'
curl -s -X POST http://127.0.0.1:8765/api/v1/agent/tokens \
  -H "Authorization: Bearer $OPERATOR_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "research-agent", "scopes": ["read"], "ttl_seconds": 3600}'
```

Call the agent MCP endpoint with the returned `bearer_token`:

```sh
curl -s -X POST http://127.0.0.1:8765/api/v1/agent/mcp \
  -H "Authorization: Bearer $AGENT_TOKEN" -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
```

## Verification

```sh
python <forkcommons-.github>/tools/forkcommons-agent-check/agent_check.py verify-manifest install-manifest.json
python -c "import json, jsonschema; jsonschema.validate(json.load(open('install-manifest.json')), json.load(open('<forkcommons-.github>/schemas/install-manifest.v1.schema.json')))"
```

## Licensing

Licensing findings are report-only. Never edit `LICENSE`, `NOTICE`, or other license files to resolve an audit finding. Published `v0.1.0.dev15` artifacts shipped under AGPL-3.0-only; current main source is Apache-2.0 for code and CC BY 4.0 for documents.
