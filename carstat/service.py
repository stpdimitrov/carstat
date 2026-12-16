"""One job end-to-end: route -> raw -> normalize -> records. Used by the CLI now, workers in phase 3."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.models import FetchRequest, FetchResult
from carstat.core.router import Router
from carstat.normalize import normalize
from carstat.storage import repository as repo
from carstat.storage.models import Job, RawResponse

log = logging.getLogger("carstat.service")


@dataclass
class JobOutcome:
    job_id: str
    result: FetchResult
    stats: dict[str, Any]


def _source(req: FetchRequest, res: FetchResult) -> str | None:
    aa = res.meta.get("apianything")
    if isinstance(aa, dict) and aa.get("site"):
        return str(aa["site"])
    return res.domain or req.domain


async def run_job(req: FetchRequest, router: Router, sessions: async_sessionmaker[AsyncSession]) -> JobOutcome:
    async with sessions() as s, s.begin():
        job = await repo.create_job(s, req)
    try:
        res = await router.fetch(req)
        async with sessions() as s, s.begin():
            job = await s.merge(job)
            source = _source(req, res)
            raw = await repo.save_raw(s, job, res, source)
            stats: dict[str, Any] = {}
            if res.data is not None and res.status == "done":
                rows = normalize(
                    res.data,
                    source=source,
                    source_url=res.meta.get("final_url") or req.url,
                    schema_hint=req.schema_name,
                )
                stats = {**await repo.upsert_records(s, rows, job, raw), "schema": rows[0].schema if rows else None}
            await repo.finish_job(s, job, res, stats)
        return JobOutcome(str(job.id), res, stats)
    except Exception as e:
        log.exception("job %s failed", job.id)
        async with sessions() as s, s.begin():
            job = await s.merge(job)
            await repo.finish_job(s, job, None, {}, error=f"{type(e).__name__}: {e}")
        raise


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
