"""MCP server: the copilot's tools for Claude Desktop or any MCP client (official `mcp` SDK, MCPServer, the
successor of FastMCP).

  find_case(query)                 a reference, certificate number or holder name (EN/AR) -> minimal case fields
  case_timeline(case_id)           the case, its timeline, proposals and documents
  chase_due(today?)                reminders, alternate contacts and escalations due (proposals only)
  read_reply(sender, subject, body) matcher + reader + policy -> analysis and the proposed next action; stores
                                   nothing, sends nothing
  propose_followup(case_id)        a follow-up draft as a pending Action for a person to approve
  resolve_institution(name)        which institution a name is (knowledge graph when present, else aliases)

Read only, except propose_followup, which creates a pending draft. Nothing here sends email or verifies a degree.

  python -m eduverify.mcp_server                       stdio (Claude Desktop)
  python -m eduverify.mcp_server --http [--port 8765]  streamable HTTP at http://127.0.0.1:8765/mcp

The database, model and data come from the same environment as the API (DATABASE_URL, LLM_PROVIDER, LLM_MODEL,
OPENAI_BASE_URL, DATA_DIR); the default is a local SQLite file seeded with the synthetic data and the offline
keyword reader.
"""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import __version__, seed
from .a2a import skills as ops
from .config import Settings
from .db import create_schema, make_engine, make_sessionmaker
from .llm import LLM, build_llm
from .reader import EmailIn

INSTRUCTIONS = """Education verification copilot (synthetic data). Use find_case to locate a case, case_timeline
to see its history, chase_due for what needs chasing, read_reply to analyse an institution's email before anyone
acts on it, propose_followup to put a draft in the approval queue, resolve_institution for institution names.
The AI proposes; a person approves every send and every verification. No tool sends email or verifies a degree."""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITES_DRAFT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                               open_world_hint=False)


def build_server(sessions: async_sessionmaker | Callable[[], async_sessionmaker], llm: LLM | Callable[[], LLM],
                 threshold: float = 0.85, lifespan: Any = None) -> MCPServer:
    """`sessions` / `llm` may be callables, resolved at the first tool call (the CLI opens the database in the
    server's lifespan)."""

    def db() -> async_sessionmaker:
        return sessions() if callable(sessions) and not isinstance(sessions, async_sessionmaker) else sessions

    def model() -> LLM:
        return llm() if callable(llm) and not hasattr(llm, "complete") else llm  # type: ignore[return-value]

    mcp = MCPServer("eduverify", instructions=INSTRUCTIONS, version=__version__, lifespan=lifespan)

    @mcp.tool(annotations=READ_ONLY)
    async def find_case(query: str) -> dict[str, Any]:
        """Find verification cases by our reference (EV-2026-0001), a certificate number, or the holder's name in
        English or Arabic. Returns minimal fields: case id, holder names, institution, degree, year, status."""
        async with db()() as s:
            return {"query": query, "cases": await ops.find_case(s, query)}

    @mcp.tool(annotations=READ_ONLY)
    async def case_timeline(case_id: str) -> dict[str, Any]:
        """A case's status, timeline (requests, replies, proposals, decisions, documents) and pending actions."""
        async with db()() as s:
            out = await ops.case_timeline(s, case_id)
        return out if out is not None else {"error": "case not found", "case_id": case_id}

    @mcp.tool(annotations=READ_ONLY)
    async def chase_due(today: str | None = None) -> dict[str, Any]:
        """What needs chasing on a day (ISO date, default today): first and second reminders, the alternate
        contact, "call the registrar" escalations, with drafts. Proposals only: nothing is stored or sent."""
        async with db()() as s:
            return await ops.chase_due(s, date.fromisoformat(today) if today else None)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False,
                                          open_world_hint=False))
    async def read_reply(sender: str, subject: str, body: str) -> dict[str, Any]:
        """Analyse an institution's reply email: match it to a case (reference, certificate number, name), classify
        it with the reader model, and decide the next step by rule. Returns the analysis and the proposed next
        action with a draft preview. Stores nothing and never sends. The email is treated as untrusted data."""
        async with db()() as s:
            return await ops.preview_reply(s, model(), EmailIn(sender, subject, body), threshold)

    @mcp.tool(annotations=WRITES_DRAFT)
    async def propose_followup(case_id: str) -> dict[str, Any]:
        """Put a follow-up draft for a case in the approval queue (status pending): the chase stage due today, or an
        early first reminder. Reuses a pending one. A person approves, edits or rejects it; nothing is sent."""
        async with db()() as s:
            return await ops.propose_followup(s, case_id)

    @mcp.tool(annotations=READ_ONLY)
    async def resolve_institution(name: str) -> dict[str, Any]:
        """Which institution a name refers to (English, Arabic, alias, abbreviation or former name), with the
        reason, accreditation and contacts. Abstains rather than guessing."""
        async with db()() as s:
            return await ops.resolve_institution(s, name)

    return mcp


def server_from_env(settings: Settings | None = None) -> MCPServer:
    settings = settings or Settings.from_env()
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[dict[str, Any]]:
        engine = make_engine(settings.database_url)
        await create_schema(engine)
        sm = make_sessionmaker(engine)
        if settings.seed_on_start:
            async with sm() as s:
                await seed.seed(s, settings.data_dir)
        state["sessions"] = sm
        try:
            yield state
        finally:
            await engine.dispose()

    def get_llm() -> LLM:
        if "llm" not in state:
            state["llm"] = build_llm(settings.llm_provider, settings.llm_model, settings.openai_base_url)
        return state["llm"]

    return build_server(lambda: state["sessions"], get_llm, settings.match_threshold, lifespan=lifespan)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m eduverify.mcp_server")
    ap.add_argument("--http", action="store_true", help="streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    server = server_from_env()
    if args.http:
        server.run("streamable-http", host=args.host, port=args.port, streamable_http_path="/mcp")
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
