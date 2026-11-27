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

## Synthetic documents (milestone 3)

- `documents/DOC-0001..0060.jpg` + `documents/manifest.jsonl`: 60 fictional documents (40 degree certificates, 20 transcripts),
  21 Arabic / 21 English / 18 bilingual, quality 15 clean / 15 scan / 18 photo / 12 degraded. Each row carries the `expected`
  fields exactly as printed (names null when not printed in that language; degree/major in Arabic when only Arabic is printed,
  see `notes`), plus `planted_issues` on 15 documents (3 each: name_mismatch, impossible_dates, cert_number_format,
  unaccredited_institution, not_matching_case).
- `cert_formats.json`: certificate-number regex + example per institution, derived from `cases.json` (every case matches).
- Every image carries a diagonal watermark "SPECIMEN · FICTIONAL · NOT A REAL DOCUMENT" / "نموذج · وهمي · ليس مستنداً حقيقياً"
  (3 bands) plus a footer and a top strip. Crests, seals and signatures are invented geometric shapes and squiggles.
- Regenerate (deterministic; needs Pillow, numpy, node + playwright; fonts are bundled in `scripts/doc_templates/fonts`, OFL):

      python3 scripts/make_documents.py

  It validates files, sizes, label counts and number formats, and writes a contact sheet to `../out/eduverify/docs-sheet.jpg`.
