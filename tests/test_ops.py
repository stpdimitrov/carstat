"""Phase 4 ops: logs, scheduler, alerts, metrics, fast Cloudflare path."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from carstat.config import Settings
from carstat.core.models import FetchRequest, utcnow
from carstat.core.router.profiles import SiteProfile
from carstat.ops import scheduler
from carstat.ops.alerts import Alerter
from carstat.ops.logs import JsonFormatter, job_ctx
from carstat.storage.models import Job, Schedule

# ---- logs -------------------------------------------------------------------------------------------


def test_json_logs_carry_job_context_and_extras():
    rec = logging.makeLogRecord({"name": "carstat.x", "levelname": "INFO", "msg": "done %s", "args": ("ok",)})
    rec.domain = "shop.example"
    token = job_ctx.set({"job_id": "j1", "pool": "light"})
    try:
        out = json.loads(JsonFormatter().format(rec))
    finally:
        job_ctx.reset(token)
    assert out["msg"] == "done ok" and out["job_id"] == "j1" and out["pool"] == "light"
    assert out["domain"] == "shop.example" and out["lvl"] == "INFO" and out["ts"].endswith("+00:00")


# ---- scheduler --------------------------------------------------------------------------------------


def test_cron_helpers():
    assert scheduler.valid_cron("*/15 * * * *") and scheduler.valid_cron("@daily")
    assert not scheduler.valid_cron("every day") and not scheduler.valid_cron("61 * * * *")
    t = datetime(2026, 1, 1, 10, 7, tzinfo=UTC)
    assert scheduler.next_run("*/15 * * * *", t) == datetime(2026, 1, 1, 10, 15, tzinfo=UTC)


async def add_schedule(sessions, name, cron="*/5 * * * *", due=True, enabled=True):
    async with sessions() as s, s.begin():
        sc = Schedule(
            name=name,
            cron=cron,
            request=FetchRequest(url=f"https://{name}.example/").model_dump(mode="json", exclude_none=True),
            enabled=enabled,
            next_run_at=utcnow() - timedelta(minutes=1) if due else utcnow() + timedelta(hours=1),
            runs=0,
        )
        s.add(sc)
        await s.flush()
        return sc.id


async def test_tick_submits_due_schedules_once(sessions):
    queued = []

    async def enq(jid):
        queued.append(jid)

    due = await add_schedule(sessions, "due")
    await add_schedule(sessions, "later", due=False)
    await add_schedule(sessions, "paused", enabled=False)
    now = utcnow()
    r1, r2 = await asyncio.gather(scheduler.tick(sessions, enq, now), scheduler.tick(sessions, enq, now))
    assert r1["submitted"] + r2["submitted"] == 1 and len(queued) == 1  # SKIP LOCKED: no double submit
    async with sessions() as s:
        sc = await s.get(Schedule, due)
        job = await s.get(Job, queued[0])
    assert job.schedule_id == due and job.status == "queued" and job.request["url"] == "https://due.example/"
    assert sc.runs == 1 and sc.last_job_id == job.id and sc.next_run_at > now
    assert sc.next_run_at == scheduler.next_run("*/5 * * * *", now)


async def test_tick_skips_while_previous_run_is_unfinished(sessions):
    queued = []

    async def enq(jid):
        queued.append(jid)

    sid = await add_schedule(sessions, "slow")
    await scheduler.tick(sessions, enq)
    async with sessions() as s, s.begin():
        (await s.get(Schedule, sid)).next_run_at = utcnow() - timedelta(seconds=1)
    assert await scheduler.tick(sessions, enq) == {"submitted": 0, "skipped": 1}
    async with sessions() as s, s.begin():
        (await s.get(Job, queued[0])).status = "done"
        (await s.get(Schedule, sid)).next_run_at = utcnow() - timedelta(seconds=1)
    assert (await scheduler.tick(sessions, enq))["submitted"] == 1
    async with sessions() as s:
        assert len((await s.scalars(select(Job).where(Job.schedule_id == sid))).all()) == 2


# ---- alerts -----------------------------------------------------------------------------------------


@pytest.fixture
def hook(monkeypatch):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "carstat.ops.alerts.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    return calls


def job(status, domain="shop.example"):
    attempts = [{"route": "http", "outcome": "blocked", "detail": "cloudflare challenge"}]
    return {"id": "j1", "status": status, "domain": domain, "attempts": attempts}


async def test_needs_human_alerts_once_per_cooldown(redis, hook):
    a = Alerter(Settings(alert_webhook_url="https://hooks.example/alert"), redis)
    assert await a.check_job(job("needs_human"), None) == ["needs_human"]
    assert await a.check_job(job("needs_human"), None) == []  # cooling down
    assert await a.check_job(job("needs_human", "other.example"), None) == ["needs_human"]
    assert len(hook) == 2 and "shop.example needs a human" in hook[0]["text"]
    assert "cloudflare challenge" in hook[0]["text"] and hook[0]["kind"] == "needs_human"


async def test_needs_review_alert_lists_reasons(redis, hook):
    a = Alerter(Settings(alert_webhook_url="https://hooks.example/alert"), redis)
    held = {**job("needs_review"), "stats": {"review": {"reasons": ["only 0 of 5 items match acme"]}}}
    assert await a.check_job(held, None) == ["needs_review"]
    assert "needs your review" in hook[0]["text"] and "only 0 of 5 items match acme" in hook[0]["text"]
    assert await a.check_job(job("rejected"), None) == []


async def test_failure_streak_alert(redis, hook):
    a = Alerter(Settings(alert_webhook_url="https://hooks.example/alert", alert_failure_streak=3), redis)
    p = SiteProfile(domain="shop.example", failure_count=2)
    assert await a.check_job(job("error"), p) == []
    p.failure_count = 3
    assert await a.check_job(job("error"), p) == ["failure_streak"]
    assert await a.check_job(job("done"), p) == []
    assert "failed 3 jobs in a row" in hook[0]["text"]


async def test_alerts_off_without_channels(redis):
    a = Alerter(Settings(), redis)
    assert not a.enabled and await a.check_job(job("needs_human"), None) == []


async def test_email_channel(redis, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent.append(("starttls",))

        def login(self, u, p):
            sent.append(("login", u))

        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["Subject"]))

    monkeypatch.setattr("carstat.ops.alerts.smtplib.SMTP", FakeSMTP)
    s = Settings(alert_email_to="ops@example.com", smtp_host="smtp.example.com", smtp_user="u", smtp_password="p")
    assert await Alerter(s, redis).check_job(job("needs_human"), None) == ["needs_human"]
    assert sent == [
        ("connect", "smtp.example.com", 587),
        ("starttls",),
        ("login", "u"),
        ("send", "ops@example.com", "Carstat: shop.example needs a human"),
    ]


async def test_broken_channel_never_raises(redis, monkeypatch):
    def handler(request):
        return httpx.Response(500)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "carstat.ops.alerts.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    a = Alerter(Settings(alert_webhook_url="https://hooks.example/alert"), redis)
    assert await a.check_job(job("needs_human"), None) == ["needs_human"]


# ---- fast Cloudflare path ---------------------------------------------------------------------------


class FakePage:
    def __init__(self, html, frame=None):
        self.html, self._frame = html, frame

    def frame(self, url=None):
        return self._frame


async def test_solver_skipped_without_markers_and_used_with_them(monkeypatch):
    from scrapling.engines.toolbelt.convertor import ResponseFactory
    from scrapling.fetchers import AsyncStealthySession

    from carstat.adapters.scrapling.sessions import _fast_solver_session

    calls = []

    async def real_solver(self, page, _attempts=0):
        calls.append(page.html)

    async def content(page, max_retries=20):
        return page.html

    monkeypatch.setattr(AsyncStealthySession, "_cloudflare_solver", real_solver)
    monkeypatch.setattr(ResponseFactory, "_get_async_page_content", content)
    cls = _fast_solver_session()
    sess = cls.__new__(cls)  # no browser: only the solver hook is exercised
    await sess._cloudflare_solver(FakePage("<html><h1>Products</h1></html>"))
    assert calls == []
    challenge = "<script>window._cf_chl_opt={cType: 'managed'}</script>"
    turnstile = '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
    for html in (challenge, turnstile):
        await sess._cloudflare_solver(FakePage(html))
    await sess._cloudflare_solver(FakePage("<p>x</p>", frame=object()))  # challenge iframe present
    assert len(calls) == 3
