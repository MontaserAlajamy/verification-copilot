from __future__ import annotations

from datetime import date

import pytest

from eduverify.policy import CASE_STATUS, decide
from eduverify.seed import case_from, institution_from, read_json_list

from .conftest import FIXTURES

INST = institution_from(read_json_list(FIXTURES / "institutions.json")[0])
CASE = case_from(read_json_list(FIXTURES / "cases.json")[0])[0]
GOOD = "registrar@sandpiper.edu.test"


@pytest.mark.parametrize("label,details,expected", [
    ("confirmed", {}, "ready_for_signoff"),
    ("denied", {"reason": "no record"}, "human_review_denial"),
    ("needs_info", {"requested": ["passport"]}, "send_requested_documents"),
    ("consent_required", {}, "send_consent_form"),
    ("fee_required", {"amount": 100, "currency": "USD"}, "approve_fee_payment"),
    ("forwarded", {"new_contact": "alumni@sandpiper.edu.test"}, "resend_to_new_contact"),
    ("auto_reply", {"back_on": "2026-12-03"}, "wait_until"),
    ("unrelated", {}, "ignore"),
    (None, {}, "needs_person"),
])
def test_every_label(label, details, expected):
    d = decide(label, details, GOOD, CASE, INST)
    assert d.next_action == expected
    if expected not in ("ignore",):
        assert expected in CASE_STATUS


def test_confirmed_from_alt_contact_domain_is_ok():
    assert decide("confirmed", {}, "records@sandpiper.edu.test", CASE, INST).next_action == "ready_for_signoff"


@pytest.mark.parametrize("sender", ["registrar@sandpiper-records.example", "Registrar <x@gmail.example>", "",
                                    "registrar@sandpiper.edu.test.evil.example"])
def test_confirmed_from_wrong_domain_goes_to_a_person(sender):
    d = decide("confirmed", {}, sender, CASE, INST)
    assert d.next_action == "human_review_denial"
    assert "not from a domain on file" in d.reason


def test_confirmed_without_a_case_is_never_signoff():
    assert decide("confirmed", {}, GOOD, None, INST).next_action == "human_review_denial"


def test_auto_reply_waits_until_back_on_or_default():
    assert decide("auto_reply", {"back_on": "2026-12-03"}, GOOD, CASE, INST).wait_until == date(2026, 12, 3)
    d = decide("auto_reply", {"back_on": None}, GOOD, CASE, INST, default_wait=date(2026, 12, 9))
    assert d.wait_until == date(2026, 12, 9)


def test_fee_carries_fee_on_file():
    d = decide("fee_required", {"amount": 150, "currency": "AED"}, GOOD, CASE, INST)
    assert d.facts == {"amount": 150, "currency": "AED", "fee_aed_on_file": 200}


def test_policy_has_no_verified_outcome():
    assert "verified" not in CASE_STATUS.values()
