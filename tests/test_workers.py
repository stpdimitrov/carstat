"""Worker task logic with a fake router: light -> browser escalation, retries, webhooks, fan-out."""

import uuid

import pytest
from arq import Retry

from carstat.app import App
from carstat.config import Settings
from carstat.core.models import AdapterResult, FetchRequest, Outcome, Route
from carstat.core.router import Router
from carstat.service import submit_job
from carstat.storage.models import Job
from carstat.storage.profiles import PgProfileStore
from carstat.workers import tasks, webhooks
from carstat.workers.limiter import DomainLimiter


class Fake:
    def __init__(self, route, outcomes, data=None):
        self.route, self.outcomes, self.calls = route, list(outcomes), 0
        self.data = data or {"name": f"item via {route.label}", "price": "10 EUR"}

    def skip_reason(self, req, profile):
        if self.route <= Route.LEARN:
            return "html only"
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        self.calls += 1
        o = self.outcomes.pop(0) if self.outcomes else Outcome.FAILED
        if isinstance(o, Exception):
            raise o
        return AdapterResult(outcome=o, detail=o.value, data=self.data if o == Outcome.OK else None, raw=b"<p>x</p>")


class Queue:
    """Stands in for ArqRedis.enqueue_job."""

    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, fn, job_id, start_route, **kw):
        self.jobs.append((fn, job_id, start_route, kw["_queue_name"]))


@pytest.fixture
def hooks(monkeypatch):
    sent = []

    async def send(url, payload, timeout_s=10, attempts=3):
        sent.append((url, payload))
        return {"ok": True, "status": 200, "attempts": 1}

    monkeypatch.setattr(webhooks, "send", send)
    return sent


def state(sessions, redis, **outs):
    adapters = {r: Fake(r, outs.get(r.label, [])) for r in Route}
    router = Router(list(adapters.values()), PgProfileStore(sessions))
    settings = Settings(max_tries=2, limiter_max_wait_s=5, light_rate_per_min=600, browser_rate_per_min=600)
    q = Queue()
    st = tasks.WorkerState(settings, App(settings, router, sessions), DomainLimiter(redis), q)
    return st, adapters, q


async def job(sessions, url="https://shop.example/p/1", hook="https://hooks.example/x"):
    j = await submit_job(sessions, FetchRequest(url=url), webhook_url=hook)
    return str(j.id)


async def get(sessions, jid):
    async with sessions() as s:
        return await s.get(Job, uuid.UUID(jid))


async def test_light_pool_finishes_static_page(sessions, redis, hooks):
    st, ad, q = state(sessions, redis, http=[Outcome.OK])
    jid = await job(sessions)
    assert await tasks._run(st, jid, "light", None) == "done"
    j = await get(sessions, jid)
    assert j.status == "done" and j.route == "http" and j.queue == "light" and j.tries == 1
    assert j.stats["new"] == 1 and j.stats["webhook"]["ok"]
    assert q.jobs == [] and hooks[0][1]["status"] == "done"
    assert ad[Route.BROWSER].calls == 0


async def test_needs_js_escalates_to_browser_pool_and_continues(sessions, redis, hooks):
    st, ad, q = state(sessions, redis, http=[Outcome.NEEDS_JS], browser=[Outcome.OK])
    jid = await job(sessions)
    assert (await tasks._run(st, jid, "light", None)).startswith("escalated")
    assert q.jobs == [("run_browser", jid, int(Route.BROWSER), "carstat:browser")]
    j = await get(sessions, jid)
    assert j.status == "queued" and not hooks  # not terminal yet: no webhook
    assert await tasks.run_browser({"state": st}, jid, int(Route.BROWSER)) == "done"
    j = await get(sessions, jid)
    assert j.status == "done" and j.route == "browser" and j.queue == "browser" and j.tries == 2
    assert [a["route"] for a in j.attempts if a["outcome"] != "skipped"] == ["http", "browser"]
    assert ad[Route.STEALTH].calls == 0 and len(hooks) == 1


async def test_block_escalates_straight_to_stealth(sessions, redis, hooks):
    st, ad, q = state(sessions, redis, http=[Outcome.BLOCKED], stealth=[Outcome.OK])
    jid = await job(sessions)
    await tasks._run(st, jid, "light", None)
    assert q.jobs[0][2] == int(Route.STEALTH)
    assert await tasks._run(st, jid, "browser", Route.STEALTH) == "done"
    assert ad[Route.BROWSER].calls == 0


async def test_adapter_crash_is_contained_by_router(sessions, redis, hooks):
    st, _, q = state(sessions, redis, http=[RuntimeError("boom")])
    jid = await job(sessions)
    assert (await tasks._run(st, jid, "light", None)).startswith("escalated")  # crash = failed rung
    assert q.jobs[0][2] == int(Route.BROWSER)


async def test_crash_retries_then_finalizes_as_error(sessions, redis, hooks, monkeypatch):
    st, _, _ = state(sessions, redis)

    async def boom(req):
        raise RuntimeError("boom")

    monkeypatch.setattr(st.app.router, "fetch", boom)
    jid = await job(sessions)
    with pytest.raises(Retry):
        await tasks._run(st, jid, "light", None)
    j = await get(sessions, jid)
    assert j.status == "queued" and j.tries == 1 and "boom" in j.error
    assert await tasks._run(st, jid, "light", None) == "error"
    j = await get(sessions, jid)
    assert j.status == "error" and j.tries == 2 and hooks[0][1]["status"] == "error"


async def test_terminal_job_is_skipped(sessions, redis, hooks):
    st, ad, _ = state(sessions, redis, http=[Outcome.OK])
    jid = await job(sessions)
    await tasks._run(st, jid, "light", None)
    assert await tasks._run(st, jid, "light", None) == "skip"
    assert ad[Route.HTTP].calls == 1


async def test_busy_domain_defers_instead_of_blocking(sessions, redis, hooks):
    st, ad, _ = state(sessions, redis, http=[Outcome.OK])
    st.settings.limiter_max_wait_s = 0.5
    assert await st.limiter.try_lease("shop.example", st.settings.light_concurrency, "x", 60)
    for i in range(st.settings.light_concurrency - 1):
        await st.limiter.try_lease("shop.example", st.settings.light_concurrency, f"y{i}", 60)
    jid = await job(sessions)
    with pytest.raises(Retry):
        await tasks._run(st, jid, "light", None)
    assert ad[Route.HTTP].calls == 0 and (await get(sessions, jid)).status == "queued"


async def test_query_fans_out_and_parent_closes(sessions, redis, hooks):
    st, _, q = state(sessions, redis)

    class AA:  # discover() is patched below; the instance only has to exist
        pass

    st.app.apianything = AA()  # type: ignore[assignment]
    cands = [
        {"site": "alpha", "domain": "alpha.example", "op": "search", "args": {"q": "lamp"}},
        {"site": "beta", "domain": "beta.example", "op": "find", "args": {"text": "lamp"}},
    ]

    async def fake_discover(aa, query, limit):
        assert query == "lamp" and limit == st.settings.discovery_max_sites
        return cands

    tasks.discover, orig = fake_discover, tasks.discover  # type: ignore[assignment]
    try:
        parent = await submit_job(sessions, FetchRequest(query="lamp"), webhook_url="https://hooks.example/p")
        out = await tasks._run(st, str(parent.id), "light", None)
    finally:
        tasks.discover = orig  # type: ignore[assignment]
    assert out == "fanned out to 2 sites" and len(q.jobs) == 2
    async with sessions() as s:
        p = await s.get(Job, parent.id)
        assert p.status == "running" and p.stats["sites"] == ["alpha", "beta"]

    # children finish (their own router runs are covered elsewhere): mark terminal, then finalize
    kids = [uuid.UUID(j[1]) for j in q.jobs]
    async with sessions() as s, s.begin():
        for k, status in zip(kids, ["done", "no_data"], strict=True):
            c = await s.get(Job, k)
            assert c.request["site"] in {"alpha", "beta"} and c.request["op"] in {"search", "find"}
            c.status, c.stats = status, {"new": 3 if status == "done" else 0}
    await tasks._finalize(st, kids[0])
    async with sessions() as s:
        p = await s.get(Job, parent.id)
    assert p.status == "done" and p.stats["new"] == 3
    assert p.stats["children_status"] == {"done": 1, "no_data": 1}
    assert [h[1]["job_id"] for h in hooks] == [str(parent.id)]


async def test_single_candidate_runs_inline(sessions, redis, hooks):
    from carstat.discovery.fanout import fan_out

    parent = await submit_job(sessions, FetchRequest(query="lamp"))

    async def one(q, n):
        return [{"site": "alpha", "domain": None, "op": "search", "args": {}}]

    assert await fan_out(parent.id, sessions, one, 5) == []


async def test_arq_end_to_end_light_then_browser(sessions, redis, hooks):
    """Real arq queues + workers in burst mode: API-style enqueue -> light -> escalate -> browser."""
    from arq import Worker, create_pool
    from arq.connections import RedisSettings

    from carstat.workers.settings import worker_settings
    from tests.conftest import REDIS_URL

    st, ad, _ = state(sessions, redis, http=[Outcome.NEEDS_JS], browser=[Outcome.OK])
    st.settings.redis_url = REDIS_URL
    pool = await create_pool(RedisSettings.from_dsn(REDIS_URL))
    try:
        jid = await job(sessions)
        await tasks.enqueue(pool, jid, "light")
        for name in ("light", "browser"):
            ws = worker_settings(name, st.settings)
            w = Worker(
                functions=ws.functions,
                queue_name=ws.queue_name,
                redis_pool=pool,
                on_startup=ws.on_startup,
                on_shutdown=ws.on_shutdown,
                ctx={"settings": st.settings, "app": st.app},
                burst=True,
                poll_delay=0.05,
                handle_signals=False,
            )
            await w.main()
            await w.close()
        j = await get(sessions, jid)
        assert j.status == "done" and j.route == "browser" and j.tries == 2
        assert ad[Route.HTTP].calls == 1 and ad[Route.BROWSER].calls == 1 and len(hooks) == 1
    finally:
        await pool.aclose()


async def test_caller_ceiling_ends_on_light_pool(sessions, redis, hooks):
    st, ad, q = state(sessions, redis, http=[Outcome.NEEDS_JS])
    j = await submit_job(sessions, FetchRequest(url="https://shop.example/p/1", max_route=Route.HTTP))
    assert await tasks._run(st, str(j.id), "light", None) == "needs_human"
    assert q.jobs == [] and ad[Route.BROWSER].calls == 0


async def test_finished_job_goes_through_alerts(sessions, redis, hooks):
    st, _, _ = state(sessions, redis, http=[Outcome.BLOCKED], stealth=[Outcome.BLOCKED])
    seen = []

    class Rec:
        enabled = True

        async def check_job(self, job, profile):
            seen.append((job["status"], job["domain"], profile.failure_count if profile else None))
            return []

    st.alerter = Rec()  # type: ignore[assignment]
    jid = await job(sessions)
    await tasks._run(st, jid, "light", None)  # escalates to stealth: not finished, no alert
    assert seen == []
    assert await tasks._run(st, jid, "browser", Route.STEALTH) == "needs_human"
    assert seen == [("needs_human", "shop.example", 1)]


def test_scheduler_cron_runs_on_light_pool_only():
    from carstat.workers.settings import worker_settings

    light, browser = worker_settings("light", Settings()), worker_settings("browser", Settings())
    assert [c.name for c in light.cron_jobs] == ["cron:scheduler_tick"]
    assert not hasattr(browser, "cron_jobs")
    assert not hasattr(worker_settings("light", Settings(scheduler_enabled=False)), "cron_jobs")
