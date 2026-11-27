from __future__ import annotations

from datetime import date, timedelta

from eduverify.chaser import (
    FRI_SAT,
    SAT_SUN,
    ChaseDue,
    ChaseState,
    ChaseWait,
    ProposedChase,
    SentRequest,
    add_business_days,
    business_days_between,
    next_chase,
    weekend_for,
)

MON = date(2026, 11, 2)  # a Monday


def state(**kw) -> ChaseState:
    base = dict(case_id="EV-1", status="awaiting_reply", typical_days=5, contact="registrar@u.test",
                alt_contact="records@u.test", country="UAE", requests=[SentRequest("initial", MON, "registrar@u.test")])
    base.update(kw)
    return ChaseState(**base)


def walk(st: ChaseState, days: int, approve: bool = True) -> list[tuple[date, ChaseDue]]:
    """A fake clock: one call per calendar day, a person approving each proposal."""
    seen = []
    for i in range(1, days + 1):
        today = MON + timedelta(days=i)
        res = next_chase(st, today)
        if isinstance(res, ChaseDue):
            seen.append((today, res))
            st.proposed.append(ProposedChase(res.kind, today, "approved" if approve else "rejected"))
    return seen


def test_business_days():
    assert business_days_between(MON, MON + timedelta(days=7)) == 5
    assert business_days_between(MON, MON) == 0
    assert add_business_days(MON, 5) == date(2026, 11, 9)
    # Friday-Saturday weekend (Egypt): Mon -> next Mon spans Fri+Sat
    assert business_days_between(MON, MON + timedelta(days=7), FRI_SAT) == 5
    assert add_business_days(date(2026, 11, 5), 1, FRI_SAT) == date(2026, 11, 8)  # Thu + 1 -> Sun
    assert weekend_for("Egypt") == FRI_SAT and weekend_for("UAE") == SAT_SUN


def test_full_timeline_reminder_alt_contact_escalate():
    seen = walk(state(), 40)
    assert [(d.isoformat(), c.kind) for d, c in seen] == [
        ("2026-11-09", "reminder_1"), ("2026-11-16", "reminder_2"), ("2026-11-23", "escalate")]
    r1, r2, esc = (c for _, c in seen)
    assert r1.to == "registrar@u.test" and r1.cc is None
    assert r2.to == "records@u.test" and r2.cc == "registrar@u.test"
    assert esc.to is None and esc.business_days_waited == 15


def test_no_alt_contact_second_reminder_goes_to_the_same_contact():
    seen = walk(state(alt_contact=None), 20)
    assert seen[1][1].kind == "reminder_2" and seen[1][1].to == "registrar@u.test"


def test_nothing_before_one_typical_wait():
    st = state()
    for i in range(1, 7):
        assert next_chase(st, MON + timedelta(days=i)) is None


def test_rejected_stage_is_not_proposed_again():
    seen = walk(state(), 12, approve=False)
    assert [c.kind for _, c in seen] == ["reminder_1"]


def test_catch_up_proposes_the_highest_due_stage_only():
    res = next_chase(state(), MON + timedelta(days=15))
    assert isinstance(res, ChaseDue) and res.kind == "reminder_2"


def test_replied_case_is_not_chased():
    assert next_chase(state(status="needs_documents"), MON + timedelta(days=30)) is None
    assert next_chase(state(status="verified"), MON + timedelta(days=30)) is None


def test_auto_reply_waits_then_reminds_then_restarts_the_clock():
    st = state(status="waiting_auto_reply", wait_until=date(2026, 11, 20))
    assert isinstance(next_chase(st, date(2026, 11, 12)), ChaseWait)
    assert next_chase(st, date(2026, 11, 19)).until == date(2026, 11, 20)
    res = next_chase(st, date(2026, 11, 20))
    assert isinstance(res, ChaseDue) and res.kind == "reminder_1" and res.anchor == date(2026, 11, 20)
    st.proposed.append(ProposedChase("reminder_1", date(2026, 11, 20)))
    assert next_chase(st, date(2026, 11, 24)) is None
    res = next_chase(st, date(2026, 11, 27))  # +5 business days after the return date
    assert res.kind == "reminder_2"


def test_reminders_already_sent_count():
    st = state(requests=[SentRequest("initial", MON, "registrar@u.test"),
                         SentRequest("reminder_1", MON + timedelta(days=7), "registrar@u.test")])
    res = next_chase(st, MON + timedelta(days=8))
    assert res is None
    assert next_chase(st, MON + timedelta(days=14)).kind == "reminder_2"


def test_a_new_followup_restarts_the_clock():
    st = state(requests=[SentRequest("initial", MON, "registrar@u.test"),
                         SentRequest("followup", MON + timedelta(days=14), "alumni@u.test")])
    st.proposed.append(ProposedChase("reminder_1", MON + timedelta(days=7)))
    assert next_chase(st, MON + timedelta(days=15)) is None
    res = next_chase(st, MON + timedelta(days=21))
    assert res.kind == "reminder_1" and res.to == "alumni@u.test"


def test_weekend_of_the_institution_is_respected():
    thu = date(2026, 11, 5)
    eg = state(country="Egypt", typical_days=1, requests=[SentRequest("initial", thu, "registrar@u.test")])
    ae = state(country="UAE", typical_days=1, requests=[SentRequest("initial", thu, "registrar@u.test")])
    assert next_chase(eg, date(2026, 11, 6)) is None  # Friday is a weekend day in Egypt
    assert next_chase(eg, date(2026, 11, 8)).due_on == date(2026, 11, 8)  # Sunday is a working day
    assert next_chase(ae, date(2026, 11, 6)).due_on == date(2026, 11, 6)
