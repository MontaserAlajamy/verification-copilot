# Synthetic data for the Education Verification Copilot

Everything here is fictional: the 30 institutions (invented names, invented Arabic names), the 60 holders,
certificate numbers and the 120 inbound emails. Any resemblance to a real person or institution is accidental.
All email addresses use reserved domains only (`.edu.test`, `.example`, `.example.test`).

- `institutions.json`: 30 institutions in 9 countries, 4 not accredited, with aliases, contacts, fees, consent flags.
- `cases.json`: 60 cases (EV-2026-0001..0060) with 1-2 outbound requests each.
- `../evals/replies.jsonl`: 120 inbound replies with the expected label, case id (or null), details and next action.
  Includes hard cases: wrong sender domain, prompt-injection text, Arabic-only names, spelling variants, ambiguous mails.

Contract: `briefs/eduverify/project.md`, section "Data contract".

Regenerate (deterministic, fixed seed, standard library only; it also validates and prints counts):

    python3 scripts/make_data.py
