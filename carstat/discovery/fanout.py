"""Free-text query without a site -> candidate sites (api-anything catalog) -> one child job per site.

The parent job finishes when all children are terminal; its stats aggregate theirs.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.models import utcnow
from carstat.service import TERMINAL, request_of
from carstat.storage import repository as repo
from carstat.storage.models import Job

Discover = Callable[[str, int], Awaitable[list[dict[str, Any]]]]


def wants_discovery(job: Job) -> bool:
    req = request_of(job)
    return bool(req.query and not req.url and not req.site and not req.op and job.parent_id is None)


async def fan_out(
    job_id: uuid.UUID, sessions: async_sessionmaker[AsyncSession], discover: Discover, limit: int
) -> list[uuid.UUID]:
    """Create child jobs; returns their ids ([] = run the parent inline: 0-1 candidates)."""
    async with sessions() as s:
        job = await s.get(Job, job_id)
        assert job is not None
        req = request_of(job)
    assert req.query
    cands = await discover(req.query, limit)
    if len(cands) < 2:
        return []
    children: list[uuid.UUID] = []
    async with sessions() as s, s.begin():
        parent = await s.get(Job, job_id, with_for_update=True)
        assert parent is not None
        for c in cands:
            child_req = req.model_copy(update={"site": c["site"], "op": c["op"], "op_args": c["args"]})
            child = await repo.create_job(s, child_req, status="queued", parent_id=job_id, api_key_id=parent.api_key_id)
            children.append(child.id)
        parent.status = "running"
        parent.started_at = parent.started_at or utcnow()
        parent.stats = {"children": len(children), "sites": [c["site"] for c in cands]}
    return children


async def maybe_finish_parent(parent_id: uuid.UUID, sessions: async_sessionmaker[AsyncSession]) -> Job | None:
    """Close the parent once every child is terminal. Returns the parent if it was closed now."""
    async with sessions() as s, s.begin():
        parent = await s.get(Job, parent_id, with_for_update=True)
        if parent is None or parent.status in TERMINAL:
            return None
        kids = (await s.scalars(select(Job).where(Job.parent_id == parent_id))).all()
        if any(k.status not in TERMINAL for k in kids):
            return None
        statuses = [k.status for k in kids]
        agg: dict[str, Any] = dict(parent.stats or {})
        for k in ("new", "updated", "unchanged", "invalid"):
            agg[k] = sum(int((c.stats or {}).get(k, 0)) for c in kids)
        agg["children_status"] = {st: statuses.count(st) for st in sorted(set(statuses))}
        parent.stats = agg
        if "done" in statuses:
            parent.status = "done"
        elif all(st in ("no_data", "not_found", "rejected") for st in statuses):
            parent.status = "no_data"
        elif "needs_review" in statuses:
            parent.status = "needs_review"
        else:
            parent.status = "needs_human"
        parent.finished_at = utcnow()
        return parent
