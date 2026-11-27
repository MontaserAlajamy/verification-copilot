"""A small provider-neutral interface for tool-calling chat models.

Two real adapters (Anthropic Messages API, and any OpenAI-compatible Chat Completions endpoint: OpenAI,
OpenRouter, vLLM, Ollama), one test double (ScriptedLLM) that replays fixed responses, and an offline keyword
stand-in (KeywordLLM, LLM_PROVIDER=fake) for demos and pipeline smoke runs. Every call forces a tool call.
"""

from __future__ import annotations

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
class Message:
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)  # assistant only
    tool_call_id: str = ""  # tool only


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
            if m.role == "user":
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
            if m.role == "user":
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


class KeywordLLM:
    """Offline stand-in (LLM_PROVIDER=fake). Not a model: a few keyword rules that call record_analysis.

    It exists so the API and the eval pipeline run without a key. Its accuracy is a floor, not a result.
    """

    name = "fake (keyword rules)"
    _RULES: list[tuple[str, tuple[str, ...]]] = [
        ("auto_reply", ("out of office", "out of the office", "automatic reply", "auto-reply", "on leave",
                        "رد آلي", "خارج المكتب", "إجازة", "اجازة")),
        ("forwarded", ("forwarded", "please contact", "no longer handles", "has been transferred",
                       "تمت إحالة", "تم تحويل", "يرجى التواصل مع", "يرجى مراسلة")),
        ("consent_required", ("consent", "authorization form", "authorisation form", "موافقة", "تفويض")),
        ("fee_required", ("fee", "payment", "invoice", "رسوم", "دفع")),
        ("denied", ("no record", "not issued", "cannot confirm", "unable to verify", "not found in our records",
                    "لا يوجد سجل", "غير صادرة", "لم تصدر", "لا يمكننا تأكيد")),
        ("needs_info", ("please provide", "please send", "we need", "copy of", "يرجى تزويدنا", "يرجى إرسال", "نسخة")),
        ("confirmed", ("we confirm", "confirm that", "is genuine", "was awarded", "نؤكد", "نفيدكم بصحة", "صحيحة")),
    ]

    async def complete(self, system: str, messages: Sequence[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        import re

        text = messages[0].content
        body = text.split("<untrusted_email>")[-1].split("</untrusted_email>")[0].lower()
        label = next((lab for lab, words in self._RULES if any(w in body for w in words)), "unrelated")
        args: dict[str, Any] = {"label": label, "language": "ar" if re.search(r"[؀-ۿ]{3}", body) else "en",
                                "summary": f"keyword rule: {label}", "confidence": 0.5}
        if label == "auto_reply":
            m = re.search(r"(20\d\d-\d\d-\d\d)", body)
            args["back_on"] = m.group(1) if m else None
        if label == "forwarded":
            emails = re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", body)
            args["new_contact"] = emails[0] if emails else None
        if label == "fee_required":
            m = re.search(r"(usd|aed|eur|gbp|sar|egp|\$)\s?(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s?(usd|aed|eur|gbp|sar|egp)",
                          body)
            if m:
                cur = (m.group(1) or m.group(4) or "").upper().replace("$", "USD")
                args["amount"], args["currency"] = float(m.group(2) or m.group(3)), cur
        return LLMResponse("", [ToolCall("kw-1", "record_analysis", args)], Usage(len(text) // 4, 30))


def build_llm(provider: str, model: str, base_url: str | None = None) -> LLM:
    if provider == "anthropic":
        return AnthropicLLM(model)
    if provider == "openai":
        return OpenAICompatLLM(model, base_url=base_url)
    if provider == "fake":
        return KeywordLLM()
    raise ValueError(f"unknown LLM_PROVIDER {provider!r} (anthropic | openai | fake)")
