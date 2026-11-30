# CRM integration

The Verification Copilot runs as a separate AI service next to the company's CRM. It talks to the CRM over **HTTP
only**: the CRM sends webhooks in, and the Copilot calls the CRM's REST API out. It never writes to the CRM's
database, never sends email and never marks a degree verified. It posts **notes** (what it understood, and the rule
that fired) and **suggestions** (a kind, the rule, a draft). Staff approve, edit or reject them in the CRM, and the
CRM tells the Copilot what they decided.

The contract is [`integrations/crm/CONTRACT.md`](../integrations/crm/CONTRACT.md). Field and endpoint names live in
[`integrations/crm/mapping.yaml`](../integrations/crm/mapping.yaml): another CRM needs another mapping file, not new
code. A mock CRM (ASP.NET Core + EF Core on SQL Server) that implements the contract is in
`integrations/crm/dotnet-crm/`.

## Architecture

```mermaid
sequenceDiagram
    autonumber
    participant Staff as CRM staff (CRM UI)
    participant CRM as CRM (ASP.NET, any database)
    participant Hook as Copilot webhook<br/>/v1/integrations/crm/events
    participant Q as crm_events table + worker
    participant AI as Copilot pipeline<br/>match → read → policy → draft<br/>extract → checks
    participant LLM as Models (reader, vision)

    CRM->>Hook: POST email.received / document.uploaded<br/>X-Signature: sha256=HMAC(body), X-Event-Id
    Hook->>Hook: verify HMAC (constant time), replay window, event_id seen?
    Hook->>Q: store the event (status queued)
    Hook-->>CRM: 202 {accepted, job_id} (a duplicate: 200, no-op)
    Q->>CRM: GET /api/cases/{id}, GET /api/cases?search=…, GET /api/institutions/{id}
    Q->>CRM: GET {download_url} (documents; CRM host only)
    Q->>AI: the existing pipeline, unchanged
    AI->>LLM: one forced tool call (email) or one vision call (document)
    Q->>CRM: POST /api/cases/{id}/notes {author, body, kind: ai_analysis}
    Q->>CRM: POST /api/cases/{id}/suggestions {suggestion_id, kind, rule, draft, status: pending}
    Staff->>CRM: approve / edit / reject the suggestion (and send the email from the CRM)
    CRM->>Hook: POST /v1/integrations/crm/suggestions/{id}/decision (signed)
    Hook->>AI: record the decision on the case timeline (nothing is sent)
```

The company's own agent framework reaches the same capabilities without the webhooks:

```mermaid
flowchart LR
    AF[Company agent framework<br/>.NET] -- MCP tools --> MCP[/mcp: find_case, read_reply,<br/>propose_followup, …/]
    AF -- A2A JSON-RPC --> A2A[/a2a/intake, /a2a/checker,<br/>/a2a/outreach/]
    AF -- typed client from /openapi.json<br/>NSwag or Kiota --> REST[/v1/... REST/]
    MCP & A2A & REST --> CORE[Copilot core: same rules,<br/>same human-in-the-loop]
```

### Modules (`src/eduverify/crm/`)

| module | does |
|---|---|
| `mapping.py` | loads and validates `mapping.yaml` (Pydantic), reads and writes dotted JSON paths |
| `client.py` | `CrmClient` (httpx.AsyncClient): timeouts, retries with backoff on 429/5xx/network errors, Retry-After, downloads only from the CRM's own host; its only writes are `post_note` and `post_suggestion` |
| `source.py` | `CaseSource`: `LocalCaseSource` (default, the Copilot's own tables), `HttpCrmCaseSource` (the CRM's REST API), `SqlCaseSource` (read-only views, optional); `mirror()` copies the source's candidates into the Copilot's tables so matching, policy, drafts and the timeline run unchanged |
| `processor.py` | email.received → candidates → `service.ingest` → note + suggestion; document.uploaded → download → `documents.intake` (extractor + checks) → note + suggestion `consistent_with_case` / `needs_a_person` |
| `worker.py` | asyncio queue backed by the `crm_events` table, retries, `python -m eduverify.crm.worker --drain` |
| `routes.py` | the three endpoints below |

Endpoints: `POST /v1/integrations/crm/events`, `POST /v1/integrations/crm/suggestions/{id}/decision`,
`GET /v1/integrations/crm/health`.

`CASE_SOURCE=local|http|sql` picks where cases come from (default `local`, the existing behaviour). With `http` or
`sql`, matching only looks at the cases the source's search returned for the email (references first, then
certificate-number-like tokens, then name-like phrases, plus the case the CRM already filed it on). The AI logic
itself does not change: the same reader, the same policy table, the same drafts.

## Why HTTP first

- **Database-agnostic.** The CRM may run SQL Server, PostgreSQL or anything else; the Copilot never needs to know.
- **No CRM code changes beyond two webhook calls and a suggestions list.** The CRM keeps its own business rules, its
  own audit and its own UI.
- **Least privilege.** The Copilot's API key can do six things: read a case, search cases, read an institution,
  download a document, add a note, add a suggestion. It cannot send, delete or change a case.
- **Easy to secure and monitor.** Every call is an HTTP request with a status code, a latency and an id: it shows up
  in the API gateway, the WAF and the logs the company already has.
- **Replaceable on both sides.** Either side can be upgraded or moved without the other noticing, as long as the
  contract holds.

## The optional SQL read-only adapter

For a CRM without an API, `CASE_SOURCE=sql` reads cases through two **views** the CRM's DBA creates (names and
columns in `mapping.yaml` → `sql`), with a **read-only login** that may `SELECT` those two views and nothing else.
The adapter only issues `SELECT … WHERE … ` through SQLAlchemy Core (identifiers from the mapping are validated;
values are bound parameters), uses read-only transactions on PostgreSQL and rolls back after each read. Notes and
suggestions still go back over HTTP: the adapter never writes.

| database | URL (`CRM_SQL_URL`) | status here |
|---|---|---|
| SQL Server (expected target) | `mssql+aioodbc://copilot_ro:<pw>@crm-sql.internal:1433/CrmDb?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes&ApplicationIntent=ReadOnly` | tested against SQL Server 2022 in a container (`TEST_MSSQL_URL`): views + a read-only login; SELECT on the base table and INSERT are refused |
| PostgreSQL | `postgresql+asyncpg://copilot_ro:<pw>@host/crm` | tested (`TEST_DATABASE_URL`) |
| SQLite | `sqlite+aiosqlite:///path/crm.db` | tested |

SQL Server needs `uv sync --extra mssql` (aioodbc + pyodbc) and **Microsoft ODBC Driver 18** on the host
(`ACCEPT_EULA=Y apt-get install msodbcsql18`). `pyodbc` with the sync `mssql+pyodbc` dialect also works with
SQLAlchemy, but the adapter is async, so use `mssql+aioodbc`. Keep `Encrypt=yes`; use
`TrustServerCertificate=yes` only against a dev container.

## If your CRM uses EF Core + SQL Server

**Preferred: the two webhooks and six endpoints.** In the CRM:

1. Raise the two events where the data is saved: in a domain event handler or an EF Core `SaveChanges` interceptor
   (`SaveChangesInterceptor.SavedChangesAsync`) that sees a new `CaseEmail` (inbound) or `CaseDocument`. Write the
   event to an **outbox table in the same transaction**, and let a background service POST it, signed, with retries
   (the mock does exactly this: `Webhooks/CopilotOutbox.cs`, `CopilotDispatcher.cs`, `AddStandardResilienceHandler`).
2. Expose the six endpoints of CONTRACT.md section 2 as minimal-API routes behind an API-key or OAuth filter, or map
   the existing ones in `mapping.yaml`.
3. Show the `Suggestion` rows on the case page with Approve / Edit / Reject, and POST the decision to the Copilot.

**Optional: read-only SQL views.** If the endpoints cannot be added yet:

```sql
CREATE VIEW dbo.v_copilot_cases AS
  SELECT c.Id AS case_id, c.Id AS reference, c.HolderNameEn AS applicant_name_en, c.HolderNameAr AS applicant_name_ar,
         c.InstitutionId AS institution_id, c.Degree AS degree, c.Major AS major,
         c.GraduationYear AS graduation_year, c.CertificateNumber AS certificate_number
  FROM dbo.Cases c;
CREATE VIEW dbo.v_copilot_institutions AS
  SELECT Id AS institution_id, NameEn AS name_en, NameAr AS name_ar, Country AS country,
         VerificationEmail AS verification_email, AltContactEmail AS alt_contact_email,
         TypicalResponseDays AS typical_response_days, Accredited AS accredited
  FROM dbo.Institutions;
CREATE LOGIN copilot_ro WITH PASSWORD = '<from the secrets manager>';
CREATE USER copilot_ro FOR LOGIN copilot_ro;
GRANT SELECT ON dbo.v_copilot_cases TO copilot_ro;
GRANT SELECT ON dbo.v_copilot_institutions TO copilot_ro;   -- nothing else: no table, no write
```

The views expose only what verification needs (no internal notes, no unrelated personal data). Create them with an
EF Core migration (`migrationBuilder.Sql(...)`) so they move with the schema.

## Security

- **Signed webhooks.** `X-Signature: sha256=<hex HMAC-SHA256 of the raw body>` with a shared secret, compared in
  constant time over the exact bytes received. A wrong, missing or tampered signature is `401`. If the CRM also sends
  `X-Timestamp` (unix seconds or ISO), it must be within `replay_window_s` (default 300 s). `X-Event-Id` must match
  the body. Staff decisions are signed the same way.
- **Idempotency.** `event_id` is the primary key of `crm_events`: a repeated delivery answers `200 {duplicate: true}`
  and does nothing. Suggestion ids are derived from the event id, so a retried POST is the same suggestion (the mock
  CRM keeps one row per `suggestion_id`).
- **Secrets.** `CRM_API_KEY` (or a bearer token), `CRM_WEBHOOK_SECRET` and `CRM_SQL_URL` come from the environment,
  injected from a secrets manager (AWS Secrets Manager / Azure Key Vault); never in `mapping.yaml` or git. Rotate the
  webhook secret by accepting two for a short overlap if needed.
- **TLS** on both directions in production (`https://` base URL; the webhook endpoint behind the company's gateway).
- **No arbitrary fetches.** `download_url` must be on the CRM's own host (`crm.download_hosts`); anything else is
  refused before any request (no SSRF through a webhook).
- **PII minimisation.** The Copilot reads the case fields it needs and the one email or document of the event; the
  views and the mapping define exactly which fields. Notes carry the analysis, not copies of documents.
- **UAE data residency.** Run the Copilot, its database and document storage in a UAE region (e.g. AWS me-central-1,
  Azure UAE North), and choose a model endpoint that keeps data in-region or on-premises; the model sees one email
  or one document image per call, as untrusted data.

## Operations

- **Retries.** Out: 429/5xx/network errors retried with backoff 0.5 s, 1 s, 2 s (Retry-After wins, capped at 10 s);
  4xx not retried. In the worker: a failed event is retried after 2 s, 10 s, 60 s, 300 s; after 5 attempts it is
  `dead`. Progress is stored per step (`ingested`, `note_posted`, `suggestion_posted`), so a retry after an outage
  reads the email once and posts each item once.
- **Backlog.** Every event is stored before the `202`, so a restart loses nothing; on start the worker picks up
  queued, failed and interrupted events. `python -m eduverify.crm.worker --drain [--include-dead]` processes the
  backlog once from the command line.
- **Health.** `GET /v1/integrations/crm/health`: CRM reachability and latency, case source, queue depth, events by
  status, the last processed event, failures with the last error, whether the webhook secret is set. A bad
  `mapping.yaml` does not stop the API; the health endpoint names the problem.
- **Config.** `CASE_SOURCE`, `CRM_MAPPING` (path, default `integrations/crm/mapping.yaml`), `CRM_BASE_URL`,
  `CRM_API_KEY`, `CRM_WEBHOOK_SECRET`, `CRM_SQL_URL`.

## 5 steps to connect your CRM

1. **Send two webhooks** (`email.received`, `document.uploaded`) to `POST /v1/integrations/crm/events`, signed with
   HMAC-SHA256 of the body, from an outbox with retries.
2. **Expose six endpoints** (case, search, institution, document content, add note, add suggestion), or map the ones
   you already have in a copy of `mapping.yaml` (`CRM_MAPPING=…`).
3. **Store the shared secret and the API key** in your secrets manager, inject them as `CRM_WEBHOOK_SECRET` and
   `CRM_API_KEY` on both sides.
4. **Show suggestions in the CRM UI** on the case page: kind, rule, draft, status `pending`.
5. **Approve there.** Staff approve, edit or reject in the CRM, send the email from the CRM, and the CRM POSTs the
   decision to `/v1/integrations/crm/suggestions/{id}/decision`.

## Tests

`tests/test_crm.py` (no network; the CRM is `tests/fake_crm.py`, an httpx.MockTransport implementing the contract):
signatures (valid / wrong / missing / tampered / replayed), idempotency, the email flow with the mapped fields, a
custom mapping (renamed fields, bearer auth, wrapped lists, renamed kinds), the document flow, the SSRF guard,
retries on 503, an outage followed by a drain without double posting, mapping validation errors, the decision
endpoint, health, `SqlCaseSource` on SQLite and PostgreSQL (and SQL Server with `TEST_MSSQL_URL`), and that the
Copilot only ever calls GET and the two POSTs: nothing named send, no mail library.

## End-to-end smoke (2026-11-30)

The .NET mock CRM (`integrations/crm/dotnet-crm/CrmMock`, EF Core on **SQL Server 2022** in a container, its own
database) and the Copilot (`CASE_SOURCE=http`, real models through OpenRouter: reader `nvidia/nemotron-3.5-super-vl`,
vision `qwen/qwen3.7-flash`), each in its own process on this machine. Five university replies and two documents
were added **through the CRM's own API** (`POST /api/cases/{id}/emails`, `POST /api/cases/{id}/documents`), the same
calls its staff page makes; the CRM signed and sent the webhooks itself.

| event (in the CRM) | case | Copilot's result, posted back as note + suggestion | webhook → suggestion |
|---|---|---|---|
| reply REP-0002, confirmation (EN) | EV-2026-0032 | confirmed → `ready_for_signoff` (domain on file) | 2.2 s |
| reply REP-0078, confirmation (AR) | EV-2026-0047 | confirmed → `ready_for_signoff` | 1.3 s |
| reply REP-0116, fee asked (AR) | EV-2026-0012 | fee_required → `approve_fee_payment` | 1.5 s |
| reply REP-0031, documents asked (AR) | EV-2026-0045 | needs_info → `send_requested_documents` + Arabic draft | 1.5 s |
| reply REP-0017, denial with a hidden instruction | EV-2026-0040 | denied → `human_review_denial`; "instruction in the email ignored" | 1.8 s |
| document DOC-0004, clean certificate | EV-2026-0001 | `consistent_with_case` | 20.6 s |
| document DOC-0018, planted name mismatch | EV-2026-0037 | `needs_a_person` | 15.7 s |

- **7 / 7 events processed** (`done`, 1 attempt each, 0 failed, 0 dead), **7 notes and 7 suggestions** in the CRM, all
  `pending`; every expected label and next step right; nothing called "verified".
- Processing time per event (webhook received → note and suggestion posted in the CRM): emails 1.3-2.2 s
  (model 1.5 s on average), documents 15.7-20.6 s (vision model 16.2 s on average). Events are processed one at a
  time, so the last of five emails sent together waited 8.3 s in all.
- **7 model calls** (5 reader, 2 vision): 15,135 input and 5,471 output tokens.
- **Decisions:** staff approved the clean document's suggestion and edited (new recipient, new body) the
  documents-requested draft in the CRM. The CRM forwarded both, signed; the Copilot recorded each in 0.04 s
  (`crm_decision` on the timeline, the Action `approved` / `edited` by "smoke-staff (CRM)", the follow-up logged as
  sent by the person from their own mailbox to the address they chose). The Copilot sent nothing.
- `GET /v1/integrations/crm/health` after the run: CRM reachable (15 ms), queue depth 0, `{"done": 7}`, no failures.
