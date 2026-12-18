"""Postgres integration: migrations, site profiles, job pipeline, dedupe, history, raw re-normalization."""

from sqlalchemy import func, select

from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import Router, SiteProfile
from carstat.service import approve_job, renormalize_raw, run_job
from carstat.storage.models import Job, RawResponse, Record, RecordHistory, Site
from carstat.storage.profiles import PgProfileStore
from carstat.storage.repository import read_body


class OneShot:
    """Adapter returning queued results; lets tests script what a site returns."""

    def __init__(self, route, results):
        self.route = route
        self.results = list(results)

    def skip_reason(self, req, profile):
        return None

    async def run(self, req, profile):
        return self.results.pop(0)


def iaai(price="$86,067 USD", vin="WBA13FK05VC******"):
    return AdapterResult(
        outcome=Outcome.OK,
        data={
            "columns": ["title", "url", "details"],
            "rows": [
                [
                    "2027 BMW 550 XE",
                    "https://www.iaai.com/VehicleDetail/46810409~US",
                    f"Stock #: 46310210 | 3,528 mi | VIN {vin} | ACV {price}",
                ]
            ],
        },
        meta={"apianything": {"site": "iaai", "op": "searchVehicles"}},
    )


def router_with(sessions, *results):
    return Router([OneShot(Route.CATALOG, results)], PgProfileStore(sessions))


async def test_profile_store_roundtrip(sessions):
    store = PgProfileStore(sessions)
    assert await store.get("a.com") is None
    await store.put(SiteProfile(domain="a.com", winning_route=Route.HTTP, failure_count=2))
    await store.put(SiteProfile(domain="a.com", winning_route=Route.STEALTH, needs_stealth=True))
    p = await store.get("a.com")
    assert p.winning_route == Route.STEALTH and p.needs_stealth
    async with sessions() as s:
        row = await s.get(Site, "a.com")
        assert row.winning_route == "stealth" and row.needs_stealth


async def test_job_pipeline_stores_raw_records_and_history(sessions):
    req = FetchRequest(query="BMW 550 lots", site="iaai.com")
    r = router_with(sessions, iaai(), iaai(), iaai(price="$79,500 USD"))

    out1 = await run_job(req, r, sessions)  # a new route on the site: held until a person approves it once
    assert out1.result.status == JobStatus.NEEDS_REVIEW
    assert out1.stats["review"]["route_key"] == "api:iaai:searchVehicles"
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Record)) == 0
    approved = await approve_job(out1.job_id, r.profiles, sessions)
    assert {k: approved[k] for k in ("new", "schema")} == {"new": 1, "schema": "vehicle"}
    assert "api:iaai:searchVehicles" in (await r.profiles.get("iaai.com")).confirmed_routes

    out2 = await run_job(req, r, sessions)  # same data -> unchanged, raw body deduped
    assert out2.stats["unchanged"] == 1

    out3 = await run_job(req, r, sessions)  # ACV drop -> history
    assert out3.stats["updated"] == 1

    async with sessions() as s:
        rec = (await s.scalars(select(Record))).one()
        assert rec.schema_name == "vehicle" and rec.source == "iaai"
        assert rec.dedupe_key == "v:WBA13FK05VC******:iaai:46310210"
        assert rec.data["attributes"]["acv"] == "$79,500 USD" and rec.data["make"] == "BMW"
        assert rec.first_seen < rec.last_seen
        hist = (await s.scalars(select(RecordHistory))).all()
        changes = {h.field: (h.old_value, h.new_value) for h in hist}
        assert set(changes) == {"attributes.acv", "description"}
        assert changes["attributes.acv"] == ("$86,067 USD", "$79,500 USD")
        raws = (await s.scalars(select(RawResponse).order_by(RawResponse.id))).all()
        assert len(raws) == 3
        assert raws[0].body is not None and raws[1].body is None and raws[1].storage_key == f"dup:{raws[0].id}"
        assert b"BMW 550" in read_body(raws[0])
        jobs = (await s.scalars(select(Job).order_by(Job.created_at))).all()
        assert [j.status for j in jobs] == ["done"] * 3 and jobs[0].route == "catalog"
        assert jobs[0].attempts[0]["route"] == "catalog"


async def test_invalid_rows_are_stored_with_errors_and_never_overwrite_valid(sessions):
    bad = AdapterResult(
        outcome=Outcome.OK,
        data=[{"title": "Car", "vin": "BADVIN", "url": "https://x.com/lot/123456"}],
    )
    req = FetchRequest(url="https://x.com/lot/123456", schema="vehicle")
    out = await run_job(req, router_with(sessions, bad), sessions)
    assert out.stats["invalid"] == 1
    async with sessions() as s:
        rec = (await s.scalars(select(Record))).one()
        assert rec.valid is False and rec.errors[0]["loc"] == "vin" and rec.data["vin"] == "BADVIN"


async def test_needs_human_job_recorded_without_records(sessions):
    blocked = AdapterResult(outcome=Outcome.FAILED, detail="nope")
    out = await run_job(FetchRequest(query="zzz"), router_with(sessions, blocked), sessions)
    assert out.result.status == JobStatus.NEEDS_HUMAN
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Record)) == 0
        job = (await s.scalars(select(Job))).one()
        assert job.status == "needs_human" and job.finished_at is not None


async def test_renormalize_from_raw_without_network(sessions):
    await run_job(FetchRequest(query="BMW 550 lots"), router_with(sessions, iaai()), sessions)
    async with sessions() as s:
        raw_id = await s.scalar(select(RawResponse.id))
        await s.execute(Record.__table__.delete())
        await s.commit()
    stats = await renormalize_raw(raw_id, sessions)
    assert stats["new"] == 1
    async with sessions() as s:
        assert (await s.scalars(select(Record))).one().source == "iaai"


def test_migration_downgrade_and_upgrade(pg_url):
    from carstat.storage.migrate import downgrade, upgrade

    downgrade(pg_url, "base")
    upgrade(pg_url)


async def test_plugin_schema_stored_without_migration(sessions, monkeypatch):
    import tests.plugins.job_posting  # noqa: F401  (registers job_posting)

    res = AdapterResult(outcome=Outcome.OK, data=[{"role": "SRE", "org": "Acme", "link": "https://jobs.example/7"}])
    out = await run_job(FetchRequest(url="https://jobs.example/list"), router_with(sessions, res), sessions)
    assert out.stats["schema"] == "job_posting" and out.stats["new"] == 1
    async with sessions() as s:
        rec = (await s.scalars(select(Record))).one()
        assert rec.schema_name == "job_posting" and rec.data["employer"] == "Acme"
