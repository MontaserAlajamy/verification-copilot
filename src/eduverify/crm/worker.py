"""The background worker for CRM events: an asyncio queue in the API process, backed by the crm_events table.

Durable enough: every event is stored (status queued) before the webhook answers 202, so a restart loses nothing;
on start the worker picks up queued, failed and interrupted rows. A failed event is retried with backoff
(RETRY_DELAYS_S); after MAX_ATTEMPTS it is `dead` and shows on /v1/integrations/crm/health until someone drains it.

    python -m eduverify.crm.worker --drain [--include-dead]     # process the backlog once and exit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..db import CrmEvent, utcnow
from .client import CrmError
from .processor import Deps, PermanentError, process

log = logging.getLogger("eduverify.crm")

MAX_ATTEMPTS = 5
RETRY_DELAYS_S = (2.0, 10.0, 60.0, 300.0)
PENDING = ("queued", "failed", "processing")


class CrmWorker:
    def __init__(self, sessions: async_sessionmaker, deps: Deps, retry_delays: tuple[float, ...] = RETRY_DELAYS_S,
                 max_attempts: int = MAX_ATTEMPTS) -> None:
        self.sessions, self.deps = sessions, deps
        self.retry_delays, self.max_attempts = retry_delays, max_attempts
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._timers: set[asyncio.Task] = set()
        self.last: dict[str, Any] | None = None
        self.idle = asyncio.Event()
        self.idle.set()

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        async with self.sessions() as s:
            ids = (await s.scalars(select(CrmEvent.event_id).where(CrmEvent.status.in_(PENDING),
                                                                   CrmEvent.attempts < self.max_attempts)
                                   .order_by(CrmEvent.received_at))).all()
        for eid in ids:
            self.enqueue(eid)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        for t in (*self._timers, *([self._task] if self._task else [])):
            t.cancel()
        for t in (*self._timers, *([self._task] if self._task else [])):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    def enqueue(self, event_id: str) -> None:
        self.idle.clear()
        self.queue.put_nowait(event_id)

    async def wait_idle(self, limit_s: float = 10.0) -> None:
        """Tests and the smoke: until the queue is empty and nothing is being processed."""
        await asyncio.wait_for(self._until_idle(), limit_s)

    async def _until_idle(self) -> None:
        while True:
            await self.idle.wait()
            if self.queue.empty() and not self._timers:
                return
            await asyncio.sleep(0.01)

    async def _run(self) -> None:
        while True:
            eid = await self.queue.get()
            try:
                await self.handle(eid)
            except Exception:  # never let one event stop the worker
                log.exception("crm event %s", eid)
            finally:
                self.queue.task_done()
                if self.queue.empty():
                    self.idle.set()

    def _later(self, event_id: str, delay: float) -> None:
        async def _wait() -> None:
            try:
                await asyncio.sleep(delay)
                self.enqueue(event_id)
            finally:
                self._timers.discard(task)

        task = asyncio.create_task(_wait())
        self._timers.add(task)

    # ---------------------------------------------------------------- one event

    async def handle(self, event_id: str, retry: bool = True) -> str:
        t0 = time.perf_counter()
        async with self.sessions() as s:
            ev = await s.get(CrmEvent, event_id)
            if ev is None or ev.status in ("done", "dead"):
                return ev.status if ev else "missing"
            ev.status, ev.attempts = "processing", ev.attempts + 1
            await s.commit()
            try:
                result = await process(s, self.deps, ev)
            except Exception as e:  # noqa: BLE001 - every failure is recorded on the row
                await s.rollback()
                ev = await s.get(CrmEvent, event_id)
                assert ev is not None
                permanent = isinstance(e, PermanentError) or (isinstance(e, CrmError) and not e.retryable
                                                              and e.status is not None)
                ev.error = f"{type(e).__name__}: {e}"[:2000]
                ev.status = "dead" if permanent or ev.attempts >= self.max_attempts else "failed"
                ev.processed_at = utcnow()
                await s.commit()
                log.warning("crm event %s %s (attempt %d): %s", event_id, ev.status, ev.attempts, ev.error)
                if ev.status == "failed" and retry:
                    self._later(event_id, self.retry_delays[min(ev.attempts - 1, len(self.retry_delays) - 1)])
                return ev.status
            ev.status, ev.error, ev.processed_at = "done", "", utcnow()
            ev.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            ev.progress = {**(ev.progress or {}), "result": result}
            await s.commit()
            self.last = {"event_id": event_id, "type": ev.type, "at": ev.processed_at.isoformat(),
                         "latency_ms": ev.latency_ms, "outcome": result.get("outcome")}
            return "done"

    async def drain(self, include_dead: bool = False) -> dict[str, int]:
        """Process every pending event once, in order, without the background loop (no retry timers)."""
        statuses = (*PENDING, "dead") if include_dead else PENDING
        async with self.sessions() as s:
            ids = (await s.scalars(select(CrmEvent.event_id).where(CrmEvent.status.in_(statuses))
                                   .order_by(CrmEvent.received_at))).all()
            if include_dead:
                for ev in (await s.scalars(select(CrmEvent).where(CrmEvent.status == "dead"))).all():
                    ev.status, ev.attempts = "failed", 0
                await s.commit()
        counts: dict[str, int] = {}
        for eid in ids:
            st = await self.handle(eid, retry=False)
            counts[st] = counts.get(st, 0) + 1
        return counts

    async def stats(self) -> dict[str, Any]:
        async with self.sessions() as s:
            rows = (await s.execute(select(CrmEvent.status, func.count()).group_by(CrmEvent.status))).all()
            by = {st: n for st, n in rows}
            last_fail = (await s.scalars(select(CrmEvent).where(CrmEvent.status.in_(("failed", "dead")))
                                         .order_by(CrmEvent.processed_at.desc()).limit(1))).first()
            last_done = self.last
            if last_done is None:
                ev = (await s.scalars(select(CrmEvent).where(CrmEvent.status == "done")
                                      .order_by(CrmEvent.processed_at.desc()).limit(1))).first()
                if ev is not None:
                    last_done = {"event_id": ev.event_id, "type": ev.type,
                                 "at": ev.processed_at.isoformat() if ev.processed_at else None,
                                 "latency_ms": ev.latency_ms}
        return {"queue_depth": self.queue.qsize() + len(self._timers), "by_status": by,
                "backlog": sum(by.get(k, 0) for k in PENDING), "last_processed": last_done,
                "failures": {"failed": by.get("failed", 0), "dead": by.get("dead", 0),
                             "last_error": None if last_fail is None else {
                                 "event_id": last_fail.event_id, "status": last_fail.status,
                                 "error": last_fail.error, "attempts": last_fail.attempts}}}


async def _main(include_dead: bool) -> dict[str, int]:
    from ..config import Settings
    from ..db import create_schema, make_engine, make_sessionmaker
    from .setup import build_deps

    settings = Settings.from_env()
    engine = make_engine(settings.database_url)
    await create_schema(engine)
    sessions = make_sessionmaker(engine)
    deps = build_deps(settings, sessions)
    try:
        return await CrmWorker(sessions, deps).drain(include_dead)
    finally:
        await deps.client.aclose()
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m eduverify.crm.worker", description=__doc__.split("\n\n")[0])
    ap.add_argument("--drain", action="store_true", help="process the stored backlog once and exit")
    ap.add_argument("--include-dead", action="store_true", help="also retry events that gave up")
    args = ap.parse_args(argv)
    if not args.drain:
        ap.error("nothing to do: the worker runs inside the API; use --drain for the backlog")
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(asyncio.run(_main(args.include_dead))))


if __name__ == "__main__":
    main()
