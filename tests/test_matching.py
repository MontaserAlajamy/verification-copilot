from __future__ import annotations

import pytest

from eduverify.matching import ar_tokens, en_tokens, match_email, name_score, norm_ar, references_in
from eduverify.seed import case_from, institution_from, read_json_list

from .conftest import FIXTURES

INSTS = [institution_from(d) for d in read_json_list(FIXTURES / "institutions.json")]
CASES = [case_from(d)[0] for d in read_json_list(FIXTURES / "cases.json")]


def m(sender, subject, body=""):
    return match_email(sender, subject, body, CASES, INSTS)


def test_reference_in_subject_wins():
    r = m("someone@anywhere.example", "Re: Ref EV-2026-0102", "about Emily Carter")
    assert (r.case_id, r.method) == ("EV-2026-0102", "reference")
    assert r.confidence > 0.9


def test_reference_variants_and_arabic_digits():
    assert references_in("ref ev 2026 0101") == ["EV-2026-0101"]
    assert references_in("المرجع EV-٢٠٢٦-٠١٠٣") == ["EV-2026-0103"]


def test_unknown_reference_is_not_a_match():
    r = m("x@nowhere.example", "Ref EV-2026-9999", "hello")
    assert r.case_id is None and r.method == "none"


def test_certificate_number_ignores_spacing_and_punctuation():
    r = m("verify@nilebend.edu.test", "شهادة رقم", "بخصوص الشهادة رقم No 558120-2018 نفيدكم")
    assert (r.case_id, r.method) == ("EV-2026-0103", "certificate")


@pytest.mark.parametrize("written", [
    "Muhammad Al Hassan Abdulrahman", "Mohammed El-Hassan Abd al-Rahman", "MOHAMED ALHASSAN ABDEL RAHMAN",
    "Mohamed Abdelrahman",  # middle name left out
])
def test_english_name_variants(written):
    r = m("registrar@sandpiper.edu.test", "Verification", f"Regarding {written}, we need his student ID.")
    assert (r.case_id, r.method) == ("EV-2026-0101", "name")


@pytest.mark.parametrize("written", ["محمد الحسن عبد الرحمن", "مُحَمَّد حسن عبدالرحمن", "محمد عبد الرحمن"])
def test_arabic_name_variants(written):
    r = m("records@sandpiper.edu.test", "طلب تحقق", f"بخصوص الخريج {written} نرجو تزويدنا بنسخة من الجواز")
    assert r.case_id == "EV-2026-0101"


def test_arabic_normalisation():
    assert norm_ar("فاطِمَة") == norm_ar("فاطمه")
    assert norm_ar("إبراهيم") == norm_ar("ابراهيم")
    assert ar_tokens("مصطفى") == ar_tokens("مصطفي")
    assert en_tokens("Youssef") == en_tokens("Yusuf")
    assert en_tokens("Leila") == en_tokens("Layla")


def test_name_needs_first_and_last():
    assert name_score("Fatima Yousef", en_tokens("Fatima Ahmed")) < 0.6


def test_name_restricted_to_sender_institution():
    # Emily Carter's case is at Harrowgate; a Sandpiper address writing about her does not match it
    r = m("registrar@sandpiper.edu.test", "Verification", "About Emily Carter")
    assert r.case_id is None


def test_ambiguous_names_abstain_with_candidates():
    # two Omar Khal(e|i)d cases at Nile Bend: no forced pick, both are candidates
    r = m("verify@nilebend.edu.test", "Verification", "Regarding Omar Khaled, please send the consent form.")
    assert r.case_id is None and r.ambiguous
    assert {c.case_id for c in r.candidates} >= {"EV-2026-0103", "EV-2026-0104"}


def test_unrelated_email_abstains():
    r = m("news@sandpiper.edu.test", "Alumni newsletter", "Our spring gala is next week.")
    assert r.case_id is None and not r.candidates


def test_unknown_domain_named_institution_scores_lower():
    r = m("office@freemail.example", "Verification", "Harrowgate College confirms Emily Carter graduated.")
    assert r.case_id == "EV-2026-0105" or r.ambiguous
    assert r.confidence < 0.99
