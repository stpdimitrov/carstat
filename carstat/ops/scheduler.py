"""Recurring jobs. A schedule is a saved request + cron expression (UTC).

The light worker runs `tick` every minute (arq cron, unique across workers); rows are claimed with
FOR UPDATE SKIP LOCKED, so several workers never submit the same run twice. Missed runs (worker down)
are not replayed: the next run is computed from now. A run is skipped while the previous job of the
same schedule is still queued or running, so a slow site never piles up duplicate jobs.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime

from croniter import croniter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.models import FetchRequest, utcnow
from carstat.service import TERMINAL
from carstat.storage import repository as repo
from carstat.storage.models import Job, Schedule

log = logging.getLogger("carstat.scheduler")

Enqueue = Callable[[uuid.UUID], Awaitable[None]]


def valid_cron(expr: str) -> bool:
    return bool(croniter.is_valid(expr))


def next_run(expr: str, after: datetime) -> datetime:
    nxt: datetime = croniter(expr, after).get_next(datetime)
    return nxt


async def submit_schedule(s: AsyncSession, sch: Schedule, now: datetime) -> uuid.UUID:
    req = FetchRequest.model_validate(sch.request)
    job = await repo.create_job(s, req, status="queued", webhook_url=sch.webhook_url, api_key_id=sch.api_key_id)
    job.schedule_id = sch.id
    sch.last_run_at, sch.last_job_id, sch.runs = now, job.id, (sch.runs or 0) + 1
    return job.id


async def tick(
    sessions: async_sessionmaker[AsyncSession], enqueue: Enqueue, now: datetime | None = None, batch: int = 100
) -> dict[str, int]:
    now = now or utcnow()
    submitted: list[uuid.UUID] = []
    skipped = 0
    async with sessions() as s, s.begin():
        q = (
            select(Schedule)
            .where(Schedule.enabled.is_(True), Schedule.next_run_at <= now)
            .order_by(Schedule.next_run_at)
            .limit(batch)
            .with_for_update(skip_locked=True)
        )
        for sch in (await s.scalars(q)).all():
            sch.next_run_at = next_run(sch.cron, now)
            if sch.last_job_id is not None:
                prev = await s.get(Job, sch.last_job_id)
                if prev is not None and prev.status not in TERMINAL:
                    skipped += 1
                    log.info("schedule %s: previous run still %s, skipping", sch.name, prev.status)
                    continue
            submitted.append(await submit_schedule(s, sch, now))
    for jid in submitted:  # after commit, so a worker never picks up a job it can't see yet
        await enqueue(jid)
    if submitted or skipped:
        log.info("scheduler tick", extra={"submitted": len(submitted), "skipped": skipped})
    return {"submitted": len(submitted), "skipped": skipped}
