"""A2A over HTTP: agent cards and JSON-RPC endpoints, mounted in the FastAPI app.

  GET  /.well-known/agent-card.json                 the orchestrator's card (the entry point)
  GET  /a2a                                          every card (orchestrator, intake, checker, outreach)
  GET  /a2a/{agent}/.well-known/agent-card.json      one agent's card
  POST /a2a/{agent}                                  JSON-RPC 2.0: message/send, tasks/get, tasks/cancel
                                                     (1.0 names SendMessage, GetTask, CancelTask also accepted)

Demo mode: X-Demo-Session is required (tasks and rows are the visitor's own) and message/send counts against the
same per-IP limits as the inbox and document uploads.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .agents import Deps
from .orchestrator import Orchestrator
from .protocol import PARSE_ERROR, A2AError, TaskStore, dispatch, rpc_error


def build_router(get_llm: Callable[[Request], Any], get_vision: Callable[[Request], Any], storage: Any,
                 get_owner: Callable[[Request], str | None], limiter: Any = None, doc_limiter: Any = None,
                 client_ip: Callable[[Request], str] | None = None,
                 now_for: Callable[..., Any] | None = None) -> APIRouter:
    router = APIRouter(tags=["a2a"])
    store = TaskStore()

    def orchestrator(request: Request) -> Orchestrator:
        st, settings = request.app.state, request.app.state.settings
        deps = Deps(sessions=st.sessions, get_llm=lambda: get_llm(request), get_vision=lambda: get_vision(request),
                    storage=storage, data_dir=settings.data_dir, cert_formats=getattr(st, "cert_formats", {}) or {},
                    threshold=settings.match_threshold, prices=(settings.price_in, settings.price_out),
                    polish=settings.polish_drafts)
        return Orchestrator(deps, store)

    def agent_for(request: Request, name: str):
        orch = orchestrator(request)
        if name == orch.name:
            return orch
        if name not in orch.agents:
            raise HTTPException(404, f"no agent {name!r} (orchestrator, intake, checker, outreach)")
        return orch.agents[name]

    @router.get("/.well-known/agent-card.json")
    async def root_card(request: Request) -> dict:
        return orchestrator(request).card(str(request.base_url))

    @router.get("/a2a")
    async def cards(request: Request) -> list[dict]:
        return orchestrator(request).cards(str(request.base_url))

    @router.get("/a2a/{agent}/.well-known/agent-card.json")
    async def card(agent: str, request: Request) -> dict:
        return agent_for(request, agent).card(str(request.base_url))

    @router.post("/a2a/{agent}")
    async def rpc(agent: str, request: Request) -> JSONResponse:
        a = agent_for(request, agent)
        owner = get_owner(request)
        try:
            payload = json.loads(await request.body() or b"null")
        except ValueError:
            return JSONResponse(rpc_error(None, A2AError(PARSE_ERROR, "Parse error")))
        version = request.headers.get("a2a-version", "") or "0.3"
        if (request.app.state.settings.demo_mode and isinstance(payload, dict)
                and payload.get("method") in ("message/send", "SendMessage") and limiter is not None):
            lim = doc_limiter if agent == "intake" and doc_limiter is not None else limiter
            refusal = lim.hit(client_ip(request) if client_ip else "unknown")
            if refusal:
                raise HTTPException(429, refusal)

        async def handler(op: str, params: dict[str, Any], who: str | None) -> Any:
            if now_for is not None and who is not None:  # demo: the visitor's simulated date
                async with request.app.state.sessions() as s:
                    when = await now_for(s, who)
                a.deps.now = lambda: when
            return await a.handle(op, params, who, version)

        return JSONResponse(json.loads(json.dumps(await dispatch(payload, handler, owner), default=str)))

    return router
