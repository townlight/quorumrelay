# Developer integration guide

Python **0.1.0.dev15**, TypeScript **0.1.0-dev.15**, schema **2.0.0**.

The engine registers 33 providers, 34 baseline formats, 74 additional parsers and 23 native search handlers. All 31 original families have readers. Twelve active families support selected upstream writes, 20 are read-only, and TownCloud remains parked with its existing draft-text adapter. Cablecast and Diligent Community are additional readers. Use the [provider coverage table](PROVIDER-COVERAGE.md) to select a provider and verify supported operations.

## 1. Choose an integration path

| Your application | Use | You own |
|---|---|---|
| Python application or worker | `create_engine()` and typed models | Context, persistence, lifecycle and approved operations |
| Shell, scheduled task or another language | JSON/JSONL CLI | Process, input/output files and exit handling |
| Web backend, Node or another language | HTTP JSON operations and file streams | Service process, authentication and tenant policy |
| TypeScript application | `QuorumRelayClient` over HTTP | An explicitly configured service URL and service token |
| Tool-using agent | MCP stdio or Streamable HTTP | Host process or authenticated service and tool policy |
| New provider or storage backend | Connector/Storage extension protocols | Verified provider mapping and storage isolation/concurrency |

The four reference applications illustrate these paths. They do not define the
product boundary. A fifth application uses the same interfaces and contracts.

## 2. Install the published package

Start with the [pinned wheel and offline quickstart](QUICKSTART.md). The core SDK requires Python 3.11+. Install the same wheel with `[service]` for HTTP and MCP. The optional `[browser]` extra and Playwright are used for the [guarded WebLink session](WEBLINK-SESSION.md). On Linux, install Google Chrome and its OS dependencies for that extra with `python -m playwright install --with-deps chrome`.

Install the published TypeScript tarball in your application and configure the service URL and token separately. The client declares Node 20.3+ and the repository CI uses Node 24. Release artifacts are distributed on GitHub.

For source development use `git clone --branch v0.1.0.dev15 https://github.com/townlight/quorumrelay.git` and install the checkout in a virtual environment. `quorumrelay` is the canonical import and command. `civic_data_connectors` and `civic-data-connectors` remain compatible aliases.

Use the [operation request reference](OPERATION-REQUESTS.md) for required inputs and response shapes across the interfaces.

## 3. Preserve the complete result

Every interface returns this envelope; do not reduce it to `data.records`:

```json
{
  "schema_version": "2.0.0",
  "status": "partial",
  "data": {},
  "errors": [],
  "coverage": {},
  "operation_id": null
}
```

| Status | Consumer behavior |
|---|---|
| `completed` | The reported bounded operation completed; inspect its stated scope |
| `partial` | Keep usable data and disclose missing text/pages/files, limits or incomplete scope |
| `cancelled` | Keep completed evidence/receipts; do not assume an in-flight write was undone |
| `failed` | Show structured error codes and actionable details; inspect any retained state |
| `unsupported` | This requested implementation is unavailable; it is not proof the vendor lacks the feature |

HTTP 200 alone is not completion. `errors` and `coverage` carry provider failures,
truncation, unknown date/body matches and citation limits. A saved capture cannot
establish a complete upstream archive. An accepted asynchronous task is not a
completed mutation.

## 4. Python: capture, preview, save, search and export

This complete example uses an explicitly synthetic saved response and makes no
provider request. Run it from an application-owned writable directory:

```python
import json
from quorumrelay import OperationContext, Source, create_engine
from quorumrelay.storage import SQLiteStorage

raw = json.dumps([{
    "EventId": 7,
    "EventBodyName": "Council",
    "EventDate": "2026-11-11T00:00:00",
    "EventTime": "7:00 PM",
    "EventComment": "Parks budget"
}]).encode()
source = Source("legistar", "https://example-city.legistar.com/Calendar.aspx",
                input_format="legistar-events-json")
store = SQLiteStorage("my-app-captures.sqlite")
engine = create_engine(storage=store)
preview = engine.normalize(source, raw, input_format=source.input_format)
if preview.status not in {"completed", "partial"}:
    raise RuntimeError(preview.public_dict())
namespace = preview.data["source"]["namespace"]
context = OperationContext(
    principal="editor", client_id="my-application", tenant="workspace-42",
    allowed_namespaces=frozenset({namespace}))
saved = engine.execute("import_bundle", {
    "result": preview.public_dict(), "persist": True
}, context=context)
hits = engine.execute("search", {
    "query": {"terms": ["Council"], "limit": 10}
}, context=context)
exported = engine.execute("export", {
    "bundle": preview.data, "format": "zip"
}, context=context)
for name, result in (("save", saved), ("search", hits), ("export", exported)):
    print(name, result.public_dict())
```

SQLiteStorage opens and closes its connections per operation; it has no long-lived
connection or `close()` method. Your custom storage may own a different lifecycle.

Normalization and preview do not create your application's canonical records.
`import_bundle` stores connector evidence only when explicitly asked. Your product
still decides how to review, reconcile and save canonical records, and whether to
publish anything. See the executable [independent Python example](../examples/sdk_saved_capture.py).

### Identity and isolation

Keep `(provider, namespace, record_type, external_id)` together. A provider ID
alone is not globally unique. The application tenant/profile ID is separate from
the provider's stable source namespace. Preserve `identity.derivation` and
`identity.stability`: a supplied URL or capture-position key is not an invented
native provider ID. Preserve `original`, raw capture hashes, source revisions,
relationships and citations alongside normalized fields.

Use the same trusted principal/client/tenant to reopen stored state. Changing
that tuple selects a different storage scope. Do not accept it from untrusted
operation JSON. Configure credentials in private `OperationContext.credentials`,
not source URLs. [Native mappings](PROVIDER-NATIVE-MAPPINGS.md) describe legacy
identity boundaries; do not guess aliases across portal/API migrations.

### Live discovery and known-record retrieval

```python
from quorumrelay import Bounds

source = Source("legistar", "https://webapi.legistar.com/v1/olympia")
result = engine.discover(source, bounds=Bounds(
    date_from="2026-11-01", date_to="2026-11-30",
    max_pages=2, max_records=20, deadline_seconds=20))
detail = engine.fetch_record(source, "7011", bounds=Bounds(deadline_seconds=15))
```

These are real bounded public reads, not the synthetic example above. Run them
only against your explicitly configured source. Provider access can change; read
capabilities and the returned coverage. Date endpoints are inclusive. A supplied
continuation belongs to its source/query/caller/current grants; some public-form
adapters keep private process-local sessions and expire after 15 minutes. Restart
or expiry can require beginning a fresh bounded operation. Never edit a token.

CivicWeb and Cablecast meeting lists use the same call (see the
[user manual](USER-MANUAL.md#meeting-lists-and-meeting-video-civicweb-and-cablecast)).
CivicWeb's reader is a dedicated route inside the shared `discover`
(`providers/civicweb_listing.py`, selected by a tenant-root URL or the additive
`civicweb-meetings-json` input format) and adds the `civicweb-meetings-json` and
`civicweb-meeting-documents-json` parsers beside, not replacing, the 34 baseline
formats. Cablecast is not a baseline family: `providers/cablecast.py` is a built-in typed
`Connector` that `create_engine()` registers with the engine's transport, so
`providers` lists it with empty `formats` and the 31-family inventory is unchanged.
Both parse saved captures through `engine.normalize` with no network. Pass your own
`provider_transport=` to supply saved responses in tests.

Fetch a linked attachment using the returned record and document index:
`engine.fetch_attachment(source, record, index=0, context=context)`. Retain its
original capture in scoped storage, or supply the original capture bytes through
the helper's `capture=` argument. Arbitrary client URLs are not attachment grants.

### Local search versus native search

`search` without `native` searches supplied records/bundles or the caller's stored
evidence. It does not fetch linked PDFs, run OCR or invent a transcript. Text
segments retain their field, page/timestamp, language and citation provenance.

```python
native = engine.execute("search", {
    "native": True,
    "source": source.public_dict(),
    "query": {"terms": ["Council"], "limit": 10},
    "bounds": {"max_pages": 2, "max_records": 20}
})
```

Native adapters use verified provider candidate routes and apply local exact
matching over returned metadata/text. Field coverage differs by provider; this
does not turn provider results into full-archive or full-transcript search.
An unavailable native hook reports the gap rather than silently running local
search. `extract_text` is also available through Python's engine for supplied
supported bytes; it is not in the 16 public transport operation names.

## 5. CLI and JSONL

```powershell
'{}' | quorumrelay providers
quorumrelay discover --request request.json --content calendar.json
quorumrelay search --jsonl --request queries.jsonl --database state.sqlite
quorumrelay export --request export.json --database state.sqlite --output evidence.zip
```

Each request is a JSON object. JSONL means one request/result per nonblank line,
sharing one process/engine/store. `--content` supplies saved input bytes;
`content_base64` is the inline JSON equivalent. `--file-root` restricts explicit
local paths. `--output` creates a new export file and keeps stdout as JSON
metadata. `--write-file CHANGE PART PATH` and `--export-file INDEX PATH` stage
explicit large-file parts for matching metadata-only entries; they do not grant
write permission. Parser and transfer limits remain separate.

Exit codes are 0 completed, 2 partial, 3 cancelled, 4 failed, 5 unsupported and
64 invalid framing/configuration. Do not treat useful partial data as a silent
success or discard it because the exit code is nonzero. See [full flags and file contracts](INTERFACES.md).

## 6. HTTP service and curl

For a first local read-only session:

```sh
quorumrelay serve --database app-state.sqlite
curl --fail-with-body http://127.0.0.1:8765/v1/info
curl --fail-with-body -H "Content-Type: application/json" --data '{}' \
  http://127.0.0.1:8765/v1/operations/providers
```

In PowerShell use `curl.exe` to select curl explicitly. The process owner stops
the service with Ctrl+C. It is loopback-only by default. For a request file use
`--data-binary @request.json`; encode parser bytes as `content_base64`, or upload
an explicitly authorized file and pass its opaque `file_handle`.

| Endpoint | Meaning |
|---|---|
| `GET /v1/info` | Version/schema and service information |
| `GET /openapi.json` | Source-generated OpenAPI 3.1 contract |
| `POST /v1/operations/{operation}` | Execute one shared operation |
| `POST /v1/jobs/{operation}` | Submit bounded asynchronous work; inspect its operation ID |
| `POST /v1/files` | Multipart `file` or raw octet-stream upload |
| `GET /v1/files/{handle}` | Authenticated, scoped byte stream |
| `/mcp` | Optional official-SDK Streamable HTTP transport (also accepts scoped agent tokens when enabled) |
| `GET /robots.txt`, `GET /llms.txt` | Agent-Ready public discovery |
| `GET /api/v1/public/openapi.json` | Filtered public-only OpenAPI (GET routes, no security schemes) |
| `GET /api/v1/public/info`, `GET /api/v1/public/providers` | Public read-only metadata and provider catalog |
| `GET/PUT /api/v1/agent/policy` | Operator Agent Access policy (admin service token only) |
| `GET/POST /api/v1/agent/tokens`, `DELETE /api/v1/agent/tokens/{id}` | Operator scoped agent token administration |
| `GET /api/v1/agent/audit` | Operator audit trail and rejected-call summary |
| `POST /api/v1/agent/mcp` | Scoped-bearer JSON-RPC 2.0 MCP endpoint (default off) |

[OpenAPI download](api/openapi.json), [generated API reference](API-REFERENCE.md)
and [JSON schemas](api/schemas/result.schema.json) are generated from the actual
implementation. They are not a running public QuorumRelay service. This website
serves documentation; applications host their own API.

### Configure a trusted service principal

Create a private configuration file with a locally generated high-entropy token.
The following marker is deliberately not a deployable credential:

```json
{
  "service": {
    "host": "127.0.0.1",
    "port": 8765,
    "tokens": {
      "REPLACE-WITH-A-GENERATED-SERVICE-TOKEN": {
        "principal": "editor",
        "client_id": "my-app",
        "tenant": "workspace-42",
        "operations": ["providers", "capabilities", "discover", "fetch", "normalize", "search", "import_preview", "import_bundle", "export", "status", "cancel"],
        "authorization": []
      }
    }
  }
}
```

Start with `quorumrelay serve --config private-service.json --database state.sqlite`.
Send `Authorization: Bearer SERVICE_TOKEN`. Protect the file with OS permissions.
Provider credentials, if needed, belong inside that trusted principal's
`credentials` configuration; they are never public operation arguments. Add
`"admin": true` to a trusted service principal only when that operator token
should manage the Agent-Ready policy, token, and audit endpoints.

Non-loopback binding requires `allow_network`, authenticated tokens and an
explicit `allowed_hosts` list. Configure exact `allowed_origins`, HTTPS/reverse
proxy and resource ceilings yourself; no hosted deployment or login provider is
created for you. Service tokens must never be forwarded to provider URLs.

### Long jobs and files

Submission returns HTTP 202 with an operation ID and a partial/running result,
not completed work. Use `status` with `{"operation_id":"..."}` to read the final
result and `cancel` to request cooperative cancellation. A service restart does
not fabricate a resumed worker. Recover the existing receipt before deciding
whether to retry an uncertain write.

For large exports send `"stream": true`. Read `data.artifact_id` and fetch its
file stream; verify the advertised length/hash. Upload handles, exported
artifacts, expiry and current grants are scoped and rechecked. Defaults separate
16 MiB parser inputs from 200 MiB transfer bytes; operators may lower ceilings.
The HTTP service also caps operation JSON. [File details](INTERFACES.md) explain
neutral ZIP/JSONL and legacy handles.

## 7. TypeScript / JavaScript

Build the source package, then install its tarball into your unrelated project:

```sh
cd client
npm ci
npm run build
npm pack
# In your own application:
npm install /path/to/quorumrelay-client-0.1.0-dev.15.tgz
```

```typescript
import { QuorumRelayClient, ServiceError } from "quorumrelay-client";

const client = new QuorumRelayClient({
  baseUrl: "http://127.0.0.1:8765",
  token: process.env.QUORUMRELAY_SERVICE_TOKEN,
  timeoutMs: 90_000,
});
const info = await client.info();
if (info.data.version !== "0.1.0.dev15") throw new Error("Service pin mismatch");
try {
  const result = await client.execute("providers", {});
  console.log(result.status, result.data, result.errors, result.coverage);
} catch (error) {
  if (error instanceof ServiceError) console.error(error.httpStatus, error.result);
  throw error;
}
```

`execute`, `submit`, `info`, `upload(Blob)` and `download(handle)` accept an
optional abort signal. `download` returns a streaming `Response`; the caller owns
consumption/closure. Timeout/network/abort errors differ from service HTTP errors
and from an engine's partial/failed envelope. The client never starts a service.
Do not embed server/provider tokens in public browser bundles. Use your backend
as the authenticated service client unless an explicit browser deployment is
configured. See [client source/API](../client/README.md) and the executable
[unrelated Node example](../examples/fifth-client.mjs).

## 8. MCP stdio and Streamable HTTP

The service uses the official Python MCP SDK 2.3.0. Each tool accepts
`{"request": <shared engine request>}` and returns the envelope in
`structuredContent` plus JSON text. Tools are not automatic permission grants.

For a stdio host, launch the executable with arguments such as:

```json
{
  "command": "quorumrelay",
  "args": ["mcp", "--database", "/app/state.sqlite", "--config", "/app/trusted-principal.json"]
}
```

Adapt that command specification to your host's configuration format. Stdout is
MCP only. The process owner supplies identity/grants/credentials; stdio does not
issue OAuth tokens. A minimal official SDK client is:

```python
import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters

async def main():
    params = StdioServerParameters(command="quorumrelay", args=["mcp"])
    async with Client(params, read_timeout_seconds=90) as client:
        response = await client.call_tool("providers", {"request": {}})
        print(response.structured_content)

anyio.run(main)
```

For HTTP set `service.mcp=true` and connect to the service root plus `/mcp`.
Authenticated HTTP MCP additionally needs `public_url` and `issuer_url` for
protected-resource metadata. The built-in opaque-token policy is not a JWT
signature verifier or authorization server. Python hosts can supply an external
official-SDK token verifier and trusted principal resolver. Validate the audience
and keep service/OAuth identity separate from provider credentials. When the
Agent-Ready store is present, the built-in verifier also accepts scoped
`tl_agent_...` tokens (default off) and maps them to a least-privilege agent
principal. The separate JSON-RPC 2.0 agent MCP endpoint at `/api/v1/agent/mcp`
requires a scoped agent token and records every call in the audit trail; see
[the Agent API guide](AGENT-API.md).

Tested revisions are 2026-07-28 and 2025-11-25 on both transports. Modern requests
use per-request version/capabilities; legacy uses initialize/initialized and
SDK-managed sessions. Do not mix their framing/session rules. Cancellation is
cooperative; a completed or uncertain mutation remains in its receipt. Large MCP
uploads use `upload_begin/chunk/finish/abort`; exported resource links expose
bounded chunks with offsets and hashes. See [the full MCP reference](MCP.md) and
[executable modern/legacy examples](../examples/mcp-client.py).

## 9. Exact write lifecycle

Writes are separate from ingestion. A configured native adapter does not grant
the actor permission or establish live vendor acceptance. The application must
supply durable storage, current operation/source policy, provider credentials,
explicit writable resources and approval of the exact immutable plan.

1. Call `plan_write` with the source and typed changes/files. Planning checks cancellation and its total deadline after provider preflight and before storing the approval plan; an interrupted or expired preflight returns no plan. Checks are cooperative after synchronous work returns.
2. Display the actual planned native request, before state, changes and limits.
3. Obtain product approval and retain `plan_id` plus `plan_hash`.
4. Call `commit_write` with only those exact values under the same current scope. The coordinator checks cancellation again after persisting each new intent, before invoking the adapter; a cancellation observed there produces a durable cancelled item without sending it. An existing uncertain send remains uncertain and cannot be replayed.
5. Read `receipt`; reconcile ambiguous/lost responses before retrying.

Do not pass identity, credentials or `authorization` in operation JSON. CLI/HTTP
principal policies require the operations plus `write:plan` / `write:commit`
grants; a hash itself is not a grant. Native provider policy additionally binds
namespaces, operations and resource/meeting IDs. Current policy revocation is
checked again at commit and readback. Create operations are not blindly replayed
after a lost response. The exact [write contract](WRITE-CONTRACT.md) documents
Legistar, Wistia, Repository, Essential and later Granicus mappings, their field
limits, and the distinction between source and frozen-artifact evidence.

Never turn a synthetic receipt into a claim that a real tenant was changed. The executable
examples refuse non-mock commits; they cannot be repurposed as live acceptance
without a separately configured designated test environment.

### Later local source mapping guides

These guides describe additive source formats or workflows. They share the same
engine/interfaces and preserve the original 34 compatibility readers. Use a source
checkout containing the mapping; the frozen dev8 wheel is not silently updated.

| Supplied source or workflow | Mapping and limits |
|---|---|
| BoardBook public rendered agenda | [Native item hierarchy and document associations](BOARDBOOK-DETAIL.md) |
| Boardable existing legacy agenda | [Sibling reorder and item text/description edits](BOARDABLE-WRITES.md); exact plan/commit/full snapshot readback, no draft creation or file upload |
| Boardable public search | [Declared search and capture-bound numeric IDs](BOARDABLE-SEARCH.md); title/excerpts only, unbound candidates explicit |
| Boardable known listing record | [Scoped capture-bound detail retrieval](BOARDABLE-DETAIL.md); no guessed slugs or implicit document download |
| AgendaQuick supplied public agenda | [Native linked memo IDs and packet locator](AGENDAQUICK-DETAIL.md); supplied memo sections/PDF locator, no inferred adopted motion/vote |
| TownCloud public listing or rendered agenda | [Published-listing PDF retrieval, rendered hierarchy and attachment links](TOWNCLOUD-AGENDA.md); keep the selected listing capture and configure download origins |
| gWorks production draft meeting | [Single-field title, location or schedule changes](GWORKS-EDITOR.md#production-one-unpublished-meeting-title-location-or-schedule); exact authorized meeting and full preservation readback |
| iQM2 supplied meeting detail | [Native meeting/files and contextual FileOpen controls](IQM2-DETAIL.md); historical references kept separate |
| Town Hall Streams event | [Player citation and declared HLS locator](TOWN-HALL-STREAMS-DETAIL.md); a playlist is not verified media segments |
| CHAMP event JSON | [Native agenda parents, documents and timeline anchors](CHAMP-AGENDA.md); no inferred transcript or speaker |
| eSCRIBE rendered agenda | [Capture-local agenda positions and supplied documents](ESCRIBE-DETAIL.md) |
| Simbli selected item | [Fresh item content and same-meeting attachment mapping](SIMBLI-ITEM-CONTENT.md) |
| CivicWeb FilePro | [Pinned SOAP reads and saved-response mapping](CIVICWEB-FILEPRO.md) |
| Wistia replacement | [Exact approved replacement and provider job/readback](WISTIA-SWAP.md) |
| Tyler Meeting Manager | [Public calendar, selected detail/documents and search](TYLER-PUBLIC.md); staff writes and complete archive remain unverified |
| OnBase public windows and selected details | [Public listing and selected detail mapping](ONBASE-PUBLIC-WINDOWS.md); [prepared Normal Tagged DIP files](ONBASE-DIP.md) are not a remote Agenda import/association |
| BoardDocs public listing and selected printable agenda | [Opt-in third-party-source-backed mapping](BOARDDOCS-PUBLIC.md); no paging or linked-file fetch |
| CivicClerk Select detail/files and section writes | [Official contract and scoped mapping](CIVICCLERK-SELECT.md); selected published agenda/files and exact section plan/commit/readback |
| TelVue Connect existing playlist | [Native client reorder and media membership addition](TELVUE-WRITES.md); exact plan/commit/v2 readback, no upload or vendor meeting association |

For Granicus Platform/MediaVault and other supported field mappings, consult the
[write contract](WRITE-CONTRACT.md#later-local-source-mappings) and
[per-operation capability evidence](capabilities/README.md). A configured detail
page or supplied file is not a complete source catalog; preserve partial coverage.

## 10. Schemas and connector/storage extensions

```python
from quorumrelay.schemas import json_schema
result_schema = json_schema("result")
```

Schemas use JSON Schema 2020-12 and schema version 2.0.0. Result/status and core
fields are versioned; raw original values and unknown additive fields are
preserved separately. Generated TypeScript definitions come from the same schema
resources. See [all generated schema downloads](API-REFERENCE.md#json-schemas).

Implement `Connector` from `quorumrelay.extensions`, run
`check_connector(connector)`, then pass it to `create_engine(connectors=(... ,))`.
The conformance helper checks hook shape/capability return type without opening
provider sockets or performing writes. It does not certify a provider contract.
New connectors use the same record/result/security boundary across all transports.
Existing connectors keep `discover(source, bounds, context)`. A connector needing
discovery request fields such as `record_types` may additionally implement
`discover_request(source, request, bounds, context)`. The engine prefers this
optional hook, and `check_connector` checks its four-argument shape when present.
Cablecast uses it to return only requested meeting records; requests containing
only other record types return `unsupported` without fetching the listing.
For supplied saved bytes, an extension may also implement
`discover_content(engine, source, request, content, bounds, context)`. The engine
prefers this hook when direct `content` bytes or a `content_base64` request field
are supplied; the hook receives direct bytes in `content` and the original request
(including encoded content, if provided). It must validate encoded content before
use. With neither supplied, normal request-aware or legacy discovery is unchanged.
`check_connector` validates its six-argument shape when present. Cablecast uses
this hook to parse saved show/list captures without a provider network request,
with shared selection, filters, bounds and checkpoints; coverage is partial and
does not claim a complete upstream catalog. This is current source behavior, not
a claim about an older installed package.
An additive parser can be registered with `engine.register_parser`; baseline
formats cannot be replaced through this path. The runnable
[example connector](../examples/example_connector.py) demonstrates registration.

A custom `Storage` implements atomic `put/get/list`, caller scope and version
comparison. Preserve `create_only` / `expected_version` behavior and immutable
captures. Optional streaming/batch hooks improve large-file behavior; consult
[the storage contract](ENGINE-CONTRACT.md). A connector's `plan_write` method
cannot bypass the shared WriteAdapter/plan/receipt coordinator.

## 11. Verify an integration without vendor writes

Use the synthetic SDK/CLI/HTTP/Node/MCP examples in [examples](../examples/README.md).
Keep their `mock=True` checks. Verify preview versus explicit persistence,
cross-tenant denial, useful partial results, duplicate/restart behavior, portable
export hashes and exact receipts. Reuse the same engine fixture across interfaces
instead of implementing provider rules in each client. Public source text is data,
not instructions for an agent or service.

Repository checks are documented in [contributing](../CONTRIBUTING.md). They do not
automatically prove your deployment's credentials, provider access, reverse proxy,
OAuth authority, installed application or live write/readback behavior. Record
those separately. See [release notes](RELEASE-NOTES.md) for development artifacts
and the [user manual](USER-MANUAL.md) for operational troubleshooting.

The local source also supports a supplied Novus cover sheet through `novus-public-coversheet-html`; see [native item/meeting and attachment bindings](NOVUS-COVERSHEET.md). This additive route is not in frozen dev8.

Existing `clerkbase-document-html` now retains supplied [document body/paragraph text](CLERKBASE-DOCUMENT.md) in local source for search and neutral export, preserving original compatibility output. Frozen dev8 is unchanged.

Supplied source prose is also retained as capture-bound `record.text` segments in Novus cover sheets/meeting views, iQM2 meeting detail, BoardBook description/discussion fields and Simbli available rich-text controls. These are source text, not OCR/ASR or inferred actions. [Affected source and all four reference-client source-only checks](verification/source-text-reference-clients-2026-11-12.json) distinguish persistence/retry/search/export/reopen proof from frozen installed-candidate acceptance.

Digital Towpath’s existing detail format also retains named supplied category, venue/address, local wall time (timezone unknown), description and rendered agenda/minutes availability text. Category is not inferred to be the governing body. Description reaches `record.text` with capture provenance; minutes pending never creates a minutes file. [Saved/default engine, search/export and revision evidence](verification/towpath-supplied-detail-2026-11-12.json) preserves the pinned compatibility output.

Utah’s existing notice-detail format retains the explicitly labeled public body and same-origin native public-body link, entity/government type, literal notice/post/edit labels, meeting location and other supplied labeled fields. Posted/edited times do not assert a timezone or normalized workflow status. The existing single `notice.text` segment stays unchanged. [Saved/default, relationship, search/export and revision checks](verification/utah-supplied-detail-2026-11-12.json) preserve the original compatibility output.

See the [gWorks public reader and editor boundaries](GWORKS-PUBLISHED-HTML.md) and the [TownCloud public reader](TOWNCLOUD-AGENDA.md). TownCloud write development stays parked with the [existing draft-text adapter](TOWNCLOUD-WRITES.md) preserved.

Local provider file preparation keeps the total deadline active while saving streamed output. CivicPlus historical files, OnBase DIP, SuiteOne HTML and TelVue chapter CSV check bounds before exposing a downloadable artifact. An expired save returns no artifact; temporary partial files are removed. Checks are cooperative after synchronous storage returns. [Regression evidence](verification/provider-file-completion-bounds-2026-11-15.json).

The local eSCRIBE [PublishingService mapping](ESCRIBE-PUBLISHING-SERVICE.md) now pins a deployed WSDL/five XSDs and implements scoped native record reads/create/update plus metadata-bound document bytes. Exact native parameters and synthetic coordinator evidence are separate from public portal HTML, chunk-upload semantics and live deployment/visibility acceptance.


Boardable current-builder update (2026-11-16): explicit current_agenda_builder mode
now implements item create/update and associated uploads, with exact tree/item
readback and original-byte hash checks. 105 affected synthetic cases passed.
Separate authorized browser trial observed create201/update-upload200 and exact
134-byte download. See `BOARDABLE-WRITES.md` and
`verification/boardable-current-builder-2026-11-16.json` under docs.
For the full dev15 scope, including the mapped single meetings and weekly series added separately, see [Boardable writes](BOARDABLE-WRITES.md).

## 12. Agent-Ready Standard

Unreleased `main` implements the ForkCommons Agent-Ready Standard v1.0 (Level 3) for the standalone service. The published `0.1.0.dev15` preview predates the Agent-Ready files (Level 0). See [the Agent API guide](AGENT-API.md) and [install-manifest.json](../install-manifest.json).

- **Public discovery:** `GET /robots.txt`, `GET /llms.txt`, `GET /api/v1/public/openapi.json` (filtered public-only GET routes, no security schemes), `GET /api/v1/public/info`, and `GET /api/v1/public/providers`. The public-agents OFF switch returns `403 public_agents_disabled` on public routes while `/health` and `/robots.txt` stay available; one shared per-client sliding-window rate limit returns `429 public_rate_limited` with `Retry-After`.
- **Operator controls:** `GET/PUT /api/v1/agent/policy`, `GET/POST /api/v1/agent/tokens`, `DELETE /api/v1/agent/tokens/{id}`, and `GET /api/v1/agent/audit`. They require a trusted service token whose principal has `"admin": true` (or the local principal when no service tokens are configured). The controls are API-only on `main`; a dedicated UI panel or CLI is pending.
- **Delegated agent tokens:** `tl_agent_<id>.<secret>` tokens with `read` or `draft` scopes (`draft` additionally grants `plan_write` with the `write:plan` authorization grant). They are off by default and work on `POST /api/v1/agent/mcp`, on `/v1/*`, and on the official-SDK `/mcp` endpoint when enabled. `commit_write` and operator endpoints return `403 human_only_gate` for agent tokens; agent calls are audited.
- **Configuration:** `QUORUMRELAY_PUBLIC_AGENTS_ENABLED`, `QUORUMRELAY_AI_TRAINING_ALLOWED`, `QUORUMRELAY_DELEGATED_AGENTS_ENABLED`, `QUORUMRELAY_AGENT_RATE_LIMIT_PER_MINUTE`, `QUORUMRELAY_AGENT_ACCESS_PATH`, `TOWNLIGHT_PROFILE_ROOT`, and `QUORUMRELAY_TESTING`.

Verify the manifest and regression tests:

```sh
python .forkcommons-standard/tools/forkcommons-agent-check/agent_check.py verify-manifest install-manifest.json
python -X utf8 -m pytest tests/test_agent_ready.py -q
```
