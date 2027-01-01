# AGENTS.md — QuorumRelay

QuorumRelay is the standalone civic-data connector engine under the Townlight organization. Canonical source lives in `src/civic_data_connectors/`; `src/quorumrelay/` exposes compatibility facades over the same class identities. Do not reimplement provider rules in transports or consumer applications.

## Boundaries

- Provider rules belong in provider adapters; transports (`transports/http.py`, `transports/mcp.py`, `transports/agent_ready/`) adapt the shared `Engine.execute` contract only.
- Keep service authentication, consumer tenant identity, and upstream provider credentials separate. Never put credentials in `Source.url`, operation JSON, or logs.
- Additive parsers must not replace the 34 original compatibility formats.
- Licensing is report-only: never edit `LICENSE`, `NOTICE`, or other license files to resolve an audit finding.
- Published `v0.1.0.dev15` artifacts shipped under AGPL-3.0-only; current main source is Apache-2.0 for code and CC BY 4.0 for documents. Do not rewrite historical release notes.

## Agent-Ready Standard v1.0

- Unreleased `main` implements Level 3 for the standalone service; the published `0.1.0.dev15` release is Level 0. Keep `install-manifest.json`, `docs/AGENT-API.md`, `docs/llms.txt`, and the live routes in sync.
- `docs/llms.txt` must equal the live `GET /llms.txt` output; `tests/test_agent_ready.py` enforces this.
- Delegated agent tokens (`tl_agent_...`) are off by default, carry the `read` scope only (without `import_bundle`), and are blocked from `commit_write` and operator endpoints (`human_only_gate`). Operator controls require a trusted service token whose principal has `"admin": true`.
- Never weaken the public-agents OFF switch, shared public rate limit, public OpenAPI filtering, or human-only gates.

## Checks

Check tests twice before running or relying on them: re-read the test against the code it exercises, then confirm with a local run or trace.

```sh
python -m pip install -e ".[service,test]"
npm --prefix client ci && npm --prefix client run build
python scripts/validate_capabilities.py
python -X utf8 -m pytest tests -q
python -m ruff check src tests scripts examples
npm --prefix client test
python <forkcommons-.github>/tools/forkcommons-agent-check/agent_check.py verify-manifest install-manifest.json
```

Keep documentation parity: update `README.md`, `docs/USER-MANUAL.md`, `docs/DEVELOPER-GUIDE.md`, `docs/ARCHITECTURE.md`, `docs/INTERFACES.md`, `docs/MCP.md`, `docs/RELEASE-NOTES.md`, `docs/AGENT-API.md`, `docs/llms.txt`, `site/src/llms.txt`, and regenerate `docs/API-REFERENCE.md` when behavior changes. Run `npm ci && npm run build && npm run check` in `site/` after changing site inputs.
