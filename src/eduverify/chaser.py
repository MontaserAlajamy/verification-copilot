"""The chase scheduler: which open requests need a reminder, an alternate contact or a phone call today.

Pure and deterministic: it takes plain data and a date, so a test can walk a case through weeks of fake days.

Per open request with no answer yet (case status awaiting_reply), with T = the institution's
typical_response_days, counted in business days (the institution's own weekend) after the last request:
  >= 1 T  reminder_1   to the contact we wrote to
  >= 2 T  reminder_2   to the alternate contact when there is one (the first contact in cc)
  >= 3 T  escalate     a task for a person: call the registrar
An automatic reply with a return date (status waiting_auto_reply) pauses this until that date; on that date a
reminder is due, then the clock runs again from it (reminder_2 at +1 T, escalate at +2 T).
A stage is proposed once: if a person rejected it, it is not proposed again for the same request.
Only the highest due stage is proposed (a case that waited 2 T without a reminder gets reminder_2).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal

ChaseKind = Literal["reminder_1", "reminder_2", "escalate"]
STAGES: dict[int, ChaseKind] = {1: "reminder_1", 2: "reminder_2", 3: "escalate"}
CHASE_KINDS = set(STAGES.values())
CHASABLE = {"awaiting_reply", "waiting_auto_reply"}

# weekend days (Monday=0). Most of the region rests Friday-Saturday; the UAE and Morocco Saturday-Sunday.
SAT_SUN = frozenset({5, 6})
FRI_SAT = frozenset({4, 5})
_FRI_SAT_COUNTRIES = {"saudi arabia", "ksa", "egypt", "jordan", "kuwait", "qatar", "bahrain", "oman", "iraq",
                      "sudan", "yemen", "algeria", "libya", "syria", "palestine"}


def weekend_for(country: str) -> frozenset[int]:
    return FRI_SAT if (country or "").strip().lower() in _FRI_SAT_COUNTRIES else SAT_SUN


def is_business_day(d: date, weekend: frozenset[int] = SAT_SUN) -> bool:
    return d.weekday() not in weekend


def business_days_between(start: date, end: date, weekend: frozenset[int] = SAT_SUN) -> int:
    """Business days d with start < d <= end (0 when end <= start)."""
    if end <= start:
        return 0
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        n += is_business_day(d, weekend)
    return n


def add_business_days(start: date, n: int, weekend: frozenset[int] = SAT_SUN) -> date:
    d = start
    while n > 0:
        d += timedelta(days=1)
        if is_business_day(d, weekend):
            n -= 1
    return d


@dataclass
class SentRequest:
    kind: str  # initial | followup | reminder_1 | reminder_2
    sent_on: date
    to: str


@dataclass
class ProposedChase:
    kind: str
    created_on: date
    status: str = "pending"


@dataclass
class ChaseState:
    case_id: str
    status: str
    typical_days: int
    contact: str  # the institution's verification address
    alt_contact: str | None = None
    country: str = ""
    requests: list[SentRequest] = field(default_factory=list)
    proposed: list[ProposedChase] = field(default_factory=list)
    wait_until: date | None = None


@dataclass
class ChaseDue:
    case_id: str
    kind: ChaseKind
    stage: int
    to: str | None  # None for an escalation (a task for a person, not an email)
    cc: str | None
    anchor: date  # the date the clock runs from (last request, or the auto-reply's return date)
    due_on: date
    business_days_waited: int


@dataclass
class ChaseWait:
    case_id: str
    until: date


def anchor_request(reqs: list[SentRequest]) -> SentRequest | None:
    """The last request that was not itself a reminder: the clock runs from it."""
    real = [r for r in reqs if r.kind not in CHASE_KINDS]
    return max(real, key=lambda r: r.sent_on) if real else None


def next_chase(st: ChaseState, today: date) -> ChaseDue | ChaseWait | None:
    if st.status not in CHASABLE:
        return None
    first = anchor_request(st.requests)
    if first is None:
        return None
    weekend = weekend_for(st.country)
    t = max(1, st.typical_days)
    anchor, offset = first.sent_on, 0
    if st.status == "waiting_auto_reply" and st.wait_until is not None:
        if today < st.wait_until:
            return ChaseWait(st.case_id, st.wait_until)
        if st.wait_until > anchor:
            anchor, offset = st.wait_until, 1
    waited = business_days_between(anchor, today, weekend)
    stage = min(3, waited // t + offset)
    if stage < 1:
        return None
    done = {p.kind for p in st.proposed if p.created_on >= anchor}
    done |= {r.kind for r in st.requests if r.kind in CHASE_KINDS and r.sent_on >= anchor}
    if STAGES[stage] in done or any(STAGES[s] in done for s in range(stage + 1, 4)):
        return None
    contact = first.to or st.contact
    if stage == 1:
        to, cc = contact, None
    elif stage == 2:
        to, cc = (st.alt_contact, contact) if st.alt_contact and st.alt_contact != contact else (contact, None)
    else:
        to, cc = None, None
    due_on = add_business_days(anchor, max(0, (stage - offset) * t), weekend)
    return ChaseDue(st.case_id, STAGES[stage], stage, to, cc, anchor, due_on, waited)
