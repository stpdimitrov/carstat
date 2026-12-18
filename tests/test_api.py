"""HTTP API against real Postgres + Redis (ASGI in-process; the queue is a recorder)."""

import csv
import io
import json

import httpx
import pytest

from carstat.api.auth import create_key
from carstat.api.main import create_app
from carstat.api.state import ApiState
from carstat.config import Settings
from carstat.core.models import FetchRequest, Outcome, Route
from carstat.core.router import Router
from carstat.service import run_job
from carstat.storage.profiles import PgProfileStore
from tests.test_workers import Fake


@pytest.fixture
async def api(sessions, redis):
    queued = []

    async def enqueue(job_id):
        queued.append(str(job_id))

    settings = Settings(auth_required=True)
    st = ApiState(settings, sessions, redis, enqueue)
    app = create_app(api_state=st)
    _, key = await create_key(sessions, "test", rate_per_min=1000)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", headers={"X-API-Key": key}) as c:
            c.queued = queued  # type: ignore[attr-defined]
            c.state = st  # type: ignore[attr-defined]
            yield c


async def scrape(sessions, url, data):
    adapters = [Fake(r, [Outcome.OK] if r == Route.HTTP else [], data=data) for r in Route]
    return await run_job(FetchRequest(url=url), Router(adapters, PgProfileStore(sessions)), sessions)


async def test_health_needs_no_key(api):
    r = await api.get("/health", headers={"X-API-Key": ""})
    assert r.status_code == 200 and r.json()["postgres"] == "ok" and r.json()["redis"] == "ok"


async def test_auth_missing_invalid_and_rate_limited(api, sessions):
    assert (await api.get("/v1/jobs", headers={"X-API-Key": ""})).status_code == 401
    assert (await api.get("/v1/jobs", headers={"X-API-Key": "cst_nope"})).status_code == 401
    _, slow = await create_key(sessions, "slow", rate_per_min=2)
    h = {"X-API-Key": slow}
    r1 = await api.get("/v1/jobs", headers=h)
    assert r1.status_code == 200 and r1.headers["X-RateLimit-Remaining"] == "1"
    await api.get("/v1/jobs", headers=h)
    r3 = await api.get("/v1/jobs", headers=h)
    assert r3.status_code == 429 and int(r3.headers["Retry-After"]) > 0


async def test_submit_job_queues_and_returns_202(api):
    r = await api.post("/v1/jobs", json={"url": "https://shop.example/p/1", "webhook_url": "https://h.example/x"})
    assert r.status_code == 202, r.text
    ref = r.json()
    assert ref["status"] == "queued" and ref["domain"] == "shop.example"
    assert api.queued == [ref["id"]]
    job = (await api.get(f"/v1/jobs/{ref['id']}")).json()
    assert job["status"] == "queued" and job["request"]["url"] == "https://shop.example/p/1"
    assert [j["id"] for j in (await api.get("/v1/jobs?status=queued")).json()] == [ref["id"]]


@pytest.mark.parametrize(
    "body",
    [{}, {"url": "not a url"}, {"url": "https://a.example", "max_route": "warp"}, {"query": "x", "schema": "nope"}],
)
async def test_submit_rejects_bad_input(api, body):
    assert (await api.post("/v1/jobs", json=body)).status_code == 422
    assert api.queued == []


async def test_job_shows_its_records_and_records_filter(api, sessions):
    out = await scrape(sessions, "https://shop.example/p/1", {"name": "Desk lamp", "price": "25 EUR"})
    await scrape(sessions, "https://other.example/x", {"name": "Chair", "price": "40 USD"})
    job = (await api.get(f"/v1/jobs/{out.job_id}")).json()
    assert job["status"] == "done" and len(job["records"]) == 1 and job["records"][0]["change"] == "new"

    page = (await api.get("/v1/records", params={"source": "shop.example"})).json()
    assert [r["data"]["title"] for r in page["items"]] == ["Desk lamp"] and "schema" in page["items"][0]
    page = (await api.get("/v1/records", params={"where": json.dumps({"title": "Chair"})})).json()
    assert [r["source"] for r in page["items"]] == ["other.example"]
    assert (await api.get("/v1/records", params={"where": "[1]"})).status_code == 422


async def test_records_cursor_pagination(api, sessions):
    for i in range(5):
        await scrape(sessions, f"https://shop.example/p/{i}", {"name": f"item {i}", "price": f"{i + 1} EUR"})
    seen, cursor = [], None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = (await api.get("/v1/records", params=params)).json()
        seen += [r["id"] for r in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == 5 == len(set(seen)) and seen == sorted(seen, reverse=True)


async def test_record_history_tracks_changes(api, sessions):
    u = "https://shop.example/p/1"
    await scrape(sessions, u, {"name": "Lamp", "price": "25 EUR", "url": u})
    await scrape(sessions, u, {"name": "Lamp", "price": "20 EUR", "url": u})
    rid = (await api.get("/v1/records")).json()["items"][0]["id"]
    rec = (await api.get(f"/v1/records/{rid}")).json()
    assert rec["history"] and any(h["field"].startswith("price") for h in rec["history"])
    assert (await api.get("/v1/records/999999")).status_code == 404


async def test_export_csv_and_json(api, sessions):
    await scrape(sessions, "https://shop.example/p/1", {"name": "Lamp", "price": "25 EUR"})
    await scrape(sessions, "https://shop.example/p/2", {"name": "Desk", "price": "90 EUR"})
    r = await api.get("/v1/records/export", params={"format": "csv"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert {row["title"] for row in rows} == {"Lamp", "Desk"} and rows[0]["source"] == "shop.example"
    items = (await api.get("/v1/records/export", params={"format": "json"})).json()
    assert len(items) == 2 and {i["data"]["title"] for i in items} == {"Lamp", "Desk"}
    assert (await api.get("/v1/records/export", params={"format": "xml"})).status_code == 422


async def test_sites_list_get_and_override(api, sessions):
    await scrape(sessions, "https://shop.example/p/1", {"name": "Lamp", "price": "25 EUR"})
    sites = (await api.get("/v1/sites")).json()
    assert [s["domain"] for s in sites] == ["shop.example"]
    assert sites[0]["profile"]["winning_route"] == int(Route.HTTP)
    r = await api.patch("/v1/sites/shop.example", json={"winning_route": "stealth", "rate_per_min": 3})
    assert r.status_code == 200, r.text
    p = (await api.get("/v1/sites/shop.example")).json()["profile"]
    assert p["winning_route"] == int(Route.STEALTH) and p["rate_per_min"] == 3
    assert (await api.patch("/v1/sites/shop.example", json={"winning_route": "warp"})).status_code == 422
    p = (await api.patch("/v1/sites/shop.example", json={"reset": True})).json()["profile"]
    assert p["winning_route"] is None and p["rate_per_min"] is None
    assert (await api.get("/v1/sites/unknown.example")).status_code == 404


async def test_auth_can_be_disabled_for_local_use(api):
    api.state.settings.auth_required = False
    assert (await api.get("/v1/jobs", headers={"X-API-Key": ""})).status_code == 200


async def test_schedules_crud_and_run_now(api):
    body = {"name": "hourly-lamps", "cron": "0 * * * *", "job": {"url": "https://shop.example/lamps"}}
    r = await api.post("/v1/schedules", json=body)
    assert r.status_code == 201, r.text
    sc = r.json()
    assert sc["request"]["url"] == "https://shop.example/lamps" and sc["enabled"] and sc["runs"] == 0
    assert (await api.post("/v1/schedules", json=body)).status_code == 409
    assert (await api.post("/v1/schedules", json={**body, "name": "x", "cron": "often"})).status_code == 422
    assert (
        await api.post(
            "/v1/schedules", json={**body, "name": "y", "job": {"url": "https://a.example", "schema": "nope"}}
        )
    ).status_code == 422

    run = (await api.post(f"/v1/schedules/{sc['id']}/run")).json()
    assert api.queued == [run["id"]]
    got = (await api.get(f"/v1/schedules/{sc['id']}")).json()
    assert got["runs"] == 1 and [j["id"] for j in got["recent_jobs"]] == [run["id"]]

    p = (await api.patch(f"/v1/schedules/{sc['id']}", json={"enabled": False, "cron": "*/30 * * * *"})).json()
    assert not p["enabled"] and p["cron"] == "*/30 * * * *"
    assert [s["name"] for s in (await api.get("/v1/schedules")).json()] == ["hourly-lamps"]
    assert (await api.delete(f"/v1/schedules/{sc['id']}")).status_code == 204
    assert (await api.get(f"/v1/schedules/{sc['id']}")).status_code == 404


async def test_metrics(api, sessions):
    await scrape(sessions, "https://shop.example/p/1", {"name": "Lamp", "price": "25 EUR"})
    await api.post("/v1/jobs", json={"url": "https://shop.example/p/2"})
    r = await api.get("/metrics", headers={"X-API-Key": ""})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    t = r.text
    assert 'carstat_jobs_total{queue="",status="queued"} 1.0' in t
    assert 'carstat_route_attempts_24h{outcome="ok",route="http"} 1.0' in t
    assert 'carstat_site_success_ratio_24h{site="shop.example"} 1.0' in t
    assert 'carstat_job_seconds_24h{quantile="0.95",route="http"}' in t
    assert 'carstat_records{schema="generic",valid="true"} 1.0' in t
    assert 'carstat_queue_depth{queue="light"} 0.0' in t


async def test_ui_is_served(api):
    r = await api.get("/ui", headers={"X-API-Key": ""})
    assert r.status_code == 200 and "<title>Carstat</title>" in r.text
    assert (await api.get("/", headers={"X-API-Key": ""}, follow_redirects=False)).headers["location"] == "/ui"


async def test_url_with_spaces_is_rejected_with_a_hint(api):
    r = await api.post("/v1/jobs", json={"url": "https://en.bidfax.info/.   search for BMW 550"})
    assert r.status_code == 422 and "site + query" in r.text and api.queued == []
    r = await api.post("/v1/jobs", json={"site": "https://www.shop.example/", "query": "blue lamp"})
    assert r.status_code == 202 and r.json()["domain"] == "shop.example"


async def test_site_search_url_override(api):
    ok = await api.patch("/v1/sites/shop.example", json={"search_url": "https://shop.example/s?q={query}"})
    assert ok.json()["profile"]["search_url"] == "https://shop.example/s?q={query}"
    bad = await api.patch("/v1/sites/shop.example", json={"search_url": "https://shop.example/s?q=lamp"})
    assert bad.status_code == 422


async def test_site_query_drops_filler_words(api):
    r = await api.post("/v1/jobs", json={"site": "shop.example", "query": "search for blue lamp"})
    job = (await api.get(f"/v1/jobs/{r.json()['id']}")).json()
    assert job["request"]["query"] == "blue lamp"


async def test_review_approve_and_reject_endpoints(api, sessions):
    from tests.test_quality import HOME, ListSite, NoCatalog, listing

    pages = {
        "https://shop.example/": HOME,
        "https://shop.example/search/?q=acme": listing([f"Acme {i}" for i in range(3)]),
    }
    r = Router([NoCatalog(), ListSite(pages)], PgProfileStore(sessions))
    held = await run_job(FetchRequest(site="shop.example", query="acme"), r, sessions)
    held2 = await run_job(FetchRequest(site="shop.example", query="acme"), r, sessions)
    listed = (await api.get("/v1/jobs?status=needs_review")).json()
    assert {j["id"] for j in listed} == {held.job_id, held2.job_id}
    bad = await api.post(f"/v1/jobs/{held.job_id}/approve", json={"skip_checks": ["nope"]})
    assert bad.status_code == 409
    ok = await api.post(f"/v1/jobs/{held.job_id}/approve", json={"skip_checks": ["count"]})
    assert ok.status_code == 200 and ok.json()["new"] == 3
    assert (await api.post(f"/v1/jobs/{held.job_id}/approve")).status_code == 409  # not held any more
    site = (await api.get("/v1/sites/shop.example")).json()["profile"]
    assert site["confirmed_routes"] == ["search_url:https://shop.example/search/?q={query}"]
    assert site["skip_checks"] == ["count"]
    rej = await api.post(f"/v1/jobs/{held2.job_id}/reject")
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"
    assert (await api.get("/v1/sites/shop.example")).json()["profile"]["confirmed_routes"] == []
    missing = await api.post("/v1/jobs/00000000-0000-0000-0000-000000000000/reject")
    assert missing.status_code == 404


async def test_patching_search_url_confirms_it(api):
    r = await api.patch("/v1/sites/shop.example", json={"search_url": "https://shop.example/s?q={query}"})
    assert r.json()["profile"]["confirmed_routes"] == ["search_url:https://shop.example/s?q={query}"]
    r = await api.patch("/v1/sites/shop.example", json={"skip_checks": ["bogus"]})
    assert r.status_code == 422
