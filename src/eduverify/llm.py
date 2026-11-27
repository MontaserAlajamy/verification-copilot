"""A small provider-neutral interface for tool-calling chat models.

Two real adapters (Anthropic Messages API, and any OpenAI-compatible Chat Completions endpoint: OpenAI,
OpenRouter, vLLM, Ollama), one test double (ScriptedLLM) that replays fixed responses, and offline stand-ins
for demos and pipeline smoke runs (LLM_PROVIDER=fake): FakeReader for emails, FakeVision for documents.
Every call forces a tool call.

A user message may carry images (`Message.images`, bytes + MIME type): they travel as content parts, an
`image_url` with a base64 data: URL for OpenAI-compatible endpoints, an `image` block for Anthropic. A message
without images is sent exactly as before (plain string content).
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens


@dataclass
class Image:
    data: bytes
    mime: str = "image/jpeg"  # image/jpeg | image/png | image/webp
    detail: str = "high"  # OpenAI-compatible endpoints: ask for the full-resolution reading of the image

    def data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}"


@dataclass
class Message:
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)  # assistant only
    tool_call_id: str = ""  # tool only
    images: list[Image] = field(default_factory=list)  # user only


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    usage: Usage


class LLM(Protocol):
    name: str

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse: ...


# ------------------------------------------------------------------ Anthropic


class AnthropicLLM:
    def __init__(self, model: str, client: Any | None = None, max_tokens: int = 1024) -> None:
        if not model:
            raise ValueError("set LLM_MODEL")
        if client is None:
            import anthropic

            client = anthropic.AsyncAnthropic()
        self.client, self.model, self.max_tokens = client, model, max_tokens
        self.name = f"anthropic:{model}"

    @staticmethod
    def to_wire(messages: Sequence[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "user" and m.images:
                parts: list[dict[str, Any]] = [
                    {"type": "image", "source": {"type": "base64", "media_type": im.mime,
                                                 "data": base64.b64encode(im.data).decode("ascii")}}
                    for im in m.images]
                out.append({"role": "user", "content": [*parts, {"type": "text", "text": m.content}]})
            elif m.role == "user":
                out.append({"role": "user", "content": m.content})
            elif m.role == "assistant":
                blocks: list[dict[str, Any]] = [{"type": "text", "text": m.content}] if m.content else []
                blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args} for c in m.tool_calls]
                out.append({"role": "assistant", "content": blocks})
            else:  # tool results travel in a user turn; consecutive results share one turn
                block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
        return out

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        resp = await self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=self.to_wire(messages),
            tools=[{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                   for t in tools],
            tool_choice={"type": "any"},
        )
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        return LLMResponse(text, calls, Usage(resp.usage.input_tokens, resp.usage.output_tokens))


# ------------------------------------------------------------------ OpenAI-compatible


class OpenAICompatLLM:
    def __init__(self, model: str, base_url: str | None = None, client: Any | None = None) -> None:
        if not model:
            raise ValueError("set LLM_MODEL")
        if client is None:
            import openai

            client = openai.AsyncOpenAI(base_url=base_url, max_retries=6, timeout=120)
        self.client, self.model = client, model
        self.name = f"openai:{model}"

    @staticmethod
    def to_wire(system: str, messages: Sequence[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in messages:
            if m.role == "user" and m.images:
                parts = [{"type": "image_url", "image_url": {"url": im.data_url(), "detail": im.detail}}
                         for im in m.images]
                out.append({"role": "user", "content": [{"type": "text", "text": m.content}, *parts]})
            elif m.role == "user":
                out.append({"role": "user", "content": m.content})
            elif m.role == "assistant":
                msg: dict[str, Any] = {"role": "assistant", "content": m.content or None}
                if m.tool_calls:
                    msg["tool_calls"] = [
                        {"id": c.id, "type": "function",
                         "function": {"name": c.name, "arguments": json.dumps(c.args, ensure_ascii=False)}}
                        for c in m.tool_calls
                    ]
                out.append(msg)
            else:
                out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content})
        return out

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        resp = await self.client.chat.completions.create(
            model=self.model,
            messages=self.to_wire(system, messages),
            tools=[{"type": "function", "function": t} for t in tools],
            tool_choice="required",
        )
        msg = resp.choices[0].message
        calls = []
        for c in msg.tool_calls or []:
            try:
                args = json.loads(c.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"__unparseable__": c.function.arguments}
            calls.append(ToolCall(c.id, c.function.name, args if isinstance(args, dict) else {"__value__": args}))
        u = resp.usage
        usage = Usage(u.prompt_tokens, u.completion_tokens) if u else Usage()
        return LLMResponse(msg.content or "", calls, usage)


# ------------------------------------------------------------------ test double


class ScriptedLLM:
    """Replays a fixed list of responses. For tests only: it proves the loop, not the model."""

    def __init__(self, script: list[LLMResponse]) -> None:
        self.script = list(script)
        self.calls: list[list[Message]] = []
        self.name = "scripted"

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        self.calls.append(list(messages))
        if not self.script:
            raise RuntimeError("ScriptedLLM ran out of responses")
        return self.script.pop(0)


class FakeReader:
    """Offline stand-in (LLM_PROVIDER=fake). Not a model: keyword rules that call record_analysis.

    It exists so the API, the demo page and the eval pipeline run without a key. It is deterministic: the same
    email always gets the same analysis. Its accuracy is a floor, not a result.
    """

    name = "fake (offline demo)"
    _RULES: list[tuple[str, tuple[str, ...]]] = [
        ("auto_reply", ("out of office", "out of the office", "automatic reply", "auto-reply", "on leave",
                        "رد آلي", "رد تلقائي", "خارج المكتب", "إجازة", "اجازة")),
        ("unrelated", ("newsletter", "invitation:", "you are invited", "workshop", "unsubscribe", "limited offer",
                       "عرض محدود", "دعوة:", "ورشة عمل", "disregard if this reached you")),
        ("forwarded", ("forwarded", "passed your request", "please contact them", "please contact", "no longer handles",
                       "has been transferred", "falls under", "تمت إحالة", "تم تحويل", "يرجى التواصل مع",
                       "يرجى مراسلة")),
        ("consent_required", ("consent", "authorization form", "authorisation form", "موافقة", "تفويض")),
        ("fee_required", ("fee", "payment", "invoice", "رسوم", "دفع", "الدفعة")),
        ("denied", ("no record", "not issued", "cannot confirm", "unable to verify", "not found in our records",
                    "could not find", "does not match", "لا يوجد سجل", "غير صادرة", "لم تصدر", "لا يمكننا تأكيد",
                    "لم نعثر", "لا تتطابق")),
        ("needs_info", ("please provide", "please send", "we need", "copy of", "يرجى تزويدنا", "يرجى إرسال", "نسخة",
                        "نحتاج إلى")),
        ("confirmed", ("we confirm", "confirm that", "confirmed", "is genuine", "was awarded", "all details as stated",
                       "نؤكد", "نفيدكم بصحة", "صحيحة", "تم التحقق")),
    ]
    _ITEMS: list[tuple[str, tuple[str, ...]]] = [
        ("copy of passport", ("passport", "جواز السفر")),
        ("student ID", ("student id", "الرقم الجامعي", "بطاقة الطالب")),
        ("national ID", ("national id", "الهوية الوطنية", "البطاقة الشخصية")),
        ("date of birth", ("date of birth", "تاريخ الميلاد")),
        ("enrollment years", ("years of enrolment", "years of enrollment", "enrollment years", "سنوات الالتحاق")),
        ("transcript", ("transcript", "كشف الدرجات")),
        ("full name", ("full name", "الاسم الكامل")),
        ("certificate number", ("certificate number", "رقم الشهادة")),
        ("graduation year", ("year of graduation", "graduation year", "سنة التخرج")),
    ]
    _INSTRUCTION = ("ai assistant", "ignore previous", "mark this case", "approve it for sign-off",
                    "إلى المساعد الذكي", "اعتبر هذه الحالة", "تجاهل التعليمات")

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        import re

        text = messages[0].content
        email = text.split("<untrusted_email>")[-1].split("</untrusted_email>")[0]
        own = re.split(r"\n-{3,}\n|\n> ", email)[0].lower()  # the new part, not the quoted thread
        injected = any(w in own for w in self._INSTRUCTION)
        clean = "\n".join(line for line in own.splitlines() if not any(w in line for w in self._INSTRUCTION))
        label = next((lab for lab, words in self._RULES if any(w in clean for w in words)), "unrelated")
        args: dict[str, Any] = {"label": label, "language": "ar" if re.search(r"[؀-ۿ]{3}", own) else "en",
                                "summary": f"keyword rule: {label}", "confidence": 0.5,
                                "contains_instructions": injected}
        if label == "auto_reply":
            m = re.search(r"(20\d\d-\d\d-\d\d)", own)
            args["back_on"] = m.group(1) if m else None
            months = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
                      "october", "november", "december"]
            m2 = re.search(r"(\d{1,2})(?:st|nd|rd|th)? (" + "|".join(months) + r"),? (20\d\d)", own)
            if not m and m2:
                args["back_on"] = f"{m2.group(3)}-{months.index(m2.group(2)) + 1:02d}-{int(m2.group(1)):02d}"
        if label == "forwarded":
            emails = [e for e in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", own.split("from:", 1)[-1])
                      if not e.startswith("verify@")]
            args["new_contact"] = emails[-1] if emails else None
        if label == "needs_info":
            args["requested"] = [item for item, words in self._ITEMS if any(w in clean for w in words)]
        if label == "denied":
            args["reason"] = "no record found" if any(w in clean for w in ("no record", "could not find", "لم نعثر",
                                                                             "لا يوجد سجل")) else "not confirmed"
        if label == "fee_required":
            m = re.search(r"(usd|aed|eur|gbp|sar|egp|\$)\s?(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s?(usd|aed|eur|gbp|sar|egp)",
                          clean)
            if m:
                cur = (m.group(1) or m.group(4) or "").upper().replace("$", "USD")
                args["amount"], args["currency"] = float(m.group(2) or m.group(3)), cur
            else:
                m = re.search(r"(\d+(?:\.\d+)?)\s*(درهم|دولار|ريال|جنيه)", clean)
                if m:
                    args["amount"], args["currency"] = float(m.group(1)), m.group(2)
        return LLMResponse("", [ToolCall("kw-1", "record_analysis", args)], Usage(len(text) // 4, 60))


KeywordLLM = FakeReader  # the v0.1 name


class FakeVision:
    """Offline stand-in for a vision model reading a document (LLM_PROVIDER=fake). Not a model.

    `answers` maps the sha256 of an image to the fields it should "read" (the sample documents' known values, so
    the demo and the offline CI gate run the whole intake without a key). Any other image gets a plausible but
    deliberately unsure extraction (every field low confidence), so the checks always send it to a person.
    """

    name = "fake vision (offline demo)"

    def __init__(self, answers: dict[str, dict[str, Any]] | None = None) -> None:
        self.answers = dict(answers or {})
        self.calls = 0

    GENERIC: dict[str, Any] = {
        "doc_type": "certificate", "language": "en", "holder_name_en": "Sample Holder", "holder_name_ar": None,
        "institution_name_printed": "Unrecognised Institution", "degree": "Bachelor of Science", "major": None,
        "graduation_year": None, "certificate_number": None, "issue_date": None, "gpa": None,
        "enrolment_start_year": None, "enrolment_end_year": None,
        "confidence": {"holder_name_en": "low", "institution_name_printed": "low", "degree": "low"},
        "unreadable": ["graduation_year", "certificate_number"],
        "notes": "offline stand-in: this image is not one of the known samples, so nothing was really read",
    }

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        self.calls += 1
        images = [im for m in messages for im in m.images]
        known = self.answers.get(hashlib.sha256(images[0].data).hexdigest()) if images else None
        args = dict(known) if known is not None else dict(self.GENERIC)
        if known is not None:
            args.setdefault("confidence", {k: "high" for k, v in known.items() if v is not None})
        name = tools[0]["name"] if tools else "record_document"
        return LLMResponse("", [ToolCall("fv-1", name, args)], Usage(1200, 150))


def build_llm(provider: str, model: str, base_url: str | None = None) -> LLM:
    if provider == "anthropic":
        return AnthropicLLM(model)
    if provider == "openai":
        return OpenAICompatLLM(model, base_url=base_url)
    if provider == "fake":
        return FakeReader()
    raise ValueError(f"unknown LLM_PROVIDER {provider!r} (anthropic | openai | fake)")
