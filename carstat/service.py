"""Jobs end-to-end: submit (API) and execute (worker/CLI): route -> raw -> normalize -> records."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.models import FetchRequest, FetchResult, JobStatus, Route, utcnow
from carstat.core.router import Router
from carstat.discovery import site_search
from carstat.normalize import normalize
from carstat.storage import repository as repo
from carstat.storage.models import Job, RawResponse

log = logging.getLogger("carstat.service")


@dataclass
class JobOutcome:
    job_id: str
    result: FetchResult
    stats: dict[str, Any]

    @property
    def escalate_to(self) -> Route | None:
        return self.result.next_route if self.result.status == JobStatus.ESCALATE else None


TERMINAL = {"done", "no_data", "not_found", "needs_human", "error"}


def _source(req: FetchRequest, res: FetchResult) -> str | None:
    aa = res.meta.get("apianything")
    if isinstance(aa, dict) and aa.get("site"):
        return str(aa["site"])
    return res.domain or req.domain


def request_of(job: Job) -> FetchRequest:
    return FetchRequest.model_validate(job.request)


async def submit_job(
    sessions: async_sessionmaker[AsyncSession],
    req: FetchRequest,
    *,
    webhook_url: str | None = None,
    api_key_id: int | None = None,
    parent_id: uuid.UUID | None = None,
) -> Job:
    """Create a queued job (API side). The caller enqueues it."""
    async with sessions() as s, s.begin():
        return await repo.create_job(
            s, req, status="queued", webhook_url=webhook_url, api_key_id=api_key_id, parent_id=parent_id
        )


async def execute_job(
    job_id: uuid.UUID | str,
    router: Router,
    sessions: async_sessionmaker[AsyncSession],
    *,
    pool_max: Route | None = None,
    start_route: Route | None = None,
    queue: str | None = None,
) -> JobOutcome:
    """Run one job on this pool (worker side). Returns ESCALATE when a heavier pool must continue."""
    jid = uuid.UUID(str(job_id))
    async with sessions() as s, s.begin():
        job = await s.get(Job, jid, with_for_update=True)
        if job is None:
            raise LookupError(f"job {jid} not found")
        job.status, job.queue, job.tries = "running", queue, (job.tries or 0) + 1
        job.started_at = job.started_at or utcnow()
        req = request_of(job)
    req = req.model_copy(update={"pool_max": pool_max, "start_route": start_route or req.start_route})
    try:
        res, search_url = await site_search.fetch(router, req)
        async with sessions() as s, s.begin():
            job = await s.get(Job, jid, with_for_update=True)
            assert job is not None
            if search_url:  # keep the resolved results page on the job (retries go straight to it)
                job.request = {**job.request, "url": search_url}
            if res.status == JobStatus.ESCALATE:
                job.status = "queued"
                job.attempts = [*(job.attempts or []), *repo.attempts_json(res)]
                return JobOutcome(str(jid), res, {})
            source = _source(req, res)
            raw = await repo.save_raw(s, job, res, source)
            stats: dict[str, Any] = {"site_search": res.meta["site_search"]} if res.meta.get("site_search") else {}
            if res.meta.get("pagination"):
                stats["pagination"] = res.meta["pagination"]
            for k in ("total_pages", "total"):
                if isinstance(res.meta.get(k), int):
                    stats[k] = res.meta[k]
            if res.meta.get("pages"):
                stats["pages_scraped"] = len(res.meta["pages"])
            if res.data is not None and res.status == JobStatus.DONE:
                rows = normalize(
                    res.data,
                    source=source,
                    source_url=res.meta.get("final_url") or req.url,
                    schema_hint=req.schema_name,
                )
                stats |= {**await repo.upsert_records(s, rows, job, raw), "schema": rows[0].schema if rows else None}
            await repo.finish_job(s, job, res, stats)
        return JobOutcome(str(jid), res, stats)
    except Exception as e:
        log.exception("job %s failed", jid)
        async with sessions() as s, s.begin():
            job = await s.get(Job, jid)
            if job is not None:
                await repo.finish_job(s, job, None, {}, error=f"{type(e).__name__}: {e}")
        raise


async def run_job(req: FetchRequest, router: Router, sessions: async_sessionmaker[AsyncSession]) -> JobOutcome:
    """Inline: create + run on every rung (CLI, tests)."""
    job = await submit_job(sessions, req)
    return await execute_job(job.id, router, sessions)


async def renormalize_raw(raw_id: int, sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    """Re-run the normalizer on a stored payload (after schema/mapping changes). No network."""
    async with sessions() as s, s.begin():
        raw = await s.get(RawResponse, raw_id)
        if raw is None or raw.data is None:
            raise LookupError(f"raw_response {raw_id} has no structured data")
        job = await s.get(Job, raw.job_id) if raw.job_id else None
        data = raw.data["value"] if set(raw.data) == {"value"} else raw.data
        rows = normalize(
            data,
            source=raw.source or raw.domain,
            source_url=raw.url,
            schema_hint=job.schema_name if job else None,
        )
        return await repo.upsert_records(s, rows, job, raw)


async def latest_records(
    sessions: async_sessionmaker[AsyncSession], schema: str | None = None, source: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    from carstat.storage.models import Record

    q = select(Record).order_by(Record.last_seen.desc()).limit(limit)
    if schema:
        q = q.where(Record.schema_name == schema)
    if source:
        q = q.where(Record.source == source)
    async with sessions() as s:
        out = []
        for r in (await s.scalars(q)).all():
            out.append(
                {
                    "id": r.id,
                    "schema": r.schema_name,
                    "dedupe_key": r.dedupe_key,
                    "valid": r.valid,
                    "errors": r.errors,
                    "source": r.source,
                    "first_seen": r.first_seen.isoformat(),
                    "last_seen": r.last_seen.isoformat(),
                    "data": r.data,
                }
            )
        return out
