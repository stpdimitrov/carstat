"""site + query: find the site's search page, run the query there. Plus URL hygiene and 404 handling."""

import pytest

from carstat.core.block_detector import Verdict, detect
from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router, SiteProfile
from carstat.discovery import site_search as ss


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("https://shop.example/item/1", ("https://shop.example/item/1", None, None)),
        ("https://en.bidfax.info/.   search for BMW 550", (None, "en.bidfax.info", "BMW 550")),
        ("https://www.shop.example/ find blue lamp", (None, "shop.example", "blue lamp")),
        ("shop.example blue lamp", (None, "shop.example", "blue lamp")),
        ("blue lamp", (None, None, "blue lamp")),
        ("hacker news sqlite", (None, None, "hacker news sqlite")),
    ],
)
def test_split_target(text, want):
    assert ss.split_target(text) == want


HOME_FORM = """<html><body>
<form action="/login" method="post"><input name="user"></form>
<form id="site-search" action="/search/"><input type="hidden" name="lang" value="en">
  <input type="text" name="q" placeholder="Search..."><button>Go</button></form>
<form action="/newsletter"><input type="text" name="email"></form></body></html>"""

HOME_LD = """<html><head><script type="application/ld+json">{"@context":"https://schema.org","@type":"WebSite",
"potentialAction":{"@type":"SearchAction","target":{"@type":"EntryPoint","urlTemplate":"https://shop.example/s?k={term}"},
"query-input":"required name=term"}}</script></head><body><form action="/x"><input name="q"></form></body></html>"""


def test_find_template_from_form_and_jsonld():
    assert (
        ss.find_search_template(HOME_FORM, "https://shop.example/") == "https://shop.example/search/?lang=en&q={query}"
    )
    assert ss.find_search_template(HOME_LD, "https://shop.example/") == "https://shop.example/s?k={query}"
    assert (
        ss.find_search_template("<form action='/subscribe'><input name='email'></form>", "https://a.example/") is None
    )
    assert ss.apply("https://a.example/s?q={query}", "search for BMW 550") == "https://a.example/s?q=BMW+550"


class Site:
    """HTTP rung that serves a fake site: home page with a search form, results page, 404 elsewhere."""

    route = Route.HTTP

    def __init__(self, pages):
        self.pages, self.urls = pages, []

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        self.urls.append(req.url)
        body = self.pages.get(req.url)
        if body is None:
            return AdapterResult(outcome=Outcome.EMPTY, detail="not found", status_code=404, raw=b"nope")
        return AdapterResult(outcome=Outcome.OK, data={"page": req.url}, raw=body.encode(), final_url=req.url)


class Catalog:
    route = Route.CATALOG

    def skip_reason(self, req, profile):
        return None if req.query else "no query"

    async def run(self, req, profile):
        return AdapterResult(outcome=Outcome.SKIPPED, detail="no callable op in catalog")


def router(pages, store=None):
    site = Site(pages)
    return Router([Catalog(), site], store or MemoryProfileStore()), site


async def test_site_query_uses_search_form_and_remembers_it():
    r, site = router(
        {"https://shop.example/": HOME_FORM, "https://shop.example/search/?lang=en&q=blue+lamp": "<p>r</p>"}
    )
    req = FetchRequest(site="shop.example", query="search for blue lamp")
    res, url = await ss.fetch(r, req)
    assert res.status == JobStatus.DONE and url == "https://shop.example/search/?lang=en&q=blue+lamp"
    assert res.data == {"page": url} and res.meta["site_search"] == url
    assert [a.route.label for a in res.attempts if a.outcome != Outcome.SKIPPED] == ["http", "http"]
    p = await r.profiles.get("shop.example")
    assert p.search_url == "https://shop.example/search/?lang=en&q={query}" and p.failure_count == 0
    site.urls.clear()
    await ss.fetch(r, FetchRequest(site="shop.example", query="desk"))
    assert site.urls == ["https://shop.example/search/?lang=en&q=desk"]  # home page not fetched again


async def test_saved_template_override_wins():
    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="shop.example", search_url="https://shop.example/find?term={query}"))
    r, site = router({"https://shop.example/find?term=lamp": "<p>r</p>"}, store)
    res, _ = await ss.fetch(r, FetchRequest(site="shop.example", query="lamp"))
    assert res.status == JobStatus.DONE and site.urls == ["https://shop.example/find?term=lamp"]


async def test_no_search_form_says_how_to_fix():
    r, _ = router({"https://shop.example/": "<html><body>" + "words " * 100 + "</body></html>"})
    res, url = await ss.fetch(r, FetchRequest(site="shop.example", query="lamp"))
    assert res.status == JobStatus.NEEDS_HUMAN and url is None
    assert "no search form found" in res.meta["site_search"] and "search_url" in res.meta["site_search"]


async def test_catalog_miss_is_not_a_site_failure():
    r, _ = router({}, MemoryProfileStore())
    await r.profiles.put(SiteProfile(domain="shop.example", winning_route=Route.HTTP))
    await r.fetch(FetchRequest(site="shop.example", query="x", record_failure=False))
    p = await r.profiles.get("shop.example")
    assert p.failure_count == 0 and p.winning_route == Route.HTTP


async def test_query_without_site_is_untouched():
    r, site = router({})
    res, url = await ss.fetch(r, FetchRequest(query="blue lamp"))
    assert url is None and site.urls == [] and res.status == JobStatus.NEEDS_HUMAN


def test_solved_challenge_404_is_not_found_not_blocked():
    headers = {"cf-mitigated": "challenge"}
    d = detect(404, b"<html><body><h1>Page not found</h1></body></html>", headers, rendered=True)
    assert d.verdict == Verdict.EMPTY and "not found" in d.reason
    # a real challenge in the browser still counts as blocked
    assert detect(403, b"<title>Just a moment...</title>", headers, rendered=True).verdict == Verdict.BLOCKED
    assert detect(200, b"<p>short</p>", headers, rendered=False).verdict == Verdict.BLOCKED


async def test_404_after_wall_ends_not_found():
    class Http:
        route = Route.HTTP

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.BLOCKED, detail="cloudflare interstitial", status_code=403)

    class Stealth(Http):
        route = Route.STEALTH

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.EMPTY, detail="not found (404/410)", status_code=404, raw=b"x")

    res = await Router([Http(), Stealth()], MemoryProfileStore()).fetch(FetchRequest(url="https://a.example/nope"))
    assert res.status == JobStatus.NOT_FOUND
