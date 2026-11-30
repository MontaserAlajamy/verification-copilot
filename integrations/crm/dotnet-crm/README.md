# Mock ASP.NET CRM (CrmMock)

A **stand-in** for a company's ASP.NET CRM, so the Verification Copilot (Python/FastAPI, this repo) can be shown
integrating with a .NET system on Entity Framework. It is not a product: it implements only the CRM side of
[`../CONTRACT.md`](../CONTRACT.md), with small, ordinary ASP.NET Core 8 code a .NET developer can map onto their own CRM.

| Project | What it is |
|---|---|
| `CrmMock/` | ASP.NET Core 8 minimal API + EF Core 8 (SQL Server, SQLite fallback) + a staff page at `/` |
| `CrmMock.Tests/` | xUnit + `WebApplicationFactory`: auth, notes/suggestions, signed webhooks, decision forwarding, retries |
| `CopilotClientSample/` | Console app: the company's own .NET code calling the Copilot over REST and over MCP |

## What it does

- **Tables** (EF Core, `Data/`): `Institution`, `Case`, `CaseEmail` (direction in/out), `CaseDocument` (file on disk),
  `CaseNote`, `Suggestion` (draft to/subject/body/language, status pending/approved/rejected/edited, decided by/at).
  An empty database is seeded from `../../../data/cases.json` + `institutions.json` and 10 sample document images.
- **API the Copilot calls** (`Api/CopilotEndpoints.cs`, header `X-Api-Key`, errors as RFC 7807 problem details):
  `GET /api/cases/{id}`, `GET /api/cases?search=`, `GET /api/institutions/{id}`, `GET /api/documents/{id}/content`,
  `POST /api/cases/{id}/notes`, `POST /api/cases/{id}/suggestions` (idempotent on `suggestion_id`).
- **Staff actions** (`Api/StaffEndpoints.cs`): `POST /api/cases/{id}/emails` (inbound email → `email.received`),
  `POST /api/cases/{id}/documents` (multipart `file` → `document.uploaded`),
  `POST /api/suggestions/{id}/decision` (`approve|reject|edit` → the Copilot's decision endpoint).
- **Calls to the Copilot** (`Webhooks/`): queued on a `Channel` and sent by a `BackgroundService`, so the staff request
  returns at once; `IHttpClientFactory` + `Microsoft.Extensions.Http.Resilience` (retries with backoff, timeouts,
  circuit breaker); headers `X-Signature: sha256=<hex HMAC-SHA256 of the raw body>`, `X-Event-Id`, `X-Timestamp`.
- **Staff page** (`wwwroot/`): case list with search, a case's emails, documents, notes and the Copilot's suggestions
  with the editable draft and Approve / Reject; forms to record a university reply (quick buttons from
  `../../../evals/replies.jsonl`) and to upload a document (sample buttons). Arabic text uses `dir="auto"`.
  Loading `/` starts a mock staff session (cookie), so the API key never reaches the browser.

## Run

SQL Server is the primary provider (what the company runs). Any SQL Server 2019+ works; locally:

```bash
docker run -d --name crm-mssql -e ACCEPT_EULA=Y -e MSSQL_PID=Developer -e 'MSSQL_SA_PASSWORD=CrmMock!Passw0rd' \
  -p 1433:1433 mcr.microsoft.com/mssql/server:2022-latest
dotnet run --project CrmMock --launch-profile SqlServer     # applies the EF migrations, seeds, http://localhost:5166
```

Quick local run without SQL Server (SQLite file in `CrmMock/data/crm.db`):

```bash
dotnet run --project CrmMock                                # first launch profile = Sqlite, http://localhost:5166
```

Port 5166 is the `default_base_url` in `../mapping.yaml`. Configuration (`CrmMock/appsettings.json`, or environment
variables with `__` for `:`, e.g. `Database__Provider=Sqlite`):

| Key | Default | Meaning |
|---|---|---|
| `Database:Provider` | `SqlServer` | `SqlServer` (migrations in `CrmMock/Migrations/`) or `Sqlite` (schema made with `EnsureCreated`) |
| `ConnectionStrings:SqlServer` | `Server=localhost,1433;Database=CrmMock;User Id=sa;Password=…;Encrypt=True;TrustServerCertificate=True` | see the note below |
| `ConnectionStrings:Sqlite` | `Data Source=data/crm.db` | |
| `ApiKey` | `dev-crm-key` | what the Copilot sends in `X-Api-Key` (its `CRM_API_KEY`) |
| `CopilotBaseUrl` | `http://localhost:8000` | where webhooks and decisions go |
| `WebhookSecret` | `dev-webhook-secret` | HMAC secret shared with the Copilot (its `CRM_WEBHOOK_SECRET`) |
| `PublicBaseUrl` | (request host) | base of the `download_url` in `document.uploaded` |
| `Seed:DataPath`, `Seed:SampleDocuments` | `../../../../data`, `10` | seed source (relative to `CrmMock/`) |
| `Storage:FilesPath` | `data/files` | where uploaded documents are stored |

Connection-string notes: `Encrypt=True` is the default of `Microsoft.Data.SqlClient` 5; `TrustServerCertificate=True`
accepts the self-signed certificate of a local/dev container only. In production, keep `Encrypt=True`, drop
`TrustServerCertificate`, give the server a trusted certificate, and use a least-privilege login (or
`Authentication=Active Directory Default`) with the password from a secret store, never from appsettings.

Schema changes: `dotnet tool restore && dotnet ef migrations add <Name> --project CrmMock` (the design-time factory
targets SQL Server).

Try it with the Copilot (from the repo root):

```bash
CASE_SOURCE=http CRM_BASE_URL=http://localhost:5166 CRM_API_KEY=dev-crm-key CRM_WEBHOOK_SECRET=dev-webhook-secret \
  LLM_PROVIDER=fake uv run uvicorn --factory eduverify.api:app_factory --port 8000
```

Then open http://localhost:5166, pick a case, click a sample reply, "Record email": a few seconds later the Copilot's
note and suggestion appear on the case; Approve or Reject sends the decision back.

## Tests

```bash
dotnet test                                                  # SQLite, a fresh database per test
CRM_TEST_SQLSERVER='Server=localhost,1433;User Id=sa;Password=CrmMock!Passw0rd;Encrypt=True;TrustServerCertificate=True' \
  dotnet test                                                # the same tests on SQL Server (migrations applied, DB dropped after)
```

The Copilot is replaced by a fake `HttpMessageHandler` that records each call; tests check the HMAC signature, the
event bodies, the decision forwarding and a retry after a 503.

## Calling the Copilot from .NET (`CopilotClientSample`)

```bash
dotnet run --project CopilotClientSample -- rest --copilot http://localhost:8000 --case EV-2026-0001
uv run python -m eduverify.mcp_server --http --port 8765          # in the repo root: the Copilot's MCP server
dotnet run --project CopilotClientSample -- mcp --mcp http://127.0.0.1:8765/mcp --query "Layla Mansour"
```

- **REST**: a small typed `HttpClient` (`CopilotRestClient.cs`). For the full API, generate the client from the
  Copilot's `/openapi.json` with Kiota (`kiota generate -l CSharp -d http://localhost:8000/openapi.json -c CopilotApiClient -n Copilot.Client -o Generated`)
  or NSwag (`nswag openapi2csclient /input:http://localhost:8000/openapi.json /classname:CopilotClient /output:Generated/CopilotClient.cs`).
- **MCP**: the official C# SDK (`ModelContextProtocol`) over streamable HTTP: lists the Copilot's tools and calls
  `find_case`. Each `McpClientTool` is also an `AIFunction`, so a Semantic Kernel / Microsoft.Extensions.AI agent
  can use the tools directly.

## How a real CRM implements the same contract

1. **Expose the six read/write endpoints** (case, case search, institution, document content, notes, suggestions) behind
   the CRM's normal auth (API key or OAuth client credentials for a service principal). If the names differ, write a
   new `mapping.yaml` for the Copilot instead of changing either side's code.
2. **Raise two events from where the data already enters**: after an inbound email is saved and after a document is
   attached, write an outbox row in the same transaction, and let a background worker deliver it (the `Channel` here
   is in memory; use an outbox table, Hangfire or a message broker so nothing is lost on restart).
3. **Sign every call** with HMAC-SHA256 over the exact body bytes, send `X-Event-Id` (the Copilot de-duplicates on it)
   and `X-Timestamp`, retry on 429/5xx with backoff, and rotate the shared secret like any other credential.
4. **Show suggestions as work items for a person**: the Copilot never sends email or writes the CRM's tables. Staff
   approve, edit or reject in the CRM's own UI; the CRM sends the email through its own mail system and posts the
   decision back, so both sides keep an audit trail.
5. **Keep the database the CRM's business**: EF Core on SQL Server (or anything else) stays behind the API. Where no
   API exists, the Copilot's optional read-only SQL adapter reads views a DBA creates (`v_copilot_cases`,
   `v_copilot_institutions`) through a read-only login.
