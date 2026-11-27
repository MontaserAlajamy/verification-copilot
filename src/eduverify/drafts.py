"""Draft the follow-up emails. A template guarantees the facts; a model may only polish the wording.

Every email draft carries the case reference, the holder's name in English and Arabic, the certificate number,
the degree and the graduation year. If a model polish drops any of them, the template text is kept.

There is no send function anywhere in this project (v0.1). A draft becomes an Action with status `pending`;
a person approves, edits or rejects it, and sends approved emails from their own mailbox.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from .db import Case, Institution
from .llm import LLM, Message

Lang = Literal["en", "ar"]
SENDER = "Verification Team <verify@eduverify.example.org>"

ARAB_COUNTRIES = {
    "uae", "united arab emirates", "saudi arabia", "ksa", "egypt", "jordan", "kuwait", "qatar", "bahrain", "oman",
    "iraq", "sudan", "yemen", "lebanon", "syria", "palestine", "libya", "tunisia", "algeria", "morocco",
    "mauritania", "somalia", "djibouti", "comoros",
}

EMAIL_KINDS = {"reminder_1", "reminder_2", "send_requested_documents", "send_consent_form", "resend_to_new_contact",
               "approve_fee_payment"}


def language_for(inst: Institution | None) -> Lang:
    return "ar" if inst is not None and (inst.country or "").strip().lower() in ARAB_COUNTRIES else "en"


@dataclass
class Draft:
    to: str | None
    cc: str | None
    subject: str
    body: str
    language: Lang
    polished: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def required_fields(case: Case) -> list[str]:
    vals = [case.id, case.holder_name_en, case.holder_name_ar, case.certificate_number, case.degree,
            str(case.graduation_year or "")]
    return [v for v in vals if v]


def missing_fields(text: str, case: Case) -> list[str]:
    return [v for v in required_fields(case) if v not in text]


def _facts_block(case: Case, lang: Lang) -> str:
    year = case.graduation_year or ""
    if lang == "ar":
        return (f"رقم المرجع: {case.id}\n"
                f"اسم الخريج: {case.holder_name_ar} ({case.holder_name_en})\n"
                f"رقم الشهادة: {case.certificate_number}\n"
                f"الدرجة العلمية: {case.degree}" + (f" - {case.major}" if case.major else "") + "\n"
                f"سنة التخرج: {year}")
    return (f"Reference: {case.id}\n"
            f"Graduate: {case.holder_name_en} ({case.holder_name_ar})\n"
            f"Certificate number: {case.certificate_number}\n"
            f"Degree: {case.degree}" + (f", {case.major}" if case.major else "") + "\n"
            f"Graduation year: {year}")


_EN = {
    "reminder_1": ("Reminder: degree verification request",
                   "We wrote to you on {sent_on} to ask you to verify the degree below and have not yet received an "
                   "answer. We would be grateful if you could confirm whether this certificate was issued by "
                   "{inst}."),
    "reminder_2": ("Second reminder: degree verification request",
                   "We are following up on our request of {sent_on}, which is still open. We are writing to you as "
                   "the alternate contact for {inst}; if another office handles verifications, please let us know "
                   "who to contact."),
    "send_requested_documents": ("Documents for degree verification",
                                 "Thank you for your reply. As requested, please find attached: {requested}. "
                                 "Please let us know if anything else is needed to complete the verification."),
    "send_consent_form": ("Signed consent form for degree verification",
                          "Thank you for your reply. Please find attached the graduate's signed consent form "
                          "authorising {inst} to verify the degree below."),
    "resend_to_new_contact": ("Degree verification request",
                              "Our request was forwarded to you by {inst}. Could you please confirm whether the "
                              "certificate below was issued by your institution?"),
    "approve_fee_payment": ("Verification fee",
                            "Thank you for your reply. We will arrange the verification fee of {amount} and send the "
                            "proof of payment. Please go ahead with the verification of the degree below."),
}
_AR = {
    "reminder_1": ("تذكير: طلب التحقق من شهادة",
                   "أرسلنا إليكم بتاريخ {sent_on} طلبًا للتحقق من الشهادة المذكورة أدناه ولم يصلنا رد بعد. نرجو "
                   "التكرم بتأكيد ما إذا كانت هذه الشهادة صادرة عن {inst}."),
    "reminder_2": ("تذكير ثانٍ: طلب التحقق من شهادة",
                   "نتابع طلبنا المرسل بتاريخ {sent_on} والذي ما زال قائمًا. نكتب إليكم بصفتكم جهة الاتصال البديلة "
                   "لدى {inst}، وإن كان مكتب آخر يتولى التحقق نرجو إفادتنا بجهة الاتصال الصحيحة."),
    "send_requested_documents": ("مستندات طلب التحقق من الشهادة",
                                 "نشكركم على ردكم. نرفق لكم حسب الطلب: {requested}. نرجو إبلاغنا إن احتجتم أي "
                                 "شيء آخر لإتمام التحقق."),
    "send_consent_form": ("نموذج الموافقة الموقّع لطلب التحقق",
                          "نشكركم على ردكم. نرفق لكم نموذج موافقة الخريج الموقّع الذي يفوّض {inst} بالتحقق من "
                          "الشهادة المذكورة أدناه."),
    "resend_to_new_contact": ("طلب التحقق من شهادة",
                              "تمت إحالة طلبنا إليكم من {inst}. نرجو التكرم بتأكيد ما إذا كانت الشهادة المذكورة "
                              "أدناه صادرة عن مؤسستكم."),
    "approve_fee_payment": ("رسوم التحقق",
                            "نشكركم على ردكم. سنقوم بسداد رسوم التحقق البالغة {amount} وإرسال إثبات الدفع. نرجو "
                            "المتابعة في التحقق من الشهادة المذكورة أدناه."),
}
_CLOSE = {"en": "Kind regards,\nVerification Team", "ar": "مع خالص الشكر والتقدير،\nفريق التحقق"}
_GREET = {"en": "Dear Registrar,", "ar": "حضرة المسجل المحترم،"}


def template_draft(kind: str, case: Case, inst: Institution | None, to: str | None, cc: str | None = None,
                   facts: dict[str, Any] | None = None, lang: Lang | None = None) -> Draft:
    if kind not in EMAIL_KINDS:
        raise ValueError(f"no email template for {kind!r}")
    lang = lang or language_for(inst)
    facts = facts or {}
    table = _AR if lang == "ar" else _EN
    subject, para = table[kind]
    requested = facts.get("requested") or []
    amount = facts.get("amount")
    fill = {
        "inst": (inst.name_ar or inst.name_en) if (inst and lang == "ar") else (inst.name_en if inst else ""),
        "sent_on": facts.get("sent_on", ""),
        "requested": ("، ".join(requested) if lang == "ar" else ", ".join(requested)) or
                     ("المستندات المطلوبة" if lang == "ar" else "the requested documents"),
        "amount": f"{amount:g} {facts.get('currency') or ''}".strip() if isinstance(amount, int | float)
        else ("المطلوبة" if lang == "ar" else "you indicated"),
    }
    body = "\n\n".join([_GREET[lang], para.format(**fill), _facts_block(case, lang), _CLOSE[lang]])
    return Draft(to, cc, f"{subject} - Ref {case.id}", body, lang)


class PolishArgs(BaseModel):
    subject: str = Field(min_length=3, max_length=300)
    body: str = Field(min_length=20, max_length=6000)


POLISH_TOOL = {"name": "record_draft", "description": "Return the polished email.",
               "parameters": PolishArgs.model_json_schema()}
POLISH_PROMPT = """You polish short, formal emails from an education verification team to a university registrar.
Keep the language of the draft (English or Arabic). Keep every fact exactly: the reference, names, certificate
number, degree and year must stay word for word. Do not add facts, promises or links. Call record_draft once."""


async def polish(llm: LLM, draft: Draft, case: Case) -> Draft:
    """Model-polished wording, or the template unchanged if the model drops a required field or fails."""
    try:
        resp = await llm.complete(POLISH_PROMPT, [Message("user", json.dumps(
            {"subject": draft.subject, "body": draft.body}, ensure_ascii=False))], [POLISH_TOOL])
        call = next(c for c in resp.tool_calls if c.name == "record_draft")
        out = PolishArgs.model_validate(call.args)
    except Exception:  # any failure keeps the template
        return draft
    if missing_fields(out.body, case) or case.id not in out.subject:
        return draft
    return Draft(draft.to, draft.cc, out.subject, out.body, draft.language, polished=True)


def escalation_task(case: Case, inst: Institution | None, waited: int) -> dict[str, Any]:
    name = inst.name_en if inst else "the institution"
    return {"task": "call_registrar",
            "text": f"Call the registrar at {name} about {case.id} ({case.holder_name_en}, certificate "
                    f"{case.certificate_number}): no answer after {waited} business days and two reminders.",
            "contacts": [c for c in ((inst.verification_email, inst.alt_contact_email) if inst else ()) if c]}
