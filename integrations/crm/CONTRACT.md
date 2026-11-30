# CRM integration contract (database-agnostic)

Scenario: the company runs an ASP.NET CRM with its own agent framework. Its database is unknown (SQL Server,
PostgreSQL or other) and must not matter. The Copilot (Python, FastAPI) stays a separate AI service and talks to the
CRM through **HTTP only**: webhooks in, REST calls out. It never writes to the CRM's database. A read-only SQL
adapter (SQLAlchemy: SQL Server via mssql, PostgreSQL, SQLite) is an optional extra for CRMs without an API.
Field and endpoint names differ between CRMs: `integrations/crm/mapping.yaml` maps them; a real CRM needs a new
mapping, not new code.

## 1. CRM → Copilot: webhooks
`POST /v1/integrations/crm/events` with header `X-Signature: sha256=<hex HMAC of the raw body with the shared secret>`
and `X-Event-Id` (idempotency). Body:
```json
{"type": "email.received", "event_id": "uuid", "occurred_at": "ISO",
 "email": {"crm_email_id": "string", "crm_case_id": "string|null", "from": "x@y", "to": "...", "subject": "...",
           "body": "...", "received_at": "ISO", "attachments": [{"name": "...", "url": "..."}]}}
{"type": "document.uploaded", "event_id": "uuid", "occurred_at": "ISO",
 "document": {"crm_document_id": "string", "crm_case_id": "string", "file_name": "...", "mime": "image/jpeg",
              "download_url": "https://crm/.../content"}}
```
Response 202 `{"accepted": true, "job_id": "..."}`; processing is asynchronous; duplicates (same event_id) → 200 no-op.

## 2. Copilot → CRM: REST calls (base URL + API key/bearer from env; paths from mapping.yaml)
- `GET  /api/cases/{caseId}` → case (reference, applicant names EN/AR, institution, degree, major, year, certificate no.)
- `GET  /api/cases?search=<text>` → candidate cases for matching (reference, certificate number, names)
- `GET  /api/institutions/{id}`
- `GET  {download_url}` → document bytes
- `POST /api/cases/{caseId}/notes`   `{"author": "Verification Copilot", "body": "...", "kind": "ai_analysis"}`
- `POST /api/cases/{caseId}/suggestions` `{"suggestion_id": "...", "kind": "send_consent_form|...", "rule": "...",
   "draft": {"to": "...", "subject": "...", "body": "...", "language": "en|ar"}, "status": "pending"}`
The CRM shows suggestions to staff; nothing is sent by the Copilot.

## 3. CRM → Copilot: staff decision
`POST /v1/integrations/crm/suggestions/{suggestion_id}/decision` (signed like webhooks)
`{"decision": "approved|rejected|edited", "decided_by": "user", "draft": {...edited...}}`

## 4. The company's agent framework → Copilot
Same capabilities as tools: MCP server (`/mcp`), A2A agents (`/a2a/...`), and the OpenAPI spec (`/openapi.json`)
from which .NET generates a typed client (NSwag / Kiota).
