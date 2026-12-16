"""Writes for one job: job row, raw payload, records (+ history). All in one transaction per step."""

from __future__ import annotations

import hashlib
import json
import uuid
import zlib
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from carstat.core.models import FetchRequest, FetchResult, Route, utcnow
from carstat.normalize import NormalizedRow
from carstat.storage.models import Job, JobRecord, RawResponse, Record, RecordHistory

# Fields that change on every observation and must not create history noise.
_VOLATILE = {"attributes.scraped_at"}


async def create_job(
    s: AsyncSession,
    req: FetchRequest,
    *,
    status: str = "running",
    parent_id: uuid.UUID | None = None,
    webhook_url: str | None = None,
    api_key_id: int | None = None,
) -> Job:
    job = Job(
        status=status,
        request=req.model_dump(mode="json", exclude_none=True, by_alias=True),
        schema_name=req.schema_name,
        domain=req.domain,
        parent_id=parent_id,
        webhook_url=webhook_url,
        api_key_id=api_key_id,
    )
    s.add(job)
    await s.flush()
    return job


async def finish_job(
    s: AsyncSession, job: Job, res: FetchResult | None, stats: dict[str, Any], error: str | None = None
) -> None:
    if res is not None:
        job.status = res.status.value
        job.route = res.route.label if res.route else None
        job.domain = res.domain or job.domain
        job.attempts = [*(job.attempts or []), *attempts_json(res)]
    if error:
        job.status = "error"
        job.error = error[:2000]
    job.stats = stats
    job.finished_at = utcnow()


def attempts_json(res: FetchResult) -> list[dict[str, Any]]:
    return [a.model_dump(mode="json") | {"route": Route(a.route).label} for a in res.attempts]


async def save_raw(s: AsyncSession, job: Job, res: FetchResult, source: str | None = None) -> RawResponse | None:
    """Keep every payload. Identical bodies are stored once (later rows point at the first)."""
    if res.raw is not None:
        body, ctype = res.raw, res.meta.get("content_type")
    elif res.data is not None:
        body, ctype = json.dumps(res.data, ensure_ascii=False, default=str).encode(), "application/json"
    else:
        return None
    sha = hashlib.sha256(body).hexdigest()
    first = await s.scalar(
        select(RawResponse.id).where(RawResponse.body_sha256 == sha, RawResponse.body.is_not(None)).limit(1)
    )
    row = RawResponse(
        job_id=job.id,
        domain=res.domain,
        source=source,
        url=res.meta.get("final_url") or job.request.get("url"),
        route=res.route.label if res.route else "none",
        content_type=ctype,
        body_sha256=sha,
        body_size=len(body),
        body=None if first else zlib.compress(body, 6),
        storage_key=f"dup:{first}" if first else None,
        data=_jsonable(res.data) if res.data is not None else None,
    )
    s.add(row)
    await s.flush()
    return row


def read_body(row: RawResponse) -> bytes | None:
    return zlib.decompress(row.body) if row.body is not None else None


def _jsonable(x: Any) -> Any:
    v = json.loads(json.dumps(x, default=str))
    return v if isinstance(v, dict) else {"value": v}


def _flatten(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


def diff(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    """Changed fields; a field missing from the new observation is NOT a change (partial sources)."""
    fo, fn = _flatten(old), _flatten(new)
    return [(k, fo.get(k), v) for k, v in fn.items() if k not in _VOLATILE and fo.get(k) != v]


def _merge(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    out = dict(old)
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


async def upsert_records(
    s: AsyncSession, rows: list[NormalizedRow], job: Job | None, raw: RawResponse | None, now: datetime | None = None
) -> dict[str, int]:
    stats = {"new": 0, "updated": 0, "unchanged": 0, "invalid": 0}
    now = now or utcnow()
    job_id: uuid.UUID | None = job.id if job else None
    for r in rows:
        if not r.valid:
            stats["invalid"] += 1
        ins = (
            insert(Record)
            .values(
                schema_name=r.schema,
                dedupe_key=r.dedupe_key,
                data=r.data,
                valid=r.valid,
                errors=r.errors or None,
                source=r.source,
                source_url=r.source_url,
                last_job_id=job_id,
                raw_response_id=raw.id if raw else None,
                first_seen=now,
                last_seen=now,
            )
            .on_conflict_do_nothing(constraint="uq_records_schema_dedupe")
            .returning(Record.id)
        )
        new_id = await s.scalar(ins)
        if new_id is not None:
            stats["new"] += 1
            if job_id:
                await _link(s, job_id, new_id, "invalid" if not r.valid else "new")
            continue
        rec = await s.scalar(
            select(Record).where(Record.schema_name == r.schema, Record.dedupe_key == r.dedupe_key).with_for_update()
        )
        assert rec is not None
        if r.valid or not rec.valid:
            changes = diff(rec.data, r.data)
            for field, old, new in changes:
                s.add(RecordHistory(record_id=rec.id, field=field, old_value=old, new_value=new, job_id=job_id))
            if changes:
                rec.data = _merge(rec.data, r.data)
                stats["updated"] += 1
                change = "updated"
            else:
                stats["unchanged"] += 1
                change = "unchanged"
            rec.valid, rec.errors = r.valid, (r.errors or None)
        else:
            stats["unchanged"] += 1  # an invalid re-observation never overwrites a valid record
            change = "invalid"
        if job_id:
            await _link(s, job_id, rec.id, change)
        rec.last_seen = now
        rec.last_job_id = job_id
        rec.raw_response_id = raw.id if raw else rec.raw_response_id
    await s.flush()
    return stats


async def _link(s: AsyncSession, job_id: uuid.UUID, record_id: int, change: str) -> None:
    await s.execute(
        insert(JobRecord).values(job_id=job_id, record_id=record_id, change=change).on_conflict_do_nothing()
    )
