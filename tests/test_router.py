from datetime import timedelta

from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route, utcnow
from carstat.core.router import MemoryProfileStore, Router, SiteProfile


class Fake:
    def __init__(self, route, outcomes, needs_url=False):
        self.route = route
        self.outcomes = list(outcomes)
        self.calls = 0
        self.needs_url = needs_url

    def skip_reason(self, req, profile):
        if self.route == Route.LEARN and not req.learn:
            return "no learn spec"
        return "needs a URL" if self.needs_url and not req.url else None

    async def run(self, req, profile):
        self.calls += 1
        o = self.outcomes.pop(0) if self.outcomes else Outcome.FAILED
        return AdapterResult(outcome=o, detail=o.value, data={"by": self.route.label}, raw=b"x")


def make(**outs):
    adapters = {r: Fake(r, outs.get(r.label, [Outcome.FAILED]), needs_url=r >= Route.HTTP) for r in Route}
    store = MemoryProfileStore()
    return Router(list(adapters.values()), store), adapters, store


URL = FetchRequest(url="https://www.site.com/a")


def routes(res):
    return [(a.route.label, a.outcome.value) for a in res.attempts]


async def test_static_site_http_wins_and_is_remembered():
    r, ad, store = make(catalog=[Outcome.SKIPPED], learn=[Outcome.FAILED], http=[Outcome.OK, Outcome.OK])
    res = await r.fetch(URL)
    assert res.status == JobStatus.DONE and res.route == Route.HTTP
    assert (await store.get("site.com")).winning_route == Route.HTTP
    # second run starts at HTTP: catalog not called again
    res2 = await r.fetch(URL)
    assert res2.route == Route.HTTP and ad[Route.CATALOG].calls == 1
    assert routes(res2) == [("http", "ok")]


async def test_js_shell_escalates_to_browser_not_stealth():
    r, ad, _ = make(catalog=[Outcome.SKIPPED], http=[Outcome.NEEDS_JS], browser=[Outcome.OK])
    res = await r.fetch(URL)
    assert res.route == Route.BROWSER
    assert ad[Route.STEALTH].calls == 0


async def test_block_on_http_jumps_to_stealth():
    r, ad, store = make(catalog=[Outcome.SKIPPED], http=[Outcome.BLOCKED], stealth=[Outcome.OK])
    res = await r.fetch(URL)
    assert res.route == Route.STEALTH
    assert ad[Route.BROWSER].calls == 0
    p = await store.get("site.com")
    assert p.needs_stealth and p.winning_route == Route.STEALTH


async def test_stealth_never_runs_without_block():
    r, ad, _ = make(catalog=[Outcome.SKIPPED], http=[Outcome.FAILED], browser=[Outcome.FAILED])
    res = await r.fetch(URL)
    assert res.status == JobStatus.NEEDS_HUMAN
    assert ad[Route.STEALTH].calls == 0
    assert routes(res)[-1] == ("stealth", "skipped")


async def test_everything_blocked_hands_off_and_never_loops():
    r, ad, store = make(catalog=[Outcome.SKIPPED], http=[Outcome.BLOCKED], stealth=[Outcome.BLOCKED])
    res = await r.fetch(URL)
    assert res.status == JobStatus.NEEDS_HUMAN
    assert sum(a.calls for a in ad.values()) == 3  # catalog, http, stealth - each once
    p = await store.get("site.com")
    assert p.failure_count == 1 and p.winning_route is None and p.needs_stealth


async def test_browser_empty_is_soft_block():
    r, _, _ = make(catalog=[Outcome.SKIPPED], http=[Outcome.NEEDS_JS], browser=[Outcome.EMPTY], stealth=[Outcome.OK])
    res = await r.fetch(URL)
    assert res.route == Route.STEALTH


async def test_remembered_route_failure_falls_back_to_cheaper_rungs():
    r, ad, store = make(catalog=[Outcome.SKIPPED], http=[Outcome.OK], stealth=[Outcome.FAILED])
    await store.put(
        SiteProfile(domain="site.com", winning_route=Route.STEALTH, needs_stealth=True, last_probe_at=utcnow())
    )
    res = await r.fetch(URL)
    assert res.route == Route.HTTP
    assert [a[0] for a in routes(res)] == ["stealth", "catalog", "learn", "http"]  # learn skipped
    assert ad[Route.STEALTH].calls == 1


async def test_reprobe_starts_from_cheapest_and_clears_stealth():
    r, _, store = make(catalog=[Outcome.SKIPPED], http=[Outcome.OK])
    old = utcnow() - timedelta(days=30)
    await store.put(SiteProfile(domain="site.com", winning_route=Route.STEALTH, needs_stealth=True, last_probe_at=old))
    res = await r.fetch(URL)
    assert res.route == Route.HTTP
    p = await store.get("site.com")
    assert not p.needs_stealth and p.last_probe_at > old


async def test_query_only_catalog_ok_and_html_rungs_skipped():
    r, ad, _ = make(catalog=[Outcome.OK])
    res = await r.fetch(FetchRequest(query="BMW 550 lots"))
    assert res.route == Route.CATALOG and ad[Route.HTTP].calls == 0


async def test_query_only_no_catalog_is_needs_human():
    r, _, _ = make(catalog=[Outcome.SKIPPED])
    res = await r.fetch(FetchRequest(query="something obscure"))
    assert res.status == JobStatus.NEEDS_HUMAN
    assert {a.outcome for a in res.attempts[1:]} == {Outcome.SKIPPED}


async def test_query_empty_results_is_no_data():
    r, _, _ = make(catalog=[Outcome.EMPTY])
    res = await r.fetch(FetchRequest(query="zzz", site="iaai.com"))
    assert res.status == JobStatus.NO_DATA


async def test_pool_cap_escalates_without_failing():
    r, ad, store = make(catalog=[Outcome.SKIPPED], http=[Outcome.BLOCKED])
    res = await r.fetch(FetchRequest(url="https://site.com", pool_max=Route.HTTP))
    assert res.status == JobStatus.ESCALATE and res.next_route == Route.STEALTH
    assert ad[Route.STEALTH].calls == 0
    p = await store.get("site.com")
    assert p is None or p.failure_count == 0  # not a failure: profile untouched


async def test_caller_max_route_is_a_hard_ceiling_not_an_escalation():
    r, ad, _ = make(catalog=[Outcome.SKIPPED], http=[Outcome.NEEDS_JS])
    res = await r.fetch(FetchRequest(url="https://site.com", max_route=Route.HTTP, pool_max=Route.HTTP))
    assert res.status == JobStatus.NEEDS_HUMAN and res.next_route is None
    assert ad[Route.BROWSER].calls == 0 and routes(res)[-1] == ("browser", "skipped")


async def test_pool_max_is_never_stored():
    assert "pool_max" not in FetchRequest(url="https://site.com", pool_max=Route.HTTP).model_dump()


async def test_escalate_to_browser_when_http_fails_or_needs_js():
    for out in (Outcome.FAILED, Outcome.NEEDS_JS):
        r, ad, _ = make(catalog=[Outcome.SKIPPED], http=[out])
        res = await r.fetch(FetchRequest(url="https://site.com", pool_max=Route.HTTP))
        assert res.status == JobStatus.ESCALATE and res.next_route == Route.BROWSER
        assert ad[Route.BROWSER].calls == 0


async def test_continuation_from_stealth_assumes_block():
    r, ad, _ = make(stealth=[Outcome.OK])
    res = await r.fetch(FetchRequest(url="https://site.com", start_route=Route.STEALTH))
    assert res.route == Route.STEALTH and ad[Route.HTTP].calls == 0


async def test_remembered_browser_route_escalates_immediately_from_light_pool():
    r, ad, store = make(browser=[Outcome.OK])
    await store.put(SiteProfile(domain="site.com", winning_route=Route.BROWSER, last_probe_at=utcnow()))
    res = await r.fetch(FetchRequest(url="https://site.com", pool_max=Route.HTTP))
    assert res.status == JobStatus.ESCALATE and res.next_route == Route.BROWSER
    assert sum(a.calls for a in ad.values()) == 0


async def test_query_only_never_escalates():
    r, _, _ = make(catalog=[Outcome.FAILED])
    res = await r.fetch(FetchRequest(query="x", pool_max=Route.HTTP))
    assert res.status == JobStatus.NEEDS_HUMAN


async def test_failure_keeps_last_seen_page_for_debugging():
    r, _, _ = make(catalog=[Outcome.SKIPPED], http=[Outcome.BLOCKED], stealth=[Outcome.BLOCKED])
    res = await r.fetch(URL)
    assert res.status == JobStatus.NEEDS_HUMAN and res.raw == b"x"
