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

## Data

Synthetic only: fictional institutions, people and reserved-domain addresses (`data/`, `evals/replies.jsonl`,
regenerated by `scripts/make_data.py`). Never real applicant data.

MIT licence.
