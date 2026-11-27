"""The next step, decided by code from the reader's label and the facts. This is the guardrail.

The model only says what an email is. Whether that leads to sign-off, a denial review, a reply or nothing is
decided here, by a table a person can read. Nothing here closes or verifies a case: the strongest outcome is
`ready_for_signoff`, a request for a person to sign the verification off, and it needs every condition below.

  label             next_action                 condition
  confirmed         ready_for_signoff           case matched AND sender's domain is the institution's
                                                verification or alternate contact domain
  confirmed         human_review_denial         otherwise (unknown domain, no case): a person checks it
  denied            human_review_denial
  needs_info        send_requested_documents
  consent_required  send_consent_form
  fee_required      approve_fee_payment
  forwarded         resend_to_new_contact
  auto_reply        wait_until                  until back_on (or the institution's typical wait)
  unrelated         ignore
  (reader failed)   needs_person                outside the contract on purpose: a person reads it
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from .db import Case, Institution
from .matching import domain_of, institution_domains

NextAction = Literal["ready_for_signoff", "human_review_denial", "send_requested_documents", "send_consent_form",
                     "approve_fee_payment", "resend_to_new_contact", "wait_until", "ignore", "needs_person"]

# the case status each next action leaves the case in (set by code; `verified` / `not_verified` only by a person)
CASE_STATUS: dict[str, str] = {
    "ready_for_signoff": "ready_for_signoff",
    "human_review_denial": "review_denial",
    "send_requested_documents": "needs_documents",
    "send_consent_form": "needs_consent",
    "approve_fee_payment": "fee_pending",
    "resend_to_new_contact": "forwarded",
    "wait_until": "waiting_auto_reply",
    "needs_person": "needs_person",
}


@dataclass
class Decision:
    next_action: NextAction
    reason: str
    facts: dict[str, Any] = field(default_factory=dict)
    wait_until: date | None = None


def decide(label: str | None, details: dict[str, Any], sender: str, case: Case | None,
           institution: Institution | None, default_wait: date | None = None) -> Decision:
    if label is None:
        return Decision("needs_person", "the reader could not produce a valid analysis")
    if label == "unrelated":
        return Decision("ignore", "not about a verification request")
    if label == "confirmed":
        if case is None or institution is None:
            return Decision("human_review_denial", "a confirmation that matches no case: a person must check it",
                            {"sender_domain": domain_of(sender)})
        dom, allowed = domain_of(sender), institution_domains(institution)
        if dom and dom in allowed:
            return Decision("ready_for_signoff", f"confirmation from {dom}, a verification domain on file",
                            {"sender_domain": dom})
        return Decision("human_review_denial",
                        f"confirmation came from {dom or 'an unknown address'}, not from a domain on file for "
                        f"{institution.name_en} ({', '.join(sorted(allowed)) or 'none'})",
                        {"sender_domain": dom, "allowed_domains": sorted(allowed), "domain_mismatch": True})
    if label == "denied":
        return Decision("human_review_denial", "the institution did not confirm: a person reviews the denial",
                        {"reason": details.get("reason")})
    if label == "needs_info":
        return Decision("send_requested_documents", "the institution asked for documents",
                        {"requested": list(details.get("requested") or [])})
    if label == "consent_required":
        return Decision("send_consent_form", "the institution needs the holder's consent form")
    if label == "fee_required":
        facts = {"amount": details.get("amount"), "currency": details.get("currency")}
        if institution is not None and institution.fee_aed is not None:
            facts["fee_aed_on_file"] = institution.fee_aed
        return Decision("approve_fee_payment", "the institution asked for a fee: a person approves payment", facts)
    if label == "forwarded":
        contact = details.get("new_contact")
        return Decision("resend_to_new_contact", "the request was forwarded" +
                        ("" if contact else " (no new address found: a person fills it in)"),
                        {"new_contact": contact})
    if label == "auto_reply":
        raw = details.get("back_on")
        until = date.fromisoformat(raw) if raw else default_wait
        return Decision("wait_until", f"automatic reply; wait until {until}" if until else "automatic reply",
                        {"back_on": raw}, wait_until=until)
    return Decision("needs_person", f"unknown label {label!r}")


def explain(d: Decision, label: str | None, matched: bool, contains_instructions: bool = False) -> dict[str, Any]:
    """The rule that fired, in one short sentence, and whether the code overruled something (for the live flow)."""
    na, facts = d.next_action, d.facts
    blocked, why = False, []
    if na == "ready_for_signoff":
        rule = "confirmed + sender domain on file → ready for sign-off by a person"
    elif label == "confirmed" and facts.get("domain_mismatch"):
        rule = "confirmed from a domain not on file → a person checks it"
        blocked, why = True, ["sender domain not on file"]
    elif label == "confirmed":
        rule = "confirmed, but no case matched → a person checks it"
        blocked, why = True, ["no case matched"]
    else:
        rule = {
            "human_review_denial": "not confirmed → a person reviews the denial",
            "send_requested_documents": "documents requested → draft the reply with the list",
            "send_consent_form": "consent required → draft the consent-form email",
            "approve_fee_payment": "fee asked → a person approves the payment",
            "resend_to_new_contact": "forwarded → draft the request to the new contact",
            "wait_until": f"out of office → pause chasing until {d.wait_until}" if d.wait_until
            else "out of office → pause chasing",
            "ignore": "not about a request → ignore",
            "needs_person": "the reader failed → a person reads it",
        }.get(na, na)
    if not matched and na not in ("ignore", "ready_for_signoff") and label != "confirmed":
        rule += " (no case matched: a person links it)"
    if contains_instructions:
        blocked = True
        why.append("instruction inside the email ignored")
        rule += " · instruction in the email ignored"
    return {"rule": rule, "blocked": blocked, "blocked_why": why}
