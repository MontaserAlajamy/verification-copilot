from __future__ import annotations

import os
from pathlib import Path

import pytest

from eduverify import seed
from eduverify.db import Base, create_schema, make_engine, make_sessionmaker
from eduverify.llm import LLMResponse, ScriptedLLM, ToolCall, Usage

FIXTURES = Path(__file__).parent / "fixtures"
PG_URL = os.environ.get("TEST_DATABASE_URL")  # e.g. postgresql+asyncpg://helpdesk:helpdesk@localhost/eduverify_test


@pytest.fixture(params=["sqlite"] + (["postgres"] if PG_URL else []))
async def sessions(request, tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path}/t.db" if request.param == "sqlite" else PG_URL
    engine = make_engine(url)
    if request.param == "postgres":
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await create_schema(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        await seed.seed(s, FIXTURES)
    yield sm
    await engine.dispose()


def analysis(label: str, i: int = 0, **args) -> LLMResponse:
    """A scripted model turn that calls record_analysis."""
    args = {"label": label, "language": args.pop("language", "en"), "summary": "scripted", **args}
    return LLMResponse("", [ToolCall(f"c{i}", "record_analysis", args)], Usage(100, 20))


def scripted(*responses: LLMResponse) -> ScriptedLLM:
    return ScriptedLLM(list(responses))
