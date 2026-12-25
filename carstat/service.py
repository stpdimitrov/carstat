"""Jobs end-to-end: submit (API) and execute (worker/CLI): route -> raw -> normalize -> records."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.models import FetchRequest, FetchResult, JobStatus, Route, utcnow
from carstat.core.router import ProfileStore, Router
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


TERMINAL = {"done", "no_data", "not_found", "needs_human", "needs_review", "rejected", "error"}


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
        res = await _confirm_gate(router, req, res)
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
            if res.status == JobStatus.NEEDS_REVIEW:  # held: the payload is kept, nothing becomes a record
                stats["review"] = _review(res, raw)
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


def _site_of(req: FetchRequest, res: FetchResult) -> str | None:
    if site_search.wants_site_search(req) and req.site:
        return req.site.removeprefix("www.").strip("/")
    return res.domain or req.domain


async def _confirm_gate(router: Router, req: FetchRequest, res: FetchResult) -> FetchResult:
    """A site's search route is used for real only after a person approved its first result (then it's locked:
    a run that finds its listing another way is held again). Optional AI judge adds its opinion."""
    from carstat.config import get_settings
    from carstat.quality.checks import hold
    from carstat.quality.judge import disagrees, judge

    s = get_settings()
    key = res.meta.get("route_key")
    if res.status not in (JobStatus.DONE, JobStatus.NEEDS_REVIEW) or not key:
        return res
    if res.meta.get("recipe"):  # the way was proven by test searches when the site was set up
        return res
    domain = _site_of(req, res)
    profile = await router.profiles.get(domain) if domain else None
    confirmed = profile is not None and key in profile.confirmed_routes
    if res.status == JobStatus.DONE and (confirmed or not s.require_site_confirmation):
        return res
    verdict = await judge(res.raw, req.query or "", s) if not confirmed else None
    if verdict is not None:
        res = res.model_copy(update={"meta": {**res.meta, "judge": verdict}})
        if why := disagrees(verdict):
            res = hold(res, why)
    if res.status == JobStatus.DONE:
        res = hold(res, f"new route on {domain} ({key}): approve its first result once to lock it")
    return res


def _sample(items: list[Any], n: int = 5) -> list[Any]:
    keys = ("title", "price", "url")
    return [{k: i.get(k) for k in keys if i.get(k)} if isinstance(i, dict) else i for i in items[:n]]


def _review(res: FetchResult, raw: RawResponse | None) -> dict[str, Any]:
    items = res.data.get("items") if isinstance(res.data, dict) else None
    review = dict(res.meta.get("review") or {})
    return {
        **review,
        "route_key": res.meta.get("route_key"),
        "learned_route": res.meta.get("learned_route"),
        "judge": res.meta.get("judge"),
        "raw_response_id": raw.id if raw else None,
        "items": len(items) if isinstance(items, list) else None,
        "sample": _sample(items) if isinstance(items, list) else None,
        "how": "POST /v1/jobs/{id}/approve stores it and locks the route; POST /v1/jobs/{id}/reject forgets it",
    }


async def approve_job(
    job_id: uuid.UUID | str,
    profiles: ProfileStore,
    sessions: async_sessionmaker[AsyncSession],
    *,
    skip_checks: list[str] | None = None,
) -> dict[str, Any]:
    """A person approved a held job: store its records, lock its route on the site, optionally turn checks off."""
    from carstat.quality.checks import CHECKS

    bad = set(skip_checks or []) - set(CHECKS)
    if bad:
        raise ValueError(f"unknown checks {sorted(bad)}; known: {list(CHECKS)}")
    jid = uuid.UUID(str(job_id))
    async with sessions() as s, s.begin():
        job = await s.get(Job, jid, with_for_update=True)
        if job is None:
            raise LookupError(f"job {jid} not found")
        if job.status != "needs_review":
            raise ValueError(f"job {jid} is {job.status}, not needs_review")
        review = dict((job.stats or {}).get("review") or {})
        raw = await s.get(RawResponse, review["raw_response_id"]) if review.get("raw_response_id") else None
        stats: dict[str, Any] = {}
        if raw is not None and raw.data is not None:
            data = raw.data["value"] if set(raw.data) == {"value"} else raw.data
            rows = normalize(data, source=raw.source or raw.domain, source_url=raw.url, schema_hint=job.schema_name)
            stats = {**await repo.upsert_records(s, rows, job, raw), "schema": rows[0].schema if rows else None}
        job.status = "done"
        job.stats = {**(job.stats or {}), **stats, "review": {**review, "approved_at": utcnow().isoformat()}}
        domain = _site_of(request_of(job), FetchResult(status=JobStatus.DONE, attempts=[], domain=job.domain))
    if domain:
        await _update_profile(profiles, domain, review, approve=True, skip_checks=skip_checks or [])
    return {"job_id": str(jid), "status": "done", "domain": domain, **stats}


async def reject_job(
    job_id: uuid.UUID | str, profiles: ProfileStore, sessions: async_sessionmaker[AsyncSession]
) -> dict[str, Any]:
    """A person rejected a held job: nothing is stored, and the route it used is forgotten for the site."""
    jid = uuid.UUID(str(job_id))
    async with sessions() as s, s.begin():
        job = await s.get(Job, jid, with_for_update=True)
        if job is None:
            raise LookupError(f"job {jid} not found")
        if job.status != "needs_review":
            raise ValueError(f"job {jid} is {job.status}, not needs_review")
        review = dict((job.stats or {}).get("review") or {})
        job.status = "rejected"
        job.stats = {**(job.stats or {}), "review": {**review, "rejected_at": utcnow().isoformat()}}
        domain = _site_of(request_of(job), FetchResult(status=JobStatus.DONE, attempts=[], domain=job.domain))
    if domain:
        await _update_profile(profiles, domain, review, approve=False)
    return {"job_id": str(jid), "status": "rejected", "domain": domain}


async def _update_profile(
    profiles: ProfileStore, domain: str, review: dict[str, Any], *, approve: bool, skip_checks: list[str] | None = None
) -> None:
    from carstat.core.router.profiles import SiteProfile

    p = await profiles.get(domain) or SiteProfile(domain=domain)
    key = review.get("route_key")
    if approve:
        for k, v in (review.get("learned_route") or {}).items():
            setattr(p, k, v)
        if key and key not in p.confirmed_routes:
            p.confirmed_routes.append(key)
        p.skip_checks = sorted(set(p.skip_checks) | set(skip_checks or []))
    else:
        p.confirmed_routes = [k for k in p.confirmed_routes if k != key]
        if key and key.startswith("search_url:"):  # don't find the same search page again: browse instead
            p.search_url_unusable = True
            p.search_url = None if p.search_url == key.removeprefix("search_url:") else p.search_url
        if key and key.startswith("form:") and p.search_form_page == key.removeprefix("form:"):
            p.search_form_page = None
    await profiles.put(p)
    log.info("site route %s", "approved" if approve else "rejected", extra={"site": domain, "route_key": key})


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
