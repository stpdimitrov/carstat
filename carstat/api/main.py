"""Carstat HTTP API. Run locally: `carstat api` (docs at /docs)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import Select, select, text

from carstat import __version__
from carstat.api.auth import Auth
from carstat.api.schemas import (
    ApproveIn,
    JobIn,
    JobOut,
    JobRef,
    Page,
    RecordOut,
    ScheduleIn,
    ScheduleOut,
    SchedulePatch,
    SiteOut,
    SitePatch,
)
from carstat.api.state import ApiState
from carstat.config import Settings, get_settings
from carstat.core.models import FetchRequest, Route, utcnow
from carstat.core.router.profiles import SiteProfile
from carstat.normalize import schema_names
from carstat.ops import scheduler
from carstat.service import approve_job, reject_job, submit_job
from carstat.storage.models import Job, JobRecord, Record, RecordHistory, Schedule, Site
from carstat.storage.profiles import PgProfileStore

v1 = APIRouter(prefix="/v1", dependencies=[Auth])


def state(request: Request) -> ApiState:
    st: ApiState = request.app.state.carstat
    return st


def to_request(body: JobIn) -> FetchRequest:
    if body.schema_name and body.schema_name not in schema_names():
        raise HTTPException(422, f"unknown schema {body.schema_name!r}; known: {schema_names()}")
    from carstat.discovery.site_search import clean_query

    return FetchRequest(
        url=str(body.url) if body.url else None,
        query=clean_query(body.query) if body.query and body.site else body.query,
        site=body.site,
        schema=body.schema_name,
        selectors=body.selectors,
        wait_selector=body.wait_selector,
        op=body.op,
        op_args=body.op_args,
        learn=body.learn,
        max_route=Route[body.max_route.upper()],
        max_pages=body.max_pages,
        filters=body.filters,
    )


# ---- jobs --------------------------------------------------------------------------------------------


@v1.post("/jobs", status_code=202, response_model=JobRef, tags=["jobs"])
async def create_job(body: JobIn, request: Request, st: ApiState = Depends(state)) -> JobRef:
    """Queue a scrape. Never blocks on scraping: poll GET /v1/jobs/{id} or pass webhook_url."""
    req = to_request(body)
    key = getattr(request.state, "api_key_id", None)
    job = await submit_job(
        st.sessions, req, webhook_url=str(body.webhook_url) if body.webhook_url else None, api_key_id=key
    )
    await st.enqueue(job.id)
    return JobRef(id=str(job.id), status=job.status, site=body.site, domain=req.domain)


@v1.get("/jobs/{job_id}", response_model=JobOut, tags=["jobs"])
async def get_job(
    job_id: uuid.UUID,
    st: ApiState = Depends(state),
    records: int = Query(50, ge=0, le=1000, description="how many result records to include"),
) -> JobOut:
    async with st.sessions() as s:
        job = await s.get(Job, job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        kids = (await s.scalars(select(Job).where(Job.parent_id == job_id).order_by(Job.created_at))).all()
        recs: list[dict[str, Any]] = []
        if records:
            ids = [job.id, *(k.id for k in kids)]
            q = (
                select(Record, JobRecord.change)
                .join(JobRecord, JobRecord.record_id == Record.id)
                .where(JobRecord.job_id.in_(ids))
                .order_by(Record.id)
                .limit(records)
            )
            recs = [_record(r, change=c).model_dump(by_alias=True, mode="json") for r, c in (await s.execute(q)).all()]
    return JobOut(
        id=str(job.id),
        status=job.status,
        route=job.route,
        domain=job.domain,
        queue=job.queue,
        tries=job.tries or 0,
        parent_id=str(job.parent_id) if job.parent_id else None,
        request=job.request,
        attempts=job.attempts or [],
        stats=job.stats or {},
        error=job.error,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        children=[
            JobRef(id=str(k.id), status=k.status, site=(k.request or {}).get("site"), domain=k.domain, route=k.route)
            for k in kids
        ],
        records=recs,
    )


@v1.get("/jobs", response_model=list[JobRef], tags=["jobs"])
async def list_jobs(
    st: ApiState = Depends(state),
    status: str | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> list[JobRef]:
    q = select(Job).where(Job.parent_id.is_(None)).order_by(Job.created_at.desc()).limit(limit)
    if status:
        q = q.where(Job.status == status)
    async with st.sessions() as s:
        rows = (await s.scalars(q)).all()
    return [
        JobRef(id=str(j.id), status=j.status, site=(j.request or {}).get("site"), domain=j.domain, route=j.route)
        for j in rows
    ]


# ---- records -----------------------------------------------------------------------------------------


def _record(r: Record, *, change: str | None = None, history: list[dict[str, Any]] | None = None) -> RecordOut:
    return RecordOut(
        id=r.id,
        schema_name=r.schema_name,
        dedupe_key=r.dedupe_key,
        valid=r.valid,
        errors=r.errors,
        source=r.source,
        source_url=r.source_url,
        first_seen=r.first_seen,
        last_seen=r.last_seen,
        data=r.data,
        change=change,
        history=history,
    )


def _filtered(
    schema: str | None, source: str | None, valid: bool | None, since: datetime | None, where: str | None
) -> Select[Record]:
    q = select(Record)
    if schema:
        q = q.where(Record.schema_name == schema)
    if source:
        q = q.where(Record.source == source)
    if valid is not None:
        q = q.where(Record.valid.is_(valid))
    if since:
        q = q.where(Record.last_seen >= since)
    if where:
        try:
            obj = json.loads(where)
        except ValueError:
            raise HTTPException(422, 'where must be a JSON object, e.g. {"currency": "EUR"}') from None
        if not isinstance(obj, dict):
            raise HTTPException(422, "where must be a JSON object")
        q = q.where(Record.data.contains(obj))  # JSONB @> (GIN-indexed)
    return q


class RecordFilters:
    def __init__(
        self,
        schema: str | None = Query(None, description="schema name"),
        source: str | None = Query(None, description="domain or api-anything site"),
        valid: bool | None = Query(None),
        since: datetime | None = Query(None, description="last_seen >= since"),
        where: str | None = Query(None, description='JSON containment on data, e.g. {"currency":"EUR"}'),
    ) -> None:
        self.query = _filtered(schema, source, valid, since, where)


@v1.get("/records", response_model=Page, response_model_by_alias=True, tags=["records"])
async def list_records(
    f: RecordFilters = Depends(),
    st: ApiState = Depends(state),
    limit: int = Query(50, ge=1, le=1000),
    cursor: int | None = Query(None, description="next_cursor from the previous page"),
) -> Page:
    q = f.query.order_by(Record.id.desc()).limit(limit + 1)
    if cursor:
        q = q.where(Record.id < cursor)
    async with st.sessions() as s:
        rows = list((await s.scalars(q)).all())
    more = len(rows) > limit
    rows = rows[:limit]
    return Page(items=[_record(r) for r in rows], next_cursor=rows[-1].id if more and rows else None)


@v1.get("/records/export", tags=["records"])
async def export_records(
    f: RecordFilters = Depends(),
    st: ApiState = Depends(state),
    format: str = Query("csv", pattern="^(csv|json)$"),
    limit: int = Query(100_000, ge=1, le=1_000_000),
) -> StreamingResponse:
    """Stream matching records as CSV (data flattened into columns) or a JSON array."""
    q = f.query.order_by(Record.id).limit(limit).execution_options(yield_per=1000)
    meta = ["id", "schema", "source", "dedupe_key", "valid", "first_seen", "last_seen", "source_url"]

    async def rows() -> AsyncIterator[Record]:
        async with st.sessions() as s:
            result = await s.stream_scalars(q)
            async for r in result:
                yield r

    def meta_of(r: Record) -> dict[str, Any]:
        return {
            "id": r.id,
            "schema": r.schema_name,
            "source": r.source,
            "dedupe_key": r.dedupe_key,
            "valid": r.valid,
            "first_seen": r.first_seen.isoformat(),
            "last_seen": r.last_seen.isoformat(),
            "source_url": r.source_url,
        }

    if format == "json":

        async def gen_json() -> AsyncIterator[bytes]:
            yield b"["
            first = True
            async for r in rows():
                item = meta_of(r) | {"data": r.data, "errors": r.errors}
                yield (b"" if first else b",") + json.dumps(item, ensure_ascii=False, default=str).encode()
                first = False
            yield b"]"

        return StreamingResponse(gen_json(), media_type="application/json")

    async def gen_csv() -> AsyncIterator[bytes]:
        cols: list[str] | None = None
        buf = io.StringIO()
        w: Any = None
        async for r in rows():
            flat = _flatten(r.data)
            if cols is None:  # columns from the first record; anything new goes to `extra`
                cols = sorted(flat)
                w = csv.writer(buf)
                w.writerow([*meta, *cols, "extra"])
            extra = {k: v for k, v in flat.items() if k not in cols}
            m = meta_of(r)
            w.writerow([*(m[k] for k in meta), *(_cell(flat.get(c)) for c in cols), json.dumps(extra) if extra else ""])
            if buf.tell() > 64_000:
                yield buf.getvalue().encode()
                buf.seek(0)
                buf.truncate()
        if cols is None:
            csv.writer(buf).writerow(meta)
        yield buf.getvalue().encode()

    return StreamingResponse(
        gen_csv(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=records.csv"}
    )


def _flatten(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(_flatten(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def _cell(v: Any) -> Any:
    return json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v


@v1.get("/records/{record_id}", response_model=RecordOut, response_model_by_alias=True, tags=["records"])
async def get_record(record_id: int, st: ApiState = Depends(state)) -> RecordOut:
    async with st.sessions() as s:
        r = await s.get(Record, record_id)
        if r is None:
            raise HTTPException(404, "record not found")
        hist = (
            await s.scalars(
                select(RecordHistory).where(RecordHistory.record_id == record_id).order_by(RecordHistory.id)
            )
        ).all()
    return _record(
        r,
        history=[
            {
                "field": h.field,
                "old": h.old_value,
                "new": h.new_value,
                "at": h.changed_at.isoformat(),
                "job_id": str(h.job_id) if h.job_id else None,
            }
            for h in hist
        ],
    )


# ---- sites -------------------------------------------------------------------------------------------


@v1.post("/jobs/{job_id}/approve", tags=["jobs"])
async def approve(job_id: uuid.UUID, body: ApproveIn | None = None, st: ApiState = Depends(state)) -> dict[str, Any]:
    """A held job (needs_review) is right: store its records and lock its route on the site.
    `skip_checks: ["count"]` turns a check off for the site (e.g. when its shown count is unreliable)."""
    try:
        return await approve_job(
            job_id, PgProfileStore(st.sessions), st.sessions, skip_checks=body.skip_checks if body else None
        )
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        raise HTTPException(409, str(e)) from None


@v1.post("/jobs/{job_id}/reject", tags=["jobs"])
async def reject(job_id: uuid.UUID, st: ApiState = Depends(state)) -> dict[str, Any]:
    """A held job (needs_review) is wrong: nothing is stored and the site forgets the route it used."""
    try:
        return await reject_job(job_id, PgProfileStore(st.sessions), st.sessions)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        raise HTTPException(409, str(e)) from None


@v1.get("/sites", response_model=list[SiteOut], tags=["sites"])
async def list_sites(st: ApiState = Depends(state), limit: int = Query(100, ge=1, le=1000)) -> list[SiteOut]:
    async with st.sessions() as s:
        rows = (await s.scalars(select(Site).order_by(Site.updated_at.desc()).limit(limit))).all()
    return [SiteOut(domain=r.domain, profile=r.profile, updated_at=r.updated_at) for r in rows]


@v1.get("/sites/{domain}", response_model=SiteOut, tags=["sites"])
async def get_site(domain: str, st: ApiState = Depends(state)) -> SiteOut:
    p = await PgProfileStore(st.sessions).get(domain)
    if p is None:
        raise HTTPException(404, "no profile for this site yet")
    return SiteOut(domain=domain, profile=p.model_dump(mode="json"))


@v1.patch("/sites/{domain}", response_model=SiteOut, tags=["sites"])
async def patch_site(domain: str, body: SitePatch, st: ApiState = Depends(state)) -> SiteOut:
    """Override what the router learned (e.g. force stealth, set selectors, slow down a site)."""
    store = PgProfileStore(st.sessions)
    p = SiteProfile(domain=domain) if body.reset else (await store.get(domain) or SiteProfile(domain=domain))
    upd = body.model_dump(exclude_unset=True, exclude={"reset"})
    if "winning_route" in upd:
        wr = upd.pop("winning_route")
        if wr is not None and wr not in {r.label for r in Route}:
            raise HTTPException(422, f"winning_route must be one of {[r.label for r in Route]} or null")
        p.winning_route = Route[wr.upper()] if wr else None
        p.last_probe_at = None if wr is None else p.last_probe_at
    for k, v in upd.items():
        setattr(p, k, [] if v is None and k in ("skip_checks", "confirmed_routes") else v)
    if "search_url" in upd:
        p.search_url_unusable = False  # a person set it: use it, and its results need no first-run approval
        if p.search_url and (key := f"search_url:{p.search_url}") not in p.confirmed_routes:
            p.confirmed_routes.append(key)
    await store.put(p)
    return SiteOut(domain=domain, profile=p.model_dump(mode="json"))


# ---- schedules ---------------------------------------------------------------------------------------


def _schedule_out(sc: Schedule, jobs: list[Job] | None = None) -> ScheduleOut:
    return ScheduleOut(
        id=sc.id,
        name=sc.name,
        cron=sc.cron,
        enabled=sc.enabled,
        request=sc.request,
        webhook_url=sc.webhook_url,
        next_run_at=sc.next_run_at,
        last_run_at=sc.last_run_at,
        last_job_id=str(sc.last_job_id) if sc.last_job_id else None,
        runs=sc.runs or 0,
        created_at=sc.created_at,
        recent_jobs=[JobRef(id=str(j.id), status=j.status, domain=j.domain, route=j.route) for j in jobs or []],
    )


def _check_cron(expr: str) -> None:
    if not scheduler.valid_cron(expr):
        raise HTTPException(422, f"invalid cron expression {expr!r} (5 fields, UTC, or @hourly/@daily/...)")


def _job_fields(body: JobIn) -> tuple[dict[str, Any], str | None]:
    req = to_request(body)
    return req.model_dump(mode="json", exclude_none=True, by_alias=True), (
        str(body.webhook_url) if body.webhook_url else None
    )


@v1.post("/schedules", status_code=201, response_model=ScheduleOut, tags=["schedules"])
async def create_schedule(body: ScheduleIn, request: Request, st: ApiState = Depends(state)) -> ScheduleOut:
    """Re-run a job on a cron expression (UTC). Each run is a normal job (webhook included)."""
    _check_cron(body.cron)
    req, hook = _job_fields(body.job)
    async with st.sessions() as s, s.begin():
        if await s.scalar(select(Schedule.id).where(Schedule.name == body.name)):
            raise HTTPException(409, f"schedule {body.name!r} exists")
        sc = Schedule(
            name=body.name,
            cron=body.cron,
            request=req,
            webhook_url=hook,
            enabled=body.enabled,
            api_key_id=getattr(request.state, "api_key_id", None),
            next_run_at=scheduler.next_run(body.cron, utcnow()),
            runs=0,
        )
        s.add(sc)
        await s.flush()
        await s.refresh(sc)
    return _schedule_out(sc)


@v1.get("/schedules", response_model=list[ScheduleOut], tags=["schedules"])
async def list_schedules(st: ApiState = Depends(state)) -> list[ScheduleOut]:
    async with st.sessions() as s:
        rows = (await s.scalars(select(Schedule).order_by(Schedule.name))).all()
    return [_schedule_out(r) for r in rows]


async def _get_schedule(s: Any, schedule_id: int) -> Schedule:
    sc: Schedule | None = await s.get(Schedule, schedule_id)
    if sc is None:
        raise HTTPException(404, "schedule not found")
    return sc


@v1.get("/schedules/{schedule_id}", response_model=ScheduleOut, tags=["schedules"])
async def get_schedule(schedule_id: int, st: ApiState = Depends(state)) -> ScheduleOut:
    async with st.sessions() as s:
        sc = await _get_schedule(s, schedule_id)
        q = select(Job).where(Job.schedule_id == schedule_id).order_by(Job.created_at.desc()).limit(20)
        jobs = list((await s.scalars(q)).all())
    return _schedule_out(sc, jobs)


@v1.patch("/schedules/{schedule_id}", response_model=ScheduleOut, tags=["schedules"])
async def patch_schedule(schedule_id: int, body: SchedulePatch, st: ApiState = Depends(state)) -> ScheduleOut:
    async with st.sessions() as s, s.begin():
        sc = await _get_schedule(s, schedule_id)
        if body.cron is not None:
            _check_cron(body.cron)
            sc.cron = body.cron
            sc.next_run_at = scheduler.next_run(body.cron, utcnow())
        if body.job is not None:
            sc.request, sc.webhook_url = _job_fields(body.job)
        if body.enabled is not None:
            if body.enabled and not sc.enabled:
                sc.next_run_at = scheduler.next_run(sc.cron, utcnow())  # don't fire a backlog on resume
            sc.enabled = body.enabled
    return _schedule_out(sc)


@v1.delete("/schedules/{schedule_id}", status_code=204, tags=["schedules"])
async def delete_schedule(schedule_id: int, st: ApiState = Depends(state)) -> Response:
    async with st.sessions() as s, s.begin():
        await s.delete(await _get_schedule(s, schedule_id))
    return Response(status_code=204)


@v1.post("/schedules/{schedule_id}/run", status_code=202, response_model=JobRef, tags=["schedules"])
async def run_schedule_now(schedule_id: int, st: ApiState = Depends(state)) -> JobRef:
    """Submit one run now (the regular cadence is unchanged)."""
    async with st.sessions() as s, s.begin():
        jid = await scheduler.submit_schedule(s, await _get_schedule(s, schedule_id), utcnow())
    await st.enqueue(jid)
    return JobRef(id=str(jid), status="queued")


# ---- app ---------------------------------------------------------------------------------------------


async def health(request: Request, response: Response) -> dict[str, Any]:
    st: ApiState = request.app.state.carstat
    checks: dict[str, Any] = {}
    try:
        async with st.sessions() as s:
            await s.execute(text("select 1"))
        checks["postgres"] = "ok"
    except Exception as e:  # pragma: no cover
        checks["postgres"] = f"error: {type(e).__name__}"
    try:
        await st.redis.ping()
        checks["redis"] = "ok"
    except Exception as e:  # pragma: no cover
        checks["redis"] = f"error: {type(e).__name__}"
    ok = all(v == "ok" for v in checks.values())
    response.status_code = 200 if ok else 503
    return {"status": "ok" if ok else "degraded", "version": __version__, **checks}


_UI = Path(__file__).parent / "static" / "ui.html"


async def ui() -> Response:
    """Minimal web UI (static page; it calls the API with the key you paste, kept in localStorage)."""
    return Response(_UI.read_bytes(), media_type="text/html; charset=utf-8")


async def metrics(request: Request) -> Response:
    """Prometheus text format. Unauthenticated like /health: bind the API to localhost or a private network."""
    from carstat.ops.metrics import CONTENT_TYPE, render

    st: ApiState = request.app.state.carstat
    return Response(await render(st.sessions, st.redis), media_type=CONTENT_TYPE)


def create_app(api_state: ApiState | None = None, settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if api_state is not None:
            app.state.carstat = api_state
            yield
            return
        from arq import create_pool
        from arq.connections import RedisSettings

        from carstat.storage.db import make_engine, make_sessionmaker
        from carstat.workers.tasks import enqueue

        s = settings or get_settings()
        engine = make_engine(s.database_url)
        redis = await create_pool(RedisSettings.from_dsn(s.redis_url))

        async def _enqueue(job_id: uuid.UUID) -> None:
            await enqueue(redis, job_id, "light")

        app.state.carstat = ApiState(s, make_sessionmaker(engine), redis, _enqueue)
        try:
            yield
        finally:
            await redis.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Carstat",
        version=__version__,
        description="Universal scraping API: api-anything + Scrapling behind one router. Auth: X-API-Key.",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def rate_headers(request: Request, call_next: Any) -> Response:
        resp: Response = await call_next(request)
        rate = getattr(request.state, "rate", None)
        if rate:
            resp.headers["X-RateLimit-Limit"], resp.headers["X-RateLimit-Remaining"] = str(rate[0]), str(rate[1])
        return resp

    app.add_api_route("/health", health, methods=["GET"], tags=["ops"])
    app.add_api_route("/ui", ui, methods=["GET"], include_in_schema=False)
    app.add_api_route("/", lambda: RedirectResponse("/ui"), methods=["GET"], include_in_schema=False)
    app.add_api_route("/metrics", metrics, methods=["GET"], tags=["ops"], include_in_schema=False)
    app.include_router(v1)
    return app
