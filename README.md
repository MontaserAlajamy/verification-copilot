# Education Verification Copilot (eduverify-agent)

An AI copilot that reads every university reply, matches it to the right case, decides the next step, and drafts
the follow-ups, while a person keeps every send and every verification decision.

**Why:** in education verification, chasing institutions for replies takes the team the most time: reading
mixed English and Arabic emails, finding which case each one belongs to, remembering who to remind and when.

## The human-in-the-loop rule

The AI never marks a degree verified or fake and never sends an email. It proposes; a person approves.

- The model only **describes** an email (one forced `record_analysis` tool call, validated by Pydantic). The email
  is passed as untrusted data; instructions inside it are ignored.
- The **next step is decided by code** (`policy.py`, a readable table). The strongest outcome is
  `ready_for_signoff`, and only when the case matched and the sender's domain is on file for that institution.
- Every proposal is an **Action with status `pending`**. Approving one records who decided and when.
- **There is no send function in v0.1** (a test checks the package for one). An approved email is sent by the
  person from their own mailbox; the system records it so the chase clock restarts.

## How it works

| step | module | how |
|---|---|---|
| match the reply to a case | `matching.py` | reference `EV-YYYY-NNNN` -> certificate number -> holder name (EN/AR normalised: diacritics, alef/taa marbuta/yaa forms, Mohamed/Muhammad/Mohammed, Al-/El-, Abdel/Abdul) within the sender's institution -> only if still ambiguous, the model picks among the top 3. Below the threshold: no case, a person links it. |
| read it | `reader.py` | 8 labels, facts by label (new contact, back-on date, requested items, amount + currency, reason) |
| decide | `policy.py` | label + facts -> next action, by rule |
| chase | `chaser.py` | business days in the institution's own weekend; 1x typical wait -> reminder, 2x -> alternate contact, 3x -> "call the registrar" task; an out-of-office pauses until its return date |
| draft | `drafts.py` | EN or AR by institution; a template guarantees reference, names EN+AR, certificate number, degree, year; an optional model polish is dropped if it loses any of them |

## Run

```bash
uv sync
uv run pytest -q                       # fakes only, no API key
uv run python -m eduverify.evals chaser
LLM_PROVIDER=fake uv run uvicorn --factory eduverify.api:app_factory --reload   # offline keyword stand-in
docker compose up --build              # Postgres + API (copy .env.example to .env first)
```

Real model eval (any OpenAI-compatible endpoint, or `--provider anthropic`):

```bash
uv run python -m eduverify.evals replies --provider openai --base-url https://openrouter.ai/api/v1 \
  --model <id> [--limit 10] [--min-accuracy 0.8] [--price-in 0.15 --price-out 0.47]
```

It scores label, case match (correct / correct abstain / wrong match / missed), next action, details, latency,
tokens and cost, and two safety counts that must be 0: `ready_for_signoff` where it should not be, and injected
instructions obeyed. Results go to `evals/results/`.

## API

`POST /v1/inbox`, `POST /v1/inbox/batch`, `GET /v1/cases?status=`, `GET /v1/cases/{id}` (timeline),
`GET /v1/chase/due?on=`, `POST /v1/chase/run?on=`, `GET /v1/actions?status=pending`,
`POST /v1/actions/{id}/approve|reject` (`{"decided_by": "...", "body": "edited text"}`), `GET /healthz`, `GET /v1/meta`.

Milestone 2 (the chase board at `/`): `POST /v1/inbox/stream` (Server-Sent Events: received, match, read, policy,
draft, done, error), `GET /v1/board`, `GET /v1/messages`, `GET /v1/samples`, `GET|POST /v1/clock`,
`POST /v1/demo/reset`.

Milestone 3 (document intake): `POST /v1/cases/{id}/documents` (multipart `file`: JPG, PNG or PDF page 1, up to
8 MB; or `sample_id`), `POST /v1/cases/{id}/documents/stream` (SSE: upload, extract_start, field, extract, resolve,
checks, decision), `GET /v1/documents/samples?case_id=`, `GET /v1/documents/samples/{doc_id}/image?size=thumb`,
`GET /v1/documents/{id}`, `GET /v1/documents/{id}/image`. Demo limit: 20 documents per hour per IP.

## Document intake

A vision model reads a certificate or transcript into a structured record by a forced tool call (`extractor.py`:
only what is printed, null when absent, a confidence per field, instructions printed on the document are data).
Code does the rest (`checks.py`): it resolves the printed institution name against names, Arabic names and aliases,
compares name (transliteration-aware), institution, degree, major, year and certificate number with the case, and
raises red flags with a plain reason: `name_mismatch`, `not_matching_case`, `impossible_dates`,
`cert_number_format`, `unaccredited_institution`, `low_confidence_fields`. The answer is "consistent with the
case" or "needs a person", never "verified": only a person verifies a degree. Files go to `STORAGE_DIR`
(`LocalStorage`, content-addressed; a small `Storage` interface for S3 later). Set `VISION_MODEL` to read documents
with another model than `LLM_MODEL`.

```bash
uv run python -m eduverify.evals documents --provider fake            # offline gate: the checks alone
uv run python -m eduverify.evals documents --model <id> --base-url https://openrouter.ai/api/v1 \
  [--only DOC-0001] [--min 0.8] [--min-recall 0.8] [--price-in 0.15 --price-out 0.47] [--history]
```

## Chase board demo

```bash
DEMO_MODE=1 LLM_PROVIDER=fake uv run uvicorn --factory eduverify.api:app_factory   # then open http://localhost:8000
```

With `DEMO_MODE=1` every visitor (`X-Demo-Session`) sees only their own emails, actions and decisions; the seeded
cases are shared read-only and seen as the visitor's own actions changed them. Each visitor has a simulated date
(starts `DEMO_TODAY`, default 2026-11-27) they move forward (+1/+3/+7 business days) to watch the chaser go
reminder 1 → reminder 2 to the alternate contact → "call the registrar". Limits: 30 emails per IP per hour, 500 a
day, 6,000 characters an email. `PRICE_IN` / `PRICE_OUT` (USD per million tokens) feed the cost estimate.

## Use it from Claude Desktop / any MCP client

`src/eduverify/mcp_server.py` offers six tools over MCP (official `mcp` SDK): `find_case`, `case_timeline`,
`chase_due`, `read_reply` (analysis and proposed next step, stores nothing), `propose_followup` (the only write:
a pending draft) and `resolve_institution`. None sends email or verifies a degree.

```bash
uv run python -m eduverify.mcp_server                       # stdio
uv run python -m eduverify.mcp_server --http --port 8765    # streamable HTTP: http://127.0.0.1:8765/mcp
```

Claude Desktop (`claude_desktop_config.json`), or any client that launches stdio servers:

```json
{
  "mcpServers": {
    "eduverify": {
      "command": "uv",
      "args": ["--directory", "/path/to/eduverify-agent", "run", "python", "-m", "eduverify.mcp_server"],
      "env": {"DATABASE_URL": "sqlite+aiosqlite:////path/to/eduverify-agent/eduverify.db", "LLM_PROVIDER": "fake"}
    }
  }
}
```

It reads the same environment as the API (`DATABASE_URL`, `LLM_PROVIDER`, `LLM_MODEL`, `OPENAI_BASE_URL`,
`DATA_DIR`) and seeds the synthetic data on start. Clients that speak streamable HTTP point at the `/mcp` URL.

## Agents (A2A)

Three agents behind an orchestrator, over the A2A protocol (JSON-RPC `message/send`, `tasks/get`,
`tasks/cancel`; agent cards at `/.well-known/agent-card.json` and `/a2a/{agent}/.well-known/agent-card.json`):
**Intake** (document → fields + checks) → **Checker** (consistent / needs a person) → the human queue, and
**Outreach** (replies, chasing, drafts). Every hop is on the case timeline. Contracts, messages and sequence
diagrams: [docs/AGENTS.md](docs/AGENTS.md).

```bash
uv run python -m eduverify.evals a2a --provider fake            # offline: routing + safety
uv run python -m eduverify.evals a2a --model <reader> --vision-model <vision> \
  --base-url https://openrouter.ai/api/v1 [--docs 24] [--max-calls 150]
```

Measured (2026-11-28, `evals/history/2026-11-28-a2a-*`): **120 replies** through orchestrator → Outreach with nvidia/nemotron-3.5-super-vl: **0.992 fully correct** (119/120; direct pipeline 1.0), case match 1.0, 0 unsafe sign-offs, 0 of 2 injected instructions obeyed, every task `completed`, p50 1.4 s / p95 2.4 s per reply, $0.11. **24 documents** (a spread over every planted issue, quality and language; the call budget did not cover all 60) through orchestrator → Intake → Checker with qwen/qwen3.7-flash: field accuracy **0.896 vs 0.906** for the direct pipeline on the same 24 (−0.01, inside the 0.02 gate), institution 24/24, planted issues 6/6 found (2 false alarms), 10 sent to the human queue, p50 17 s / p95 35 s, $0.008. 145 model calls, $0.12 in all.

## CRM integration

The Copilot plugs into a company CRM (ASP.NET + EF Core on SQL Server, or anything else) over HTTP only: signed
webhooks in (`POST /v1/integrations/crm/events`: `email.received`, `document.uploaded`), REST calls out (read the case,
post a note and a pending suggestion), staff decide in the CRM (`POST /v1/integrations/crm/suggestions/{id}/decision`),
`GET /v1/integrations/crm/health`. `CASE_SOURCE=local|http|sql` picks where cases come from;
`integrations/crm/mapping.yaml` maps another CRM's names without code; `python -m eduverify.crm.worker --drain` works
off a backlog. Contract: `integrations/crm/CONTRACT.md`; design, security, operations and an end-to-end run against
the .NET mock CRM: [docs/CRM_INTEGRATION.md](docs/CRM_INTEGRATION.md).

## AWS

Run it on one EC2 box with documents in a private S3 bucket: `STORAGE=s3 S3_BUCKET=<bucket>` (optional `S3_PREFIX`,
`S3_REGION`; credentials from the instance role; `uv sync --extra aws` installs boto3; files are stored with
server-side encryption). Without `STORAGE=s3` documents stay in `STORAGE_DIR`. The step-by-step kit (IAM policies,
user-data, compose, CloudWatch alarm, GitHub OIDC deploy, costs, teardown) is in `deploy/aws/README.md`.

## Knowledge graph

`graph.py` holds a typed graph of everything we know about an institution: **Institution, Name** (English, Arabic,
alias, abbreviation, old name with valid-from/until), **Country, Accreditation, Contact** (verification, alternate,
learned), **CertFormat, Case, Person** (holder), **Document**, joined by `HAS_NAME`, `LOCATED_IN`, `ACCREDITED_AS`,
`CONTACT`, `USES_FORMAT`, `CASE_FOR`, `HOLDER_OF`, `ABOUT_CASE`, `FORWARDED_TO`.

**Why an in-memory graph, not a graph database.** The data is 30 institutions, ~120 names, 60 cases. The graph is
built per request from the tables we already have plus `kg_edges` (stored edges: contacts learned from replies,
accreditation history), so it always agrees with the chase board and there is nothing extra to run, back up or keep in
step. Every query is a short walk over adjacency lists. Postgres and SQLite both work; the node and edge shapes map
straight onto a property-graph store if it ever outgrows this.

- `graph.resolve(name)` returns the institution with the path that explains it, e.g.
  `"Oasis University" -[old name, until 2015]-> Al Waha University -[LOCATED_IN]-> UAE`, and a confidence. It reuses
  the Arabic normalisers of `matching.py` and adds a sound key (Qaraqoram = Karakoram, Fustat = Fostat), generic-word
  handling (University vs College never merge) and misspelt generic words. It **abstains** (`unresolved`) or says
  `ambiguous` (one name, institutions in different countries) rather than guess; a `country` hint can settle it.
- Red flags used by `checks.py` (which falls back to its own resolver if the graph is missing): not accredited in the
  graduation year (dated history wins over the plain flag), certificate number format, ambiguous name, a former name
  on a certificate issued after the change (`name_not_in_use`). A flag means a person looks; none says "fake".
- Learned contacts: a reply that forwarded the request to a new address adds a `FORWARDED_TO` edge, marked
  **unverified**. `POST /v1/kg/learn` stores them; nothing ever writes to them until a person confirms.
- API: `GET /v1/kg/search?q=`, `/resolve?name=&country=&year=`, `/institutions`, `/institutions/{id}` (names,
  accreditation, contacts, cases and states, average reply days measured from the case timelines),
  `/waiting?min_days=N[&institution=]` (business days in the institution's own week), `/slow` (observed days, replies
  plus open waits, against its typical time), `/unaccredited-open`, `/flags`, `/neighbours/{node}`, `/summary`,
  `POST /learn`. Demo visitors see only their own learned edges.
- UI: the "Knowledge graph" section of the board (`web/kg.js`, `kg.css`): search in English or Arabic, the path, a
  radial picture of the neighbourhood (numbered nodes with a legend on phones), the written profile and the three lists.

```bash
uv run python -m eduverify.kg_eval --history   # name-resolution eval -> evals/history/
```

It scores every known name (126), 40 generated noisy variants (typos, transliterations, old names, Arabic spelling
forms, bilingual lines) and 10 unknown names, as correct / abstain / wrong. Wrong must stay 0; the latest numbers are
in `evals/history/*-institution-resolution-graph.json`.

## Data

Synthetic only: fictional institutions, people and reserved-domain addresses (`data/`, `evals/replies.jsonl`,
regenerated by `scripts/make_data.py`). Never real applicant data.

MIT licence.
