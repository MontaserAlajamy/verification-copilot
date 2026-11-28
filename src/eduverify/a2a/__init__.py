"""Agent2Agent (A2A): Intake, Checker and Outreach agents behind an orchestrator, in process and over HTTP.

protocol.py      the A2A subset: messages, parts, tasks, states, agent cards, JSON-RPC 2.0 dispatch and errors
agents.py        IntakeAgent, CheckerAgent, OutreachAgent and their contracts
orchestrator.py  routing (document -> Intake -> Checker -> human queue; reply -> Outreach), hops on the timeline
routes.py        FastAPI: /.well-known/agent-card.json, /a2a, /a2a/{agent}
skills.py        the operations the agents and the MCP server share (read only, except pending drafts)
evals.py         python -m eduverify.evals a2a: the replies and documents replayed through the orchestrator
"""

from .agents import CheckerAgent, Deps, IntakeAgent, OutreachAgent
from .orchestrator import HttpClient, InProcessClient, Orchestrator

__all__ = ["CheckerAgent", "Deps", "HttpClient", "InProcessClient", "IntakeAgent", "Orchestrator", "OutreachAgent"]
