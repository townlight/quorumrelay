# QuorumRelay user manual

Python **0.1.0.dev15**, TypeScript **0.1.0-dev.15**, schema **2.0.0**.

The engine registers 33 providers, 34 baseline formats, 74 additional parsers and 23 native search handlers. All 31 original families have readers. Twelve active families support selected upstream writes, 20 are read-only, and TownCloud remains parked with its existing draft-text adapter. Cablecast and Diligent Community are additional readers. See [delivery scope](DELIVERY-SCOPE.md) for provider-specific limitations, including development-only writes.

TownCloud agenda, minutes and packet downloads now accept the same configured source used for discovery. Use the selected record and its saved listing capture, and explicitly allow any required download origins. Further TownCloud writes stay parked. For an authorized gWorks production draft, plan exactly one title, location or scheduled-time update and verify the returned receipt. Schedule inputs require an explicit UTC offset and whole-minute precision. See the [TownCloud reader guide](TOWNCLOUD-AGENDA.md) and [gWorks production editor guide](GWORKS-EDITOR.md#production-one-unpublished-meeting-title-location-or-schedule).

## 1. Install and verify

Use Python 3.11 or newer. Follow the [published-wheel quickstart](QUICKSTART.md) to verify the download, install in a virtual environment and read one saved meeting. The HTTP and MCP transports use the same wheel with the `[service]` extra.

To verify a configured HTTP deployment, request `GET /v1/info` and check the installed version and result schema against your application's pin. For checkout development, clone the `v0.1.0.dev15` tag and use `python -m pip install -e ".[service]"`.

## 2. Choose a provider and input format

The [provider coverage table](PROVIDER-COVERAGE.md) lists all 33 registered IDs and their read/search/write scope. Cablecast and Diligent Community are additional readers outside the 31-family, 34-format compatibility baseline.

Ask the installed engine for the authoritative provider-specific choices:

~~~python
from quorumrelay import create_engine

engine = create_engine()
manifest = engine.execute("providers", {}).public_dict()
for provider in manifest["data"]["providers"]:
    print(provider["provider"], provider.get("formats", []),
          provider.get("additional_formats", []))
~~~

The fixed compatibility baseline contains 34 provider/input-format pairs. The integrated source registers 74 additional parser hooks beside those baseline pairs. Cablecast contributes two public parser hooks (`cablecast-show-json` and `cablecast-shows-json`); BoardDocs contributes its public listing parser. These are advertised through `additional_formats`. A baseline format keeps its exact historical reader behavior; additive formats replay other captured details or API responses. A saved-capture parser does not by itself imply live discovery. Use the exact <code>input_format</code> returned for the provider. Do not choose a parser by guessing from a filename.

Use <code>capabilities</code> for the provider’s operation-level implementation and acceptance information:

~~~python
result = engine.execute("capabilities", {"provider": "legistar"})
~~~

Read its status fields separately. A documented provider feature, an implemented operation, a fixture-tested parser, a bounded public read and authorized live acceptance are different evidence levels. The inventory and [provider coverage table](PROVIDER-COVERAGE.md) explain current limits.

## 3. Configure a source and caller

A source describes a provider and a durable HTTP(S) citation or route. It is not the consumer’s tenant identifier and must not contain credentials.

~~~python
from quorumrelay import Bounds, OperationContext, Source

source = Source(
    provider="legistar",
    url="https://webapi.legistar.com/v1/example-city/events",
    namespace="//webapi.legistar.com/v1/example-city",
    input_format="legistar-events-json",
)
~~~

Replace the example tenant with a verified source for your organization. Keep the configured namespace equal to the provider-derived namespace. It is the stable identity used for records and source grants. The application’s principal, client and tenant identify the consumer and scope its stored state.

For an in-process integration, create a context with the current user’s established authorization and source restrictions:

~~~python
context = OperationContext(
    principal="meeting-import-worker",
    client_id="your-application",
    tenant="your-configured-organization",
    allowed_operations=frozenset({
        "providers", "capabilities", "identify", "validate_source",
        "discover", "fetch", "normalize", "search", "import_preview",
        "import_bundle", "export", "status", "cancel",
    }),
    allowed_namespaces=frozenset({source.namespace}),
)
~~~

A default context is useful for local read-only SDK use. Production callers should set the real application principal/client/tenant and least-privilege operation and namespace policies. Provider credentials, when needed, belong in the private trusted <code>OperationContext.credentials</code> supplied by the application. Provider credential formats vary; follow the exact provider entry in [the SDK guide](SDK.md) and [native mappings](PROVIDER-NATIVE-MAPPINGS.md). Never put credentials in <code>Source.url</code>, operation JSON, a source option, or a citation.

<code>Source.options</code> contains only configuration recognized by the selected mapping. Tyler calendar requests require an observed tenant-specific API base; the configured API base must match that tenant’s observed client. BoardDocs public discovery requires an explicit <code>boarddocs_committee_id</code> and the exact public <code>/{site}/Board.nsf/Public</code> path; see the [BoardDocs guide](BOARDDOCS-PUBLIC.md). CivicClerk Select public Search uses the configured portal/API tenant and requires an explicit date window; see the [CivicClerk Select guide](CIVICCLERK-SELECT.md). These options are not unrestricted request targets. Set <code>Source.body</code> only where the provider mapping recognizes that body. Unmapped body assignments remain an explicit unknown instead of being guessed from a city or meeting label.

## 4. Read, parse and fetch

### Identify and inspect a source

<code>identify</code> compares a URL or capture pattern with registered source identities. It does not log in or prove access. <code>validate_source</code> checks a configured source using the operation supported for that provider; do not treat it as a universal health check. Use <code>providers</code> and <code>capabilities</code> before choosing a live operation.

~~~python
identified = engine.execute("identify", {"url": source.url}, context=context)
configured = engine.execute("validate_source", {"source": source.public_dict()}, context=context)
~~~

### Discover bounded records

Discovery is a live or explicitly saved source read, depending on the provider adapter. Supply date and volume bounds:

~~~python
result = engine.discover(
    source,
    bounds=Bounds(
        date_from="2026-11-01",
        date_to="2026-11-30",
        max_pages=5,
        max_records=200,
        deadline_seconds=30,
    ),
    context=context,
)
~~~

Dates are inclusive. The connector may support fewer filters than the shared model, may require explicit date or body information, or may report unknown dates. Check <code>status</code>, <code>errors</code>, and <code>coverage</code> before using any records. <code>partial</code> means the result may contain useful records with a known limit; it is not a successful-complete catalog. A provider returning an empty page does not by itself prove that the source has no records.

### Meeting lists and meeting video: CivicWeb and Cablecast

Two additive readers list meetings from public tenant services. Both make only public GET requests, honor the same bounds, return <code>partial</code> with a <code>checkpoint</code> when a bound stops them, and never claim a complete archive.

**CivicWeb (iCompass) meeting list.** Configure the tenant root, <code>https://{tenant}.civicweb.net/</code> (or any tenant URL with <code>input_format="civicweb-meetings-json"</code>), and supply explicit <code>date_from</code> and <code>date_to</code>. A <code>MeetingTypeList.aspx</code> URL without that format keeps the original saved-page route. <code>i.civicweb.net</code> is iCompass's own host, not a tenant, and is not recognized.

~~~python
source = Source("civicweb", "https://cilovelandco.civicweb.net/")
result = engine.execute("discover", {
    "source": source.public_dict(),
    "bounds": {"date_from": "2026-11-01", "date_to": "2026-11-12", "max_pages": 25},
    "record_types": ["meeting", "document"],   # omit "document" to list meetings only
}, context=context)
~~~

Each <code>meeting</code> record carries the provider meeting ID, title, local date and start literal (time zone unknown), the meeting type ID and its name as <code>body</code> (taken from the portal's meeting-type list, else from the title with its date removed, labelled in <code>body_source</code>), the location and the portal page URL. Set <code>source.body</code> to keep one body. Meetings the portal has not published are left out and counted; a cancelled meeting is kept and flagged in <code>source_status.title_marks_cancelled</code>. No published meeting is hidden by a name guess. Meetings whose meeting-type name reads like a calendar or notice (for example "Rolling Calendar", "Public Meetings Notice", or a type containing a word such as notice, report or budget) are returned with <code>likely_not_a_meeting: true</code> and the matched name in <code>likely_not_a_meeting_type</code>, and <code>coverage.flagged_meeting_types</code> lists those types. Add <code>"exclude_likely_non_meetings": true</code> to the discover request to omit the flagged meetings instead; they are then counted in <code>coverage.likely_non_meeting_omitted</code>. The default is off. If the meeting-type page cannot be read, no meeting is flagged and coverage says so.

With <code>"document"</code> in <code>record_types</code>, each returned meeting's document list is read (one request each, counted in <code>max_pages</code>; <code>max_records</code> also bounds documents, with a checkpoint inside a document list when necessary. Resumption rejects changed list bytes). A <code>document</code> record has its parent meeting identity, kind (<code>agenda</code>, <code>agenda_packet</code>, <code>minutes</code>, <code>minutes_adopted</code> or <code>document</code>), format and a link in the portal's <code>/document/{id}/{name}.html</code> or <code>.pdf</code> shape. A document the portal marks not public is listed with no link. Nothing is downloaded, and document text is not extracted. One meeting's documents can also be read with <code>engine.fetch_related(source, "18421", "document")</code>.

**Cablecast meeting video.** Configure <code>https://{host}/</code> for a <code>*.cablecast.tv</code> host. Dates are optional but bound the read.

~~~python
source = Source("cablecast", "https://reflect-cityofloveland-co.cablecast.tv/")
shows = engine.discover(source, bounds=Bounds(date_from="2026-11-01", date_to="2026-11-12"))
detail = engine.fetch_record(source, "750")   # a show ID
~~~

Discovery reads the public shows list. A show without a video is left out and counted. The meeting day is the day the title names ("November 4, 2026", "Nov 10 2026", "11-10-2026"), else the show's event date; <code>date_source</code> says which. Cablecast keeps a show per airing, so one meeting can appear twice: when copies share a title and day, the reader keeps the copy whose video has a caption playlist (it reads each copy's video record and <code>vod.m3u8</code>, counted in <code>max_pages</code>), lists the other show IDs in <code>duplicate_show_ids</code>, and states how it chose in <code>copy_selection</code>. If the page budget ends first, the first-listed copy is kept and marked <code>first_listed_unprobed</code>. A discovery <code>record_types</code> filter returns meeting records only when requested; a request for only other types returns <code>unsupported</code> without network access. Mixed requests identify unavailable types in coverage. The list's own <code>hasCaptions</code> flag is kept as supplied but is not used; copies of one meeting disagree.

A show record's <code>recordings</code> entry links the watch page (<code>/internetchannel/show/{id}</code>); <code>fetch_record</code> adds the video file URL, the HLS playlist URL and length, and a <code>captions</code> entry naming the caption playlist (<code>captions.en.m3u8</code>) with its language and segment count. QuorumRelay returns these as records and links only. It does not download or cut audio or video, does not read the WebVTT caption segments, and does not transcribe. <code>fetch_captions</code>, attachment downloads and native search are reported <code>unsupported</code>.

### Normalize a saved capture

Normalization parses the exact bytes supplied by your application and does not persist them or contact the provider.

~~~python
from pathlib import Path

capture_bytes = Path("captures/legistar-events.json").read_bytes()
preview = engine.normalize(
    source,
    capture_bytes,
    input_format="legistar-events-json",
    bounds=Bounds(max_records=250),
    context=context,
)
~~~

Or call the common operation explicitly:

~~~python
preview = engine.execute(
    "normalize",
    {
        "source": source.public_dict(),
        "input_format": "legistar-events-json",
        "bounds": {"max_records": 250},
    },
    content=capture_bytes,
    context=context,
)
~~~

The returned data is a <code>CaptureBundle</code> containing source identity, normalized records, compatibility projection, raw capture metadata and coverage. Original capture bytes and unknown provider values are retained. The normalized fields are a convenient shared view, not a replacement for the source record.

### Fetch one known record or a supplied attachment

Use a detail request only when the provider has a documented/evidenced detail adapter:

~~~python
detail = engine.fetch_record(
    source, "7011",
    bounds=Bounds(deadline_seconds=20),
    context=context,
)
~~~

To retrieve a document already linked from a captured record, select its captured index. This operation does not accept an arbitrary caller URL:

~~~python
record = result.data["records"][0]
document = engine.fetch_attachment(
    source, record, index=0, kind="documents",
    capture=capture_bytes,
    bounds=Bounds(transfer_bytes=50 * 1024 * 1024),
    context=context,
)
~~~

If the bundle is stored, the helper can resolve the stored capture instead of receiving <code>capture</code>. Keep durable citation URLs separately from short-lived signed download URLs. Check the attachment result for availability, hash, byte length, content type and errors. The shared download path checks cancellation and its total deadline through hashing and encoding the returned bytes. An interrupted or expired result retains the source record without reporting a completed attachment; checks are cooperative after synchronous work returns.

A captured media player URL may return a player page instead of media. Where a provider captured a direct <code>video_url</code>, <code>audio_url</code> or <code>playback_url</code>, select that existing field with <code>kind="recordings"</code> and <code>url_field="video_url"</code> (or the verified field). QuorumRelay does not let the caller substitute a URL. An HLS fetch returns the manifest, not all segments; it is not proof that a recording is playable.

## 5. Import, persist, search and export

### Preview before persistence

Use <code>import_preview</code> to see which records would be new, unchanged or changed in the current QuorumRelay store. Preview does not write state.

~~~python
preview_import = engine.execute(
    "import_preview",
    {"result": result.public_dict()},
    context=context,
)
~~~

To persist explicitly, configure storage and pass <code>persist: true</code>:

~~~python
from quorumrelay.storage import SQLiteStorage

engine = create_engine(storage=SQLiteStorage("state/quorumrelay.sqlite3"))
saved = engine.execute(
    "import_bundle",
    {"result": result.public_dict(), "persist": True},
    context=context,
)
~~~

The import uses scoped atomic storage and reports conflicts rather than blindly replacing newer values. QuorumRelay storage is not your application’s canonical meeting database. Your application still owns destination record IDs, duplicate resolution, source transition decisions and user review. Do not infer that a source transition is safe from matching hostnames or similar IDs.

### Search stored captures or a provider

By default, <code>search</code> searches records in the configured QuorumRelay store. It matches normalized metadata and explicitly supplied text; it does not add OCR, transcription or missing provider text.

~~~python
from quorumrelay import Query

hits = engine.search(
    Query(terms=("budget",), phrases=("public comment",), limit=50),
    context=context,
)
~~~

A provider-specific native search is opt-in:

~~~python
native = engine.execute(
    "search",
    {
        "native": True,
        "source": source.public_dict(),
        "query": {"terms": ["Council"], "limit": 20},
        "bounds": {"date_from": "2026-11-01", "date_to": "2026-11-30",
                   "max_pages": 2, "max_records": 100},
    },
    context=context,
)
~~~

Only use this when <code>capabilities</code> says that provider has an implemented native search. Provider search typically selects candidate records; QuorumRelay then applies exact local matching to fields that were actually supplied. Check the response’s <code>coverage</code> for searched fields, candidate limits, omitted rows and checkpoint information. A native result is not a promise of full-text or catalog coverage.

### Discover a configured Municode public listing

For `municode-meetings`, supply the URL of a public HTML meeting listing. Discovery reads that configured page, applies inclusive date bounds locally and returns a partial result with path-derived meeting IDs and the original page capture. The result does not claim a complete archive; the separate authenticated Essential collection response and pagination remain unverified.

For the distinct `meetings.municode.com/PublishPage` layout, choose the explicit `municode-publishpage-html` format and a complete selected-page URL. It preserves public `cc/me` selectors and declared page controls, reads one page and reports partial coverage. `fetch_record` can revalidate membership in that selected listing and retrieve its supplied public HTML agenda or packet with section/item text and attachment locators. See [PublishPage instructions](MUNICODE-PUBLISHPAGE.md); this does not establish authenticated API identity or pagination.

### Export portable records

The neutral <code>export</code> operation emits JSON, JSONL or ZIP bundles. CSV and iCalendar are explicit projections and can lose unsupported meeting fields; the result reports losses. Export does not contact a vendor or mutate records.

iCalendar marks an event cancelled only for the explicit source status `CANCELLED`
or a boolean `canceled: true`. Untyped strings and numbers do not establish
cancellation. Other source status fields, including adjournment, remain listed
as omitted from the projection and are retained in neutral bundles.
The start uses `scheduled_start` when supplied, otherwise `meeting_date`; the
unused date field remains reported as omitted.

Use <code>csv-items</code> for both items nested in meeting records and standalone
<code>agenda_item</code> records. Standalone rows retain the native item identifier,
available normalized title/department and source URL. Their meeting key comes
only from an explicit meeting identity in the record's parent or relationships.
Missing, invalid or conflicting meeting identities leave that key empty and add
a warning to the projection-loss ledger; names, dates and item order never supply
a guessed join. JSON/JSONL/ZIP and CSV/iCalendar exports honor cancellation and
the total deadline through serialization, inline encoding and streamed artifact saving. Checks run when synchronous
work returns; an expired result is not reported as a completed download.

~~~python
exported = engine.execute(
    "export",
    {"bundle": saved.data["bundle"], "format": "zip", "stream": True},
    context=context,
)
~~~

Large streamed exports return a scoped artifact ID. Use the HTTP file endpoint, the MCP resource flow, or the SDK artifact helper for the selected interface. Do not persist a local artifact path or assume an artifact ID can be used by another caller. Provider-specific file preparation is a separate opt-in operation documented by that provider; it is not a vendor upload.

## 6. Write workflow

Writes are separate from read, import, search and export. The default engine registers evidenced native adapters but supplies no credentials or grants. Write access requires a supported mapping, trusted source/credential policy, durable atomic storage, the <code>write:plan</code> and <code>write:commit</code> grants, and approval of one exact plan.

1. Ask <code>plan_write</code> to validate the proposed provider-native change.
2. Review every planned entity, source namespace, field, parent/resource ID, file hash, expected state and mock/live transport marker.
3. Approve the exact returned <code>plan_id</code> and <code>plan_hash</code> through your application’s authorization flow.
4. Call <code>commit_write</code> with only that plan ID and hash.
5. Read <code>receipt</code> for the durable outcome. If the response was lost or the receipt is uncertain, reconcile that receipt before deciding whether to retry.

~~~python
from quorumrelay import OperationContext, create_engine
from quorumrelay.storage import SQLiteStorage

# Load this from protected operator configuration; its shape is provider-specific.
write_context = OperationContext(
    principal="authorized-write-worker",
    client_id="your-application",
    tenant="authorized-test-organization",
    authorization=frozenset({"write:plan", "write:commit"}),
    allowed_operations=frozenset({"plan_write", "commit_write", "receipt"}),
    allowed_namespaces=frozenset({source.namespace}),
    credentials=trusted_provider_credentials,
)
write_engine = create_engine(storage=SQLiteStorage("state/quorumrelay-writes.sqlite3"))
planned = write_engine.plan_write(
    source,
    {
        "changes": [{
            "key": "meeting-2026-11-11",
            "entity": "event",
            "operation": "create",
            "fields": {"EventDate": "2026-11-11T00:00:00", "EventBodyId": 4},
        }],
    },
    context=write_context,
)
# Review planned.data["plan"] before obtaining the application's exact approval.
approval = {key: planned.data[key] for key in ("plan_id", "plan_hash")}
committed = write_engine.commit_write(approval, context=write_context)
receipt = write_engine.receipt({"plan_id": approval["plan_id"]}, context=write_context)
~~~

The native fields are provider-specific. A neutral meeting record is not automatically a writable vendor request. Unknown fields, unsupported entities, deletion, arbitrary URLs and generic administration are rejected. An ambiguous create is not blindly repeated: the write coordinator persists intent and reconciles against readback. Completed siblings remain visible in a partial batch; no automatic remote rollback occurs.

Live provider writes for this candidate are **NOT_RUN**. Vendor-documented synthetic execution/readback/receipts are the accepted verification basis for the provider operations and fields they actually cover; live checks are optional supporting evidence. A synthetic receipt does not mean a real tenant was changed. Do not use a public city’s production data as a test environment. Real writes still require the application's trusted credentials, current grants and exact-plan approval. See [the write contract](WRITE-CONTRACT.md) for mapped operations, field limits and source-versus-frozen-artifact evidence.

## 7. Run the CLI or service

### CLI

The console command accepts a single JSON request from stdin or <code>--request</code>. Add <code>--jsonl</code> for one request per nonblank line. <code>--content</code> supplies saved source bytes; <code>--file-root</code> confines local input paths. Stdout contains JSON result envelopes; diagnostics go to stderr.

~~~powershell
$Request = @{
  source = @{
    provider = "legistar"
    url = "https://webapi.legistar.com/v1/example-city/events"
    namespace = "//webapi.legistar.com/v1/example-city"
  }
  bounds = @{ date_from = "2026-11-01"; date_to = "2026-11-30"; max_pages = 3 }
} | ConvertTo-Json -Depth 12

$Request | quorumrelay discover --database C:\app\state\connectors.sqlite
~~~

For file output, use <code>--output</code> only with one <code>export</code> request. The file is created exclusively; an existing file is not overwritten. <code>--write-file CHANGE PART PATH</code> supplies one declared metadata-only write-plan file part. <code>--export-file INDEX PATH</code> supplies a declared export file. Both require the selected local file to remain under <code>--file-root</code> if that option is set.

Exit codes are 0 for completed, 2 partial, 3 cancelled, 4 failed, 5 unsupported and 64 invalid request/configuration. For JSONL, the CLI returns the highest observed code and retains every result.

### REST/HTTP

Install the <code>service</code> extra and run the process under your service manager:

~~~powershell
quorumrelay serve --config C:\app\connector-service.json --database C:\app\state\connectors.sqlite
~~~

The default listener is <code>127.0.0.1:8765</code>.
A minimal token-protected, loopback-only read policy is shown below. Store a generated token in an operator-controlled secret store and render the configuration with restrictive file permissions. This example has no upstream credentials and grants no provider writes.

~~~json
{
  "service": {
    "host": "127.0.0.1",
    "port": 8765,
    "tokens": {
      "replace-with-a-random-secret-at-least-16-characters": {
        "principal": "meeting-reader",
        "client_id": "your-application",
        "tenant": "your-organization",
        "operations": ["providers", "capabilities", "discover", "fetch", "normalize", "search", "import_preview", "import_bundle", "export", "receipt", "status", "cancel"],
        "allowed_namespaces": ["//webapi.legistar.com/v1/example-city"]
      }
    }
  }
}
~~~

For an account API, configure provider-specific credentials only in trusted private process configuration and bind them to the exact origin, tenant and namespace required by that adapter. The source namespace is still separate from the consumer tenant. `examples/service.mock.json` uses synthetic values and is not deployment configuration.

Check <code>GET /v1/info</code> and <code>GET /openapi.json</code>. Submit a shared engine request as JSON:

~~~powershell
$Source = @{ provider = "legistar"; url = "https://webapi.legistar.com/v1/olympia/Events"; input_format = "legistar-events-json" }
$Headers = @{ Authorization = "Bearer $env:QUORUMRELAY_TOKEN" }
$Body = @{ source = $Source; bounds = @{ max_pages = 2; max_records = 50 } } | ConvertTo-Json -Depth 12
Invoke-RestMethod -Method Post -Uri "$env:QUORUMRELAY_URL/v1/operations/discover" -Headers $Headers -ContentType "application/json" -Body $Body
~~~

The token shown here must come from your trusted deployment configuration. Do not place it in a saved request or log it. The service returns the same complete result envelope used by the SDK. Long operations may use <code>POST /v1/jobs/{operation}</code>; poll with the shared <code>status</code> operation and request cooperative cancellation with <code>cancel</code>.

File upload uses <code>POST /v1/files</code> and returns an opaque caller-scoped handle, not a path. Retrieve it through <code>GET /v1/files/{handle}</code>. Use file handles for large imports/exports instead of embedding large base64 content in JSON. A handle is not a credential and is not portable across caller scopes.

### MCP

Run local MCP stdio with <code>quorumrelay mcp</code>. An operator-owned client can also use Streamable HTTP at <code>/mcp</code> when the service is explicitly configured for MCP. Both use the same engine operations and result envelope. For supported protocol versions, resource delivery, authentication and cancellation behavior, see [the MCP reference](MCP.md). The service does not issue OAuth tokens or expose provider credentials to model tool arguments. On unreleased `main`, the service also exposes an operator-controlled JSON-RPC 2.0 agent MCP endpoint at <code>/api/v1/agent/mcp</code> that requires a scoped delegated agent token (off by default).

## 8. Bounds, privacy and operational ownership

Default shared bounds are 1,000 records, 25 pages, 16 MiB parser input, 200 MiB transfer, and a 45-second engine deadline. Providers or service configuration may impose lower limits. HTTP/CLI JSON framing defaults to 24 MiB; the default HTTP operation timeout is 60 seconds. The parser limit and file-transfer limit are separate. Large downloadable bytes do not imply a large parser input can be processed.

The service requires explicit configuration before binding beyond loopback: enable network access, configure authenticated tokens and a non-wildcard Host allowlist, and set allowed origins for your deployment. Put it behind an operator-managed HTTPS reverse proxy. MCP network use with service tokens also needs the configured public resource URL, issuer URL and a verifier suitable for the deployment. Follow [the interface security notes](INTERFACES.md) and [MCP reference](MCP.md).

Use a private database path and restrict its filesystem permissions. SQLite uses WAL and full synchronous commits; the consumer owns backup, retention, restore testing, service lifecycle and file storage. Storage keys are scoped by principal, client and consumer tenant. Keep those three values stable while using existing records, checkpoints and write receipts. A new identity scope cannot see the old scope’s state.

Provider responses and document text are untrusted input. Preserve original captures and their hashes, validate dates/source identities, and apply your own editorial or records-management review. The engine does not publish articles, send notices, host an application’s canonical meeting records, or decide that an imported change is editorially approved.

## 9. Bounds, continuation and failure recovery

Always read all of <code>OperationResult</code>: <code>status</code>, <code>data</code>, <code>errors</code>, <code>coverage</code> and <code>operation_id</code>. The status values are:

| Status | Meaning |
|---|---|
| <code>completed</code> | The requested bounded operation completed. It does not promise an entire provider archive. |
| <code>partial</code> | Some data may be usable; inspect errors, truncation, unknown fields and scope. |
| <code>cancelled</code> | Cooperative cancellation stopped future work; prior completed work or receipts remain. |
| <code>failed</code> | The operation could not complete under the given request or policy. |
| <code>unsupported</code> | No evidenced operation is registered for that request. This is not an empty result. |

A continuation token is opaque state. Supply the exact returned checkpoint under <code>bounds.checkpoint</code> only with the same source, query, caller scope, date/body/type filters and current grants. Some adapters keep private cursor state in the current process, so a service restart or expiry may require restarting the bounded read. Do not edit a checkpoint, convert it into a URL or reuse it across callers. If the current page changes, restart according to that adapter’s coverage information.

| Symptom | What to check |
|---|---|
| <code>unsupported</code> or <code>operation_unavailable</code> | Check the canonical provider ID, operation and exact saved format in <code>providers</code>/<code>capabilities</code>. Lack of implementation is not proof the vendor lacks that feature. |
| <code>partial</code>, no error | Read coverage for page/record limits, unknown date/body, provider candidate limits, unavailable text and catalog scope. Do not report it as complete. |
| <code>invalid_capture</code> | Confirm the raw bytes, provider and exact <code>input_format</code>; stay within parser limit. |
| <code>permission_denied</code> | Confirm the authenticated principal’s operation and namespace grants. Caller identity, credentials and grants cannot be supplied in request JSON. |
| Provider 401/403 or missing account records | Check provider-specific credential binding, tenant/origin/namespace and upstream account permission in trusted configuration. Do not retry by changing source origins without evidence. |
| Expired/unavailable checkpoint | Restart the read with the same configured source and current filters. Use the returned partial coverage to decide whether another bounded read is appropriate. |
| File handle missing or rejected | Confirm the same authenticated principal/client/tenant, file purpose, expiry and hash/length. A handle is scoped and temporary. |
| Write response timeout or uncertain receipt | Read the existing <code>receipt</code> for the exact plan. Do not issue a new create until reconciliation determines the prior effect. |

## 10. Agent-Ready access

Unreleased `main` implements the ForkCommons Agent-Ready Standard v1.0 (Level 3) for the standalone service; the published `0.1.0.dev15` preview predates the Agent-Ready files. The repository ships [install-manifest.json](../install-manifest.json), [docs/AGENT-API.md](AGENT-API.md), and [docs/llms.txt](llms.txt).

**For operators.** Public agent access is on by default for read-only discovery and public read routes, while AI model training crawlers and delegated agent tokens are off by default. Operators can turn public access off, allow or deny AI training, enable delegated agent tokens, and set a per-client public rate limit through the API-only controls at <code>/api/v1/agent/policy</code>, <code>/api/v1/agent/tokens</code>, and <code>/api/v1/agent/audit</code>. A dedicated Agent Access screen or CLI is pending; these controls require a trusted service token whose configured principal has <code>"admin": true</code>. Public discovery is <code>/robots.txt</code>, <code>/llms.txt</code>, and the filtered public-only <code>/api/v1/public/openapi.json</code>; public read routes are <code>/api/v1/public/info</code> and <code>/api/v1/public/providers</code>. <code>/health</code> and <code>/robots.txt</code> stay available when public agent access is off.

**For integrators.** Delegated agent tokens use the format <code>tl_agent_&lt;id&gt;.&lt;secret&gt;</code> and carry the <code>read</code> scope only (all read operations except <code>import_bundle</code>; <code>draft</code> is rejected with <code>422</code>, and <code>plan_write</code> is not granted to delegated agent tokens). No delegated token can call <code>commit_write</code>: that operation, operator endpoints, and other human-only gates return <code>human_only_gate</code>. Agent tokens work on <code>/api/v1/agent/mcp</code>, on <code>/v1/*</code>, and on the official-SDK <code>/mcp</code> endpoint when enabled. Every agent call is recorded in the bounded audit trail. State lives in a JSON sidecar at <code>QUORUMRELAY_AGENT_ACCESS_PATH</code>, <code>TOWNLIGHT_PROFILE_ROOT/agent-access/quorumrelay.json</code>, or the platform default; environment variables use the <code>QUORUMRELAY_</code> prefix.

**Architecture.** The diagram below shows the public discovery path, the operator control surface, and the delegated agent paths into the shared engine.

~~~mermaid
flowchart LR
  Public["Public discovery and read routes"] --> Policy["Public policy and rate limit"]
  Policy --> Engine["Shared engine operations"]
  Operator["Admin service token"] --> Controls["Policy, tokens, audit API"]
  Controls --> Store["AgentAccessStore sidecar"]
  Agent["Scoped tl_agent_ token"] --> AgentMCP["/api/v1/agent/mcp"]
  Agent --> V1["/v1/* and /mcp"]
  AgentMCP --> Gate["Human-only gate on commit_write"]
  V1 --> Gate
  AgentMCP --> Engine
  V1 --> Engine
  AgentMCP --> Store
  V1 --> Store
~~~

See [the Agent API guide](AGENT-API.md) for exact endpoints, environment variables, examples, and verification commands.

## 11. Related references

- [Agent API guide](AGENT-API.md)
- [Python SDK and provider examples](SDK.md)
- [External interfaces, CLI and service security](INTERFACES.md)
- [Engine/schema contract](ENGINE-CONTRACT.md)
- [Write contract and exact native mappings](WRITE-CONTRACT.md)
- [MCP protocol notes](MCP.md)
- [Provider implementation and acceptance coverage](ENGINE-COVERAGE.md)
- [Provider-native endpoint and field evidence](PROVIDER-NATIVE-MAPPINGS.md)
- [Capability research inventory](capabilities/README.md)
- [Operation requests and responses](OPERATION-REQUESTS.md)
- [Independent synthetic examples](../examples/README.md)
