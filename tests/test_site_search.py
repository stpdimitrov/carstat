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
    assert site.urls[0] == "https://shop.example/search/?lang=en&q=desk"  # straight to the saved search page


async def test_saved_template_override_wins():
    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="shop.example", search_url="https://shop.example/find?term={query}"))
    r, site = router({"https://shop.example/find?term=lamp": "<p>r</p>"}, store)
    res, _ = await ss.fetch(r, FetchRequest(site="shop.example", query="lamp"))
    assert res.status == JobStatus.DONE and site.urls == ["https://shop.example/find?term=lamp"]


async def test_no_search_form_says_how_to_fix():
    r, _ = router({"https://shop.example/": "<html><body>" + "words " * 100 + "</body></html>"})
    res, url = await ss.fetch(r, FetchRequest(site="shop.example", query="lamp"))
    assert res.status == JobStatus.NEEDS_HUMAN and url is None and res.data is None
    assert "no link on https://shop.example/ names lamp" in res.meta["site_search"]
    assert "search_url" in res.meta["site_search"]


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


# ---- a site whose search box is guarded by a bot check (search bounces to the front page) -----------

HOME_GUARDED = (
    """<html><head><title>Front</title><link rel="canonical" href="https://lots.example/"></head><body>
<nav><a href="/about">About</a></nav>
<form action="/" method="get"><input type="hidden" name="do" value="search">
  <input type="hidden" name="token2" value=""><input type="text" name="story" placeholder="Lot or code"></form>
<div class="brands"><a href="/acme/">Acme</a> <a href="/zenith/">Zenith</a>
  <a href="/acme/blue-lamp/">Acme Blue lamp</a></div>
<div class="featured">"""
    + "".join(
        f'<div class="lot"><h3><a href="/other/{i}">Featured thing {i}</a></h3><p>Price: $ {i}00</p></div>'
        for i in range(4)
    )
    + "</div></body></html>"
)

ACME = (
    '<html><head><title>Acme</title></head><body><div class="list">'
    + "".join(
        f'<div class="lot"><h3><a href="/acme/x/{n}">Acme {name} lamp {n}</a></h3><p>Price: $ {n}</p></div>'
        for n, name in [(550, "Blue"), (551, "Red"), (552, "Blue"), (553, "Green")]
    )
    + "</div></body></html>"
)


class LotsSite:
    """Serves pages and runs the real extractor; the search URL redirects to the front page."""

    route = Route.HTTP

    def __init__(self):
        self.urls = []

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        from carstat.extract.items import extract_items

        self.urls.append(req.url)
        final, body = {
            "https://lots.example/": ("https://lots.example/", HOME_GUARDED),
            "https://lots.example/acme/": ("https://lots.example/acme/", ACME),
            "https://lots.example/acme/blue-lamp/": ("https://lots.example/acme/blue-lamp/", ACME),
        }.get(req.url, ("https://lots.example/", HOME_GUARDED))  # anything else bounces to the front page
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, final)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=final, status_code=200)


def test_guarded_search_form_is_not_used():
    assert ss.find_search_template(HOME_GUARDED, "https://lots.example/") is None


def test_query_links_rank_category_pages():
    links = ss.find_query_links(HOME_GUARDED, "https://lots.example/", "acme blue")
    assert links[0] == ("https://lots.example/acme/blue-lamp/", {"acme", "blue"})
    assert ("https://lots.example/acme/", {"acme"}) in links


async def test_search_bouncing_to_home_falls_back_to_category_and_narrows():
    store = MemoryProfileStore()
    bad = "https://lots.example/?do=search&amp;token2=&amp;story={query}"  # what an older build saved
    await store.put(SiteProfile(domain="lots.example", search_url=bad))
    site = LotsSite()
    r = Router([Catalog(), site], store)
    res, url = await ss.fetch(r, FetchRequest(site="lots.example", query="search for Acme 550"))
    assert res.status == JobStatus.DONE and url == "https://lots.example/acme/"
    assert [i["title"] for i in res.data["items"]] == ["Acme Blue lamp 550"]  # narrowed by the leftover word
    assert "returned the home page" in res.meta["site_search"] and "kept 1/4" in res.meta["site_search"]
    p = await store.get("lots.example")
    assert p.search_url_unusable
    site.urls.clear()
    await ss.fetch(r, FetchRequest(site="lots.example", query="Acme 551"))
    assert "https://lots.example/?do=search" not in " ".join(site.urls)  # bounced search not retried


async def test_front_page_is_never_the_answer_to_a_search():
    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="lots.example", search_url="https://lots.example/?q={query}"))
    r = Router([Catalog(), LotsSite()], store)
    res, url = await ss.fetch(r, FetchRequest(site="lots.example", query="nothing here"))
    assert res.status == JobStatus.NEEDS_HUMAN and res.data is None and url is None
    assert "returned the home page" in res.meta["site_search"]


async def test_catalog_asked_once():
    calls = []

    class CountingCatalog(Catalog):
        async def run(self, req, profile):
            calls.append(req.query)
            return await super().run(req, profile)

    r = Router([CountingCatalog(), LotsSite()], MemoryProfileStore())
    await ss.fetch(r, FetchRequest(site="lots.example", query="acme"))
    assert calls == ["acme"]


async def test_browsed_category_pages_are_followed_before_narrowing():
    pages = {
        "https://lots.example/acme/": ACME.replace("</body>", '<a rel="next" href="/acme/page/2/">next</a></body>'),
        "https://lots.example/acme/page/2/": ACME.replace("550", "650")
        .replace("551", "560")
        .replace("552", "570")
        .replace("553", "550")
        .replace("/acme/x/", "/acme/y/"),
    }

    class Paged(LotsSite):
        async def run(self, req, profile):
            from carstat.extract.items import extract_items

            if req.url not in pages:
                return await super().run(req, profile)
            body = pages[req.url]
            data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)

    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="lots.example", search_url_unusable=True))
    res, url = await ss.fetch(Router([Catalog(), Paged()], store), FetchRequest(site="lots.example", query="Acme 550"))
    assert url == "https://lots.example/acme/" and len(res.meta["pages"]) == 2
    assert sorted(i["title"] for i in res.data["items"]) == ["Acme Blue lamp 550", "Acme Green lamp 550"]


def test_query_links_match_cyrillic_words_by_text_and_transliterated_path():
    page = """<html><body><ul>
      <li><a href="/obiavi/prodazhbi/mezonet">Продажби</a></li>
      <li><a href="/obiavi/naemi">Мезонет под наем</a></li>
      <li><a href="/obiavi/kashti">Къщи</a></li>
    </ul></body></html>"""
    links = [u for u, _hit in ss.find_query_links(page, "https://site.bg/", "мезонет")]
    assert set(links) == {"https://site.bg/obiavi/naemi", "https://site.bg/obiavi/prodazhbi/mezonet"}


def test_apply_transliterates_path_slugs_only():
    assert ss.apply("https://s.bg/obiavi/{query_path}", "мезонет София") == "https://s.bg/obiavi/mezonet/sofiya"
    assert ss.apply("https://s.bg/s?q={query}", "мезонет").endswith("q=%D0%BC%D0%B5%D0%B7%D0%BE%D0%BD%D0%B5%D1%82")


SEC_HOME = """<html><body><nav><a href="/news/">News</a><a href="/finder/">Station finder</a>
<a href="/used/">Used</a><a href="/account/">Account</a></nav><p>Welcome</p></body></html>"""
SEC_NEWS = "<html><body>" + "".join(f'<a href="/news/story-{n}">Story {n}</a>' for n in range(3)) + "</body></html>"
SEC_USED = (
    '<html><body><ul class="makes"><a href="/used/acme/">Acme</a><a href="/used/zenith/">Zenith</a></ul>'
    + "".join(
        f'<div class="card"><h3><a href="/used/zenith/z-{n}-1234567{n}">Zenith Z {n}</a></h3><p>$ {900 + n}</p></div>'
        for n in range(8)
    )
    + "</body></html>"
)
SEC_ACME = (
    '<html><body><div class="list">'
    + "".join(
        f'<div class="card"><h3><a href="/used/acme/550-{n}-7654321{n}">Acme 550 {n}</a></h3><p>$ {500 + n}</p></div>'
        for n in range(6)
    )
    + "</div></body></html>"
)


class SectionSite:
    route = Route.HTTP

    def __init__(self):
        self.urls = []

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        from carstat.extract.items import extract_items

        self.urls.append(req.url)
        pages = {
            "https://sec.example/": SEC_HOME,
            "https://sec.example/news/": SEC_NEWS,
            "https://sec.example/finder/": "<html><body><form><input name='zip'></form></body></html>",
            "https://sec.example/used/": SEC_USED,
            "https://sec.example/used/acme/": SEC_ACME,
        }
        body = pages.get(req.url)
        if body is None:
            return AdapterResult(outcome=Outcome.NOT_FOUND, data=None, raw=b"", final_url=req.url, status_code=404)
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)


async def test_the_section_that_lists_records_is_found_without_the_model():
    site = SectionSite()
    r = Router([Catalog(), site], MemoryProfileStore())
    res, url = await ss.fetch(r, FetchRequest(site="sec.example", query="Acme 550"))
    assert res.status == JobStatus.DONE and url == "https://sec.example/used/acme/", res.meta.get("site_search")
    assert len(res.data["items"]) == 6
