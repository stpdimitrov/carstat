"""arq tasks. Two pools, two queues:

- light  : api-anything catalog/learn + Scrapling HTTP. Many concurrent jobs.
- browser: Scrapling browser + stealth. Few concurrent jobs (memory heavy), stricter per-domain limits.

A job always starts on light. If the router needs a browser rung it returns ESCALATE and the job is
re-queued on browser, continuing from that rung (attempts accumulate on the job row).
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from arq import Retry

from carstat.adapters.apianything import discover
from carstat.app import App, build_app
from carstat.config import Settings, get_settings
from carstat.core.models import Route
from carstat.discovery.fanout import fan_out, maybe_finish_parent, wants_discovery
from carstat.ops import scheduler
from carstat.ops.alerts import Alerter
from carstat.ops.logs import job_ctx
from carstat.service import TERMINAL, JobOutcome, execute_job, request_of
from carstat.storage.models import Job
from carstat.workers import webhooks
from carstat.workers.limiter import DomainLimiter, LimitTimeout

log = logging.getLogger("carstat.worker")

QUEUES = {"light": "carstat:light", "browser": "carstat:browser"}
TASKS = {"light": "run_light", "browser": "run_browser"}


@dataclass
class WorkerState:
    settings: Settings
    app: App
    limiter: DomainLimiter
    redis: Any  # ArqRedis: enqueue + limiter
    alerter: Alerter | None = None


async def enqueue(
    redis: Any, job_id: uuid.UUID | str, pool: str = "light", start_route: Route | None = None, *, defer_s: float = 0
) -> None:
    await redis.enqueue_job(
        TASKS[pool],
        str(job_id),
        int(start_route) if start_route else None,
        _queue_name=QUEUES[pool],
        _job_id=f"{job_id}:{pool}:{uuid.uuid4().hex[:8]}",
        _defer_by=defer_s or None,
    )


def backoff_s(tries: int, base: float = 5, cap: float = 300) -> float:
    """Exponential backoff with full jitter."""
    return random.uniform(base, min(cap, base * 2**tries))


# ---- lifecycle -------------------------------------------------------------------------------------


async def startup(ctx: dict[str, Any]) -> None:
    settings = ctx.get("settings") or get_settings()
    stack = AsyncExitStack()
    app: App = ctx["app"] if ctx.get("app") else await stack.enter_async_context(build_app(settings))
    ctx["stack"] = stack
    ctx["state"] = WorkerState(
        settings, app, DomainLimiter(ctx["redis"]), ctx["redis"], Alerter(settings, ctx["redis"])
    )


async def shutdown(ctx: dict[str, Any]) -> None:
    if ctx.get("stack"):
        await ctx["stack"].aclose()


# ---- tasks -------------------------------------------------------------------------------------------


async def run_light(ctx: dict[str, Any], job_id: str, start_route: int | None = None) -> str:
    return await _logged(ctx["state"], job_id, "light", Route(start_route) if start_route else None)


async def run_browser(ctx: dict[str, Any], job_id: str, start_route: int | None = None) -> str:
    return await _logged(ctx["state"], job_id, "browser", Route(start_route) if start_route else None)


async def scheduler_tick(ctx: dict[str, Any]) -> dict[str, int]:
    st: WorkerState = ctx["state"]
    assert st.app.sessions is not None

    async def _enqueue(jid: uuid.UUID) -> None:
        await enqueue(st.redis, jid, "light")

    return await scheduler.tick(st.app.sessions, _enqueue, batch=st.settings.scheduler_batch)


async def _logged(st: WorkerState, job_id: str, pool: str, start_route: Route | None) -> str:
    token = job_ctx.set({"job_id": job_id, "pool": pool})
    t0 = time.monotonic()
    try:
        out = await _run(st, job_id, pool, start_route)
        log.info("job %s", out, extra={"outcome": out, "ms": int((time.monotonic() - t0) * 1000)})
        return out
    finally:
        job_ctx.reset(token)


async def _run(st: WorkerState, job_id: str, pool: str, start_route: Route | None) -> str:
    sessions = st.app.sessions
    assert sessions is not None, "workers need the database"
    jid = uuid.UUID(job_id)
    async with sessions() as s:
        job = await s.get(Job, jid)
        if job is None or job.status in TERMINAL:
            return "skip"
        req = request_of(job)
        tries = job.tries or 0

    if pool == "light" and job.parent_id is None and wants_discovery(job) and st.app.apianything is not None:
        aa = st.app.apianything

        async def _discover(q: str, n: int) -> list[dict[str, Any]]:
            return await discover(aa, q, n)

        children = await fan_out(jid, sessions, _discover, st.settings.discovery_max_sites)
        for c in children:
            await enqueue(st.redis, c, "light")
        if children:
            return f"fanned out to {len(children)} sites"

    key = req.domain or req.site or "apianything"
    profile = await st.app.router.profiles.get(key)
    s_ = st.settings
    if pool == "light":
        rate, conc, lease = s_.light_rate_per_min, s_.light_concurrency, s_.light_job_timeout_s
    else:
        stealthy = start_route == Route.STEALTH or bool(profile and profile.needs_stealth)
        rate = s_.stealth_rate_per_min if stealthy else s_.browser_rate_per_min
        conc, lease = s_.browser_concurrency, s_.browser_task_timeout_s
    if profile:
        rate = profile.rate_per_min or rate
        conc = profile.max_concurrency or conc

    try:
        async with st.limiter.slot(
            key, rate_per_min=rate, max_concurrency=conc, lease_s=lease, max_wait_s=s_.limiter_max_wait_s
        ):
            out: JobOutcome = await execute_job(
                jid,
                st.app.router,
                sessions,
                pool_max=Route.HTTP if pool == "light" else None,
                start_route=start_route,
                queue=pool,
            )
    except LimitTimeout as e:
        log.info("job %s deferred: %s busy", jid, e.domain)
        raise Retry(defer=e.retry_after_s + random.uniform(0, 5)) from None
    except Exception:
        if tries + 1 < s_.max_tries:
            async with sessions() as s, s.begin():
                j = await s.get(Job, jid)
                if j is not None:
                    j.status = "queued"  # error text stays in job.error for debugging
                    j.finished_at = None
            raise Retry(defer=backoff_s(tries + 1)) from None
        await _finalize(st, jid)
        return "error"

    if out.escalate_to is not None:
        await enqueue(st.redis, jid, "browser", out.escalate_to)
        return f"escalated to {out.escalate_to.label}"
    await _finalize(st, jid)
    return out.result.status.value


async def _finalize(st: WorkerState, jid: uuid.UUID) -> None:
    sessions = st.app.sessions
    assert sessions is not None
    async with sessions() as s:
        job = await s.get(Job, jid)
    if job is None:
        return
    await _notify(st, job)
    await _alert(st, job)
    if job.parent_id:
        parent = await maybe_finish_parent(job.parent_id, sessions)
        if parent is not None:
            await _notify(st, parent)


async def _alert(st: WorkerState, job: Job) -> None:
    if st.alerter is None or not st.alerter.enabled:
        return
    req = request_of(job)
    key = job.domain or req.domain or req.site
    profile = await st.app.router.profiles.get(key) if key else None
    info = {
        "id": str(job.id),
        "status": job.status,
        "domain": key,
        "route": job.route,
        "attempts": job.attempts,
        "error": job.error,
        "stats": job.stats,
    }
    try:
        await st.alerter.check_job(info, profile)
    except Exception:  # alerts must never fail a job
        log.exception("alert check failed")


async def _notify(st: WorkerState, job: Job) -> None:
    if not job.webhook_url:
        return
    payload = {
        "job_id": str(job.id),
        "status": job.status,
        "route": job.route,
        "domain": job.domain,
        "stats": job.stats,
        "parent_id": str(job.parent_id) if job.parent_id else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
    result = await webhooks.send(job.webhook_url, payload, st.settings.webhook_timeout_s)
    sessions = st.app.sessions
    assert sessions is not None
    async with sessions() as s, s.begin():
        j = await s.get(Job, job.id)
        if j is not None:
            j.stats = {**(j.stats or {}), "webhook": result}
