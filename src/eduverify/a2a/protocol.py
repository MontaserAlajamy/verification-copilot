"""A faithful minimal subset of the Agent2Agent (A2A) protocol, JSON-RPC 2.0 binding.

Spec: https://a2a-protocol.org/latest/specification/ . What is implemented:

- Agent cards (`/.well-known/agent-card.json`): name, description, url, version, protocolVersion,
  preferredTransport "JSONRPC", supportedInterfaces, capabilities, default input/output modes, skills.
- Methods: `message/send`, `tasks/get`, `tasks/cancel` (the 0.3 names) and their 1.0 names `SendMessage`,
  `GetTask`, `CancelTask`. `message/stream` / `SendStreamingMessage` answer UnsupportedOperationError (the cards
  say streaming: false).
- Message {role, parts, messageId, taskId?, contextId?, metadata?}; parts text / data / file (bytes as base64).
- Task {id, contextId, status {state, message?, timestamp}, artifacts [{artifactId, name, parts}], history}.
- States: submitted, working, input-required, completed, failed, canceled, rejected. A client that sends the
  header `A2A-Version: 1.0` gets the 1.0 enum names (TASK_STATE_COMPLETED ...) and no `kind` discriminators.
- Errors: the JSON-RPC ones (-32700, -32600, -32601, -32602, -32603) and TaskNotFound (-32001),
  TaskNotCancelable (-32002), UnsupportedOperation (-32004), ContentTypeNotSupported (-32005).

A task is processed synchronously inside message/send (blocking), so the answer is the task in its final or
interrupted state. A task in `input-required` continues when the client sends a message with the same taskId.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

PROTOCOL_VERSION = "0.3.0"

SUBMITTED, WORKING, INPUT_REQUIRED = "submitted", "working", "input-required"
COMPLETED, FAILED, CANCELED, REJECTED = "completed", "failed", "canceled", "rejected"
STATES = (SUBMITTED, WORKING, INPUT_REQUIRED, COMPLETED, FAILED, CANCELED, REJECTED)
TERMINAL = {COMPLETED, FAILED, CANCELED, REJECTED}
V1_STATE = {s: "TASK_STATE_" + s.upper().replace("-", "_") for s in STATES}

# JSON-RPC 2.0 + A2A error codes
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
TASK_NOT_FOUND, TASK_NOT_CANCELABLE, UNSUPPORTED_OPERATION, CONTENT_TYPE_NOT_SUPPORTED = -32001, -32002, -32004, -32005

METHODS = {"message/send": "send", "SendMessage": "send", "tasks/get": "get", "GetTask": "get",
           "tasks/cancel": "cancel", "CancelTask": "cancel"}
UNSUPPORTED = {"message/stream", "SendStreamingMessage", "tasks/resubscribe", "SubscribeToTask",
               "tasks/pushNotificationConfig/set", "tasks/pushNotificationConfig/get", "ListTasks", "tasks/list"}


class A2AError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            d["data"] = self.data
        return d


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def new_id() -> str:
    return str(uuid.uuid4())


# ------------------------------------------------------------------ parts and messages


def text_part(text: str) -> dict[str, Any]:
    return {"kind": "text", "text": text}


def data_part(data: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "data", "data": data}


def file_part(data: bytes, mime: str, name: str = "") -> dict[str, Any]:
    return {"kind": "file", "file": {"bytes": base64.b64encode(data).decode(), "mimeType": mime, "name": name}}


def message(role: str, parts: list[dict[str, Any]], task_id: str | None = None,
            context_id: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    m: dict[str, Any] = {"kind": "message", "role": role, "parts": parts, "messageId": new_id()}
    if task_id:
        m["taskId"] = task_id
    if context_id:
        m["contextId"] = context_id
    if metadata:
        m["metadata"] = metadata
    return m


def part_kind(p: dict[str, Any]) -> str:
    """0.3 parts carry `kind`; 1.0 parts are told apart by their member (text / data / file|raw|url)."""
    if p.get("kind"):
        return str(p["kind"])
    for k in ("text", "data"):
        if k in p:
            return k
    if any(k in p for k in ("file", "raw", "url")):
        return "file"
    return ""


def message_data(msg: dict[str, Any]) -> dict[str, Any]:
    """All data parts of a message merged (later parts win), plus any text under "text"."""
    out: dict[str, Any] = {}
    texts = []
    for p in msg.get("parts") or []:
        k = part_kind(p)
        if k == "data" and isinstance(p.get("data"), dict):
            out.update(p["data"])
        elif k == "text":
            texts.append(str(p.get("text", "")))
    if texts:
        out.setdefault("text", "\n".join(texts))
    return out


def message_files(msg: dict[str, Any]) -> list[tuple[bytes, str, str]]:
    """(bytes, mime, name) for every file part sent inline. A file by URI is not fetched: ContentTypeNotSupported."""
    out = []
    for p in msg.get("parts") or []:
        if part_kind(p) != "file":
            continue
        f = p.get("file") if isinstance(p.get("file"), dict) else p
        raw = f.get("bytes") or f.get("raw")
        if not raw:
            raise A2AError(CONTENT_TYPE_NOT_SUPPORTED, "only inline file bytes are accepted (no file URIs)")
        try:
            data = base64.b64decode(raw, validate=True)
        except (ValueError, TypeError) as e:
            raise A2AError(INVALID_PARAMS, "file bytes are not valid base64") from e
        out.append((data, f.get("mimeType") or f.get("mediaType") or "", f.get("name") or f.get("filename") or ""))
    return out


def validate_message(msg: Any) -> dict[str, Any]:
    if not isinstance(msg, dict):
        raise A2AError(INVALID_PARAMS, "params.message is required")
    if msg.get("role") not in ("user", "agent", "ROLE_USER", "ROLE_AGENT"):
        raise A2AError(INVALID_PARAMS, "message.role must be 'user' or 'agent'")
    parts = msg.get("parts")
    if not isinstance(parts, list) or not parts or not all(isinstance(p, dict) and part_kind(p) for p in parts):
        raise A2AError(INVALID_PARAMS, "message.parts must be a non-empty list of text, data or file parts")
    msg.setdefault("messageId", new_id())
    return msg


# ------------------------------------------------------------------ tasks


@dataclass
class Task:
    id: str
    context_id: str
    agent: str
    state: str = SUBMITTED
    status_message: dict[str, Any] | None = None
    timestamp: str = field(default_factory=now_iso)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    owner: str | None = None
    transitions: list[str] = field(default_factory=list)

    def set(self, state: str, text: str | None = None) -> None:
        if state not in STATES:
            raise ValueError(state)
        self.state, self.timestamp = state, now_iso()
        self.status_message = message("agent", [text_part(text)], self.id, self.context_id) if text else None
        self.transitions.append(state)

    def add_artifact(self, name: str, data: dict[str, Any], description: str = "") -> None:
        art = {"artifactId": new_id(), "name": name, "parts": [data_part(data)]}
        if description:
            art["description"] = description
        self.artifacts.append(art)

    def artifact(self, name: str) -> dict[str, Any] | None:
        for a in reversed(self.artifacts):
            if a.get("name") == name:
                return a["parts"][0]["data"]
        return None

    def to_wire(self, version: str = PROTOCOL_VERSION, history_length: int | None = None) -> dict[str, Any]:
        v1 = version.startswith("1")
        status: dict[str, Any] = {"state": V1_STATE[self.state] if v1 else self.state, "timestamp": self.timestamp}
        if self.status_message:
            status["message"] = self.status_message
        hist = self.history if history_length is None else self.history[-history_length:] if history_length else []
        out: dict[str, Any] = {"id": self.id, "contextId": self.context_id, "status": status,
                               "artifacts": self.artifacts, "history": hist,
                               "metadata": {**self.metadata, "agent": self.agent, "transitions": self.transitions}}
        if not v1:
            out["kind"] = "task"
        return strip_kinds(out) if v1 else out


def strip_kinds(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: strip_kinds(v) for k, v in obj.items() if k != "kind"}
    if isinstance(obj, list):
        return [strip_kinds(v) for v in obj]
    return obj


class TaskStore:
    """In-memory tasks (a process restart forgets them: every hop is also on the case timeline in the database)."""

    def __init__(self, max_tasks: int = 5000) -> None:
        self.tasks: dict[str, Task] = {}
        self.max_tasks = max_tasks

    def create(self, agent: str, context_id: str | None = None, owner: str | None = None) -> Task:
        if len(self.tasks) >= self.max_tasks:  # drop the oldest finished ones
            for tid in [t.id for t in self.tasks.values() if t.state in TERMINAL][: self.max_tasks // 5 or 1]:
                del self.tasks[tid]
        t = Task(new_id(), context_id or new_id(), agent, owner=owner)
        t.transitions.append(SUBMITTED)
        self.tasks[t.id] = t
        return t

    def get(self, task_id: str, owner: str | None = None, agent: str | None = None) -> Task:
        t = self.tasks.get(task_id)
        if t is None or t.owner != owner or (agent is not None and t.agent != agent):
            raise A2AError(TASK_NOT_FOUND, "Task not found", {"taskId": task_id})
        return t


# ------------------------------------------------------------------ agent cards


@dataclass
class Skill:
    id: str
    name: str
    description: str
    tags: list[str]
    examples: list[str] = field(default_factory=list)
    input_modes: list[str] = field(default_factory=lambda: ["application/json"])
    output_modes: list[str] = field(default_factory=lambda: ["application/json"])

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "description": self.description, "tags": self.tags,
                "examples": self.examples, "inputModes": self.input_modes, "outputModes": self.output_modes}


def agent_card(name: str, description: str, url: str, version: str, skills: list[Skill],
               input_modes: list[str] | None = None) -> dict[str, Any]:
    return {"protocolVersion": PROTOCOL_VERSION, "name": name, "description": description, "url": url,
            "preferredTransport": "JSONRPC",
            "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC", "protocolVersion": PROTOCOL_VERSION}],
            "provider": {"organization": "eduverify-agent (synthetic demo)", "url": "https://example.org"},
            "version": version,
            "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": True},
            "defaultInputModes": input_modes or ["application/json"], "defaultOutputModes": ["application/json"],
            "skills": [s.as_dict() for s in skills]}


# ------------------------------------------------------------------ JSON-RPC 2.0 dispatch

Handler = Callable[[str, dict[str, Any], str | None], Awaitable[Any]]  # (op, params, owner) -> result


def rpc_error(req_id: Any, err: A2AError) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": err.as_dict()}


async def dispatch(payload: Any, handler: Handler, owner: str | None = None) -> dict[str, Any]:
    """One JSON-RPC request object -> one response object (batches are not part of A2A)."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
        rid = payload.get("id") if isinstance(payload, dict) else None
        return rpc_error(rid, A2AError(INVALID_REQUEST, "Invalid Request: a JSON-RPC 2.0 object is required"))
    rid, method = payload.get("id"), payload["method"]
    if rid is not None and not isinstance(rid, str | int):
        return rpc_error(None, A2AError(INVALID_REQUEST, "Invalid Request: id must be a string or number"))
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return rpc_error(rid, A2AError(INVALID_PARAMS, "params must be an object"))
    if method in UNSUPPORTED:
        return rpc_error(rid, A2AError(UNSUPPORTED_OPERATION, f"{method} is not supported by this agent"))
    op = METHODS.get(method)
    if op is None:
        return rpc_error(rid, A2AError(METHOD_NOT_FOUND, f"Method not found: {method}"))
    try:
        result = await handler(op, params, owner)
    except A2AError as e:
        return rpc_error(rid, e)
    except Exception as e:  # an agent bug is an internal error, not a crashed server
        return rpc_error(rid, A2AError(INTERNAL_ERROR, f"Internal error: {type(e).__name__}"))
    return {"jsonrpc": "2.0", "id": rid, "result": result}
