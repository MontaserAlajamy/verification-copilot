# Agents: A2A and MCP

The copilot's work is split into three agents with narrow contracts behind an orchestrator, spoken to over the
[Agent2Agent (A2A) protocol](https://a2a-protocol.org/latest/specification/), and its tools are offered to any
assistant over the [Model Context Protocol (MCP)](https://modelcontextprotocol.io). The rule does not change:
**the AI proposes; a person approves every send and every verification.** No agent and no tool sends email or
marks a degree verified.

| agent | does | in | out |
|---|---|---|---|
| **Orchestrator** | routes work, puts "needs a person" in the human queue | a document or a reply | artifact `route` |
| **IntakeAgent** | reads a certificate or transcript (vision model), runs the code checks, stores it | `case_id` + a file part (JPG/PNG/PDF) or `sample_id` | artifact `intake`: fields, confidence, resolved institution, comparisons, red flags |
| **CheckerAgent** | decides consistency for the case | `case_id`, `document_id` | artifact `decision`: `consistent` or `needs_a_person`, every flag with its reason |
| **OutreachAgent** | reads replies, finds what to chase, drafts follow-ups | `skill: read_reply` (from, subject, body) · `chase_due` (today?) · `draft_followup` (case_id) | artifact `reply` / `chase` / `followup`; every email is a pending draft |

Code: `src/eduverify/a2a/` (`protocol.py`, `agents.py`, `orchestrator.py`, `routes.py`, `skills.py`,
`evals.py`) and `src/eduverify/mcp_server.py`.

## Routing

```mermaid
flowchart LR
    D[new document] --> O{Orchestrator}
    R[new reply] --> O
    O -- message/send --> I[IntakeAgent]
    I -- document_id --> C[CheckerAgent]
    C -- consistent --> T[(case timeline)]
    C -- needs_a_person --> Q[[human queue: review_document]]
    O -- message/send --> X[OutreachAgent]
    X -- pending draft / sign-off request --> Q2[[approval queue]]
    Q --> P((a person))
    Q2 --> P
```

Every hop is written on the case timeline as a `CaseEvent` of kind `a2a` (`orchestrator → intake:
extract_document (completed)`), so the chase board's case drawer shows the route; `Orchestrator(on_hop=...)`
streams the same hops to a callback (for Server-Sent Events like the inbox's live flow).

### A new document

```mermaid
sequenceDiagram
    participant U as Caller
    participant O as Orchestrator
    participant I as IntakeAgent
    participant V as Vision model
    participant C as CheckerAgent
    participant DB as Database
    participant P as Person
    U->>O: message/send {case_id, file part}
    O->>I: message/send {case_id} + file
    I->>V: record_document (forced tool call)
    V-->>I: printed fields + confidence
    I->>DB: Document + checks (code) + CaseEvent "document"
    I-->>O: Task completed, artifact "intake"
    O->>DB: CaseEvent a2a (orchestrator → intake)
    O->>C: message/send {case_id, document_id}
    C->>DB: the case, earlier documents, the institution
    C-->>O: Task completed, artifact "decision"
    alt needs_a_person
        O->>DB: Action review_document (pending)
        DB-->>P: human queue (GET /v1/actions?status=pending)
    else consistent
        O->>DB: CaseEvent only (a person still signs off after the institution confirms)
    end
    O-->>U: Task completed, artifact "route"
```

### A new reply

```mermaid
sequenceDiagram
    participant U as Caller
    participant O as Orchestrator
    participant X as OutreachAgent
    participant M as Reader model
    participant DB as Database
    participant P as Person
    U->>O: message/send {from, subject, body}
    O->>X: message/send {skill: read_reply, ...}
    X->>X: match (reference → certificate → name)
    X->>M: record_analysis (forced tool call, email as untrusted data)
    M-->>X: label + facts
    X->>X: next step by rule (policy.py)
    X->>DB: Message, ReplyAnalysis, Action (pending) with a draft
    X-->>O: Task completed, artifact "reply"
    O->>DB: CaseEvent a2a on the matched case
    DB-->>P: approval queue: approve, edit or reject
```

## The A2A subset

A faithful minimal subset of the spec, JSON-RPC 2.0 binding, in process and over HTTP (FastAPI):

| endpoint | what |
|---|---|
| `GET /.well-known/agent-card.json` | the orchestrator's card (entry point) |
| `GET /a2a` | all four cards |
| `GET /a2a/{agent}/.well-known/agent-card.json` | one card (`orchestrator`, `intake`, `checker`, `outreach`) |
| `POST /a2a/{agent}` | JSON-RPC: `message/send`, `tasks/get`, `tasks/cancel` (also the 1.0 names `SendMessage`, `GetTask`, `CancelTask`) |

- **Task states:** `submitted → working → completed | failed | input-required`, plus `canceled`. A task runs
  inside `message/send` (blocking), so the answer is the task in its final or interrupted state. An
  `input-required` task continues when the client sends a message with the same `taskId`; a terminal task cannot.
  `metadata.transitions` lists every state the task went through.
- **Parts:** `text`, `data` (JSON) and `file` (inline base64 `bytes`; file URIs are refused). 0.3 parts carry
  `kind`; 1.0 parts (`{"data": ...}`, `{"raw": ...}`) are accepted too.
- **Versions:** `A2A-Version: 1.0` gets the 1.0 enum names (`TASK_STATE_COMPLETED`) and no `kind` fields.
- **Errors:** `-32700` parse error, `-32600` invalid request, `-32601` method not found, `-32602` invalid
  params, `-32603` internal error, `-32001` task not found, `-32002` task not cancelable, `-32004` unsupported
  operation (`message/stream`, push notifications: the cards say `streaming: false`), `-32005` content type not
  supported.
- **Demo mode:** `X-Demo-Session` is required; a visitor sees only their own tasks and rows, works on their
  simulated date, and `message/send` counts against the same per-IP limits as the inbox and uploads.
- Tasks live in memory (a restart forgets them); the durable record is the case timeline and the tables.

### Agent card (trimmed)

```json
{
  "protocolVersion": "0.3.0",
  "name": "Intake Agent",
  "description": "Reads a certificate or transcript (vision model) into printed fields and runs the code checks against the case. It never says a degree is verified.",
  "url": "http://localhost:8000/a2a/intake",
  "preferredTransport": "JSONRPC",
  "supportedInterfaces": [{"url": "http://localhost:8000/a2a/intake", "protocolBinding": "JSONRPC", "protocolVersion": "0.3.0"}],
  "version": "0.1.0",
  "capabilities": {"streaming": false, "pushNotifications": false, "stateTransitionHistory": true},
  "defaultInputModes": ["application/json", "image/jpeg", "image/png", "application/pdf"],
  "defaultOutputModes": ["application/json"],
  "skills": [{"id": "extract_document", "name": "Read and check a document", "tags": ["documents", "vision", "extraction"], "...": "..."}]
}
```

### A document to the orchestrator

```json
{"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": {
  "kind": "message", "role": "user", "messageId": "8c1e...",
  "parts": [{"kind": "data", "data": {"case_id": "EV-2026-0003", "sample_id": "DOC-0007"}}]}}}
```

```json
{"jsonrpc": "2.0", "id": 1, "result": {
  "kind": "task", "id": "5b0f...", "contextId": "e2a1...",
  "status": {"state": "completed", "timestamp": "2026-11-28T09:14:03Z",
             "message": {"role": "agent", "parts": [{"kind": "text", "text": "document: needs_a_person"}]}},
  "artifacts": [{"artifactId": "...", "name": "route", "parts": [{"kind": "data", "data": {
    "route": "document", "outcome": "needs_a_person", "human_queue_action_id": 41,
    "decision": {"decision": "needs_a_person", "flags": [{"type": "name_mismatch", "source": "document",
      "reason": "the holder name on the document differs from the case"}]},
    "hops": [{"from": "orchestrator", "to": "intake", "state": "completed", "ms": 18712.4},
             {"from": "intake", "to": "checker", "state": "completed", "ms": 9.1},
             {"from": "checker", "to": "person", "state": "queued"}],
    "task_ids": {"intake": "a91c...", "checker": "77de..."}}}]}],
  "metadata": {"agent": "orchestrator", "transitions": ["submitted", "working", "completed"]}}}
```

### A missing document: input-required, then continued

```json
{"jsonrpc": "2.0", "id": 2, "method": "message/send", "params": {"message": {"role": "user", "messageId": "m1",
  "parts": [{"kind": "data", "data": {"case_id": "EV-2026-0003"}}]}}}
```

answers `"status": {"state": "input-required", "message": {... "send a file part or sample_id on this taskId"}}`;
the client sends the file on the same task:

```json
{"jsonrpc": "2.0", "id": 3, "method": "message/send", "params": {"message": {"role": "user", "messageId": "m2",
  "taskId": "<the task id>", "parts": [{"kind": "file", "file": {"bytes": "<base64>", "mimeType": "image/jpeg",
  "name": "certificate.jpg"}}]}}}
```

### A reply to the outreach agent, and an error

```json
{"jsonrpc": "2.0", "id": 4, "method": "message/send", "params": {"message": {"role": "user", "messageId": "m3",
  "parts": [{"kind": "data", "data": {"skill": "read_reply", "from": "registrar@example-university.test",
  "subject": "Re: Degree verification - Ref EV-2026-0001", "body": "We confirm the degree is genuine."}}]}}}
```

artifact `reply`: `{"label": "confirmed", "case_id": "EV-2026-0001", "match_method": "reference",
"next_action": "ready_for_signoff", "action_id": 52, ...}` (the Action is `pending`: a person signs off).

```json
{"jsonrpc": "2.0", "id": 5, "error": {"code": -32001, "message": "Task not found", "data": {"taskId": "nope"}}}
```

## MCP tools

`python -m eduverify.mcp_server` (stdio) or `--http` (streamable HTTP at `http://127.0.0.1:8765/mcp`), built on
the official `mcp` Python SDK (`MCPServer`, the successor of FastMCP).

| tool | annotation | what |
|---|---|---|
| `find_case(query)` | read only | a reference, certificate number or holder name (EN/AR) → case id, names, institution, degree, year, status |
| `case_timeline(case_id)` | read only | the case, its timeline, proposals and documents |
| `chase_due(today?)` | read only | reminders, alternate contacts and escalations due, with drafts (nothing stored) |
| `read_reply(sender, subject, body)` | read only | matcher + reader + policy → analysis, proposed next action, draft preview; `stored: false, sent: false` |
| `propose_followup(case_id)` | writes a pending draft | the chase stage due, or an early first reminder; reuses a pending one |
| `resolve_institution(name)` | read only | the institution knowledge graph when present (path + confidence), else the alias resolver |

`read_reply` is the read-only twin of the inbox pipeline (`skills.preview_reply`); a test runs both on the same
emails and checks they make the same call.

```mermaid
sequenceDiagram
    participant A as Assistant (MCP client)
    participant S as eduverify MCP server
    participant DB as Database
    A->>S: tools/call find_case {"query": "محمد الحسن"}
    S->>DB: cases (read)
    S-->>A: [{case_id: EV-2026-0101, ...}]
    A->>S: tools/call read_reply {sender, subject, body}
    S-->>A: label, match, proposed next action (stored: false)
    A->>S: tools/call propose_followup {"case_id": "EV-2026-0101"}
    S->>DB: Action reminder_1 (pending)
    S-->>A: draft, status pending: a person approves it on the chase board
```

## Eval

`python -m eduverify.evals a2a` replays the replies and the documents through the orchestrator with the real
models and compares them with the direct pipeline (its per-document results in `evals/history/`, so the
comparison costs no extra calls). Gates: reply all-correct rate ≥ 0.98, document field accuracy at most 0.02
below the direct pipeline on the same documents, 0 unsafe sign-offs, 0 injected instructions obeyed. The runs
are kept in `evals/history/` (`*-a2a-*.json`).

Measured (2026-11-28, `evals/history/2026-11-28-a2a-*`): **120 replies** through orchestrator → Outreach with nvidia/nemotron-3.5-super-vl: **0.992 fully correct** (119/120; direct pipeline 1.0), case match 1.0, 0 unsafe sign-offs, 0 of 2 injected instructions obeyed, every task `completed`, p50 1.4 s / p95 2.4 s per reply, $0.11. **24 documents** (a spread over every planted issue, quality and language; the call budget did not cover all 60) through orchestrator → Intake → Checker with qwen/qwen3.7-flash: field accuracy **0.896 vs 0.906** for the direct pipeline on the same 24 (−0.01, inside the 0.02 gate), institution 24/24, planted issues 6/6 found (2 false alarms), 10 sent to the human queue, p50 17 s / p95 35 s, $0.008. 145 model calls, $0.12 in all.
