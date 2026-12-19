"""Fixes from the second live run: idle waits, card text, wordy walls, script-loaded results pages."""

import json

from carstat.core.block_detector import Verdict, detect
from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router, SiteProfile
from carstat.discovery import site_search as ss


async def test_network_idle_wait_is_capped():
    from carstat.adapters.scrapling.sessions import _fast_solver_session

    waits = []

    class Page:
        async def wait_for_load_state(self, state, timeout=None):
            waits.append(timeout)
            raise TimeoutError("never idle")

    cls = _fast_solver_session(4000)
    sess = cls.__new__(cls)
    await sess._wait_for_networkidle(Page())  # scrapling passes no timeout: it used to be the page timeout
    await sess._wait_for_networkidle(Page(), timeout=2000)
    assert waits == [4000, 2000]


def test_card_text_does_not_name_a_category():
    page = """<html><body>
      <a href="/lamps/acme">Acme</a>
      <a href="/lamps/acme/x4/desk">Acme X4 desk lamp with dimmer, brass finish, from 540 a month, free delivery</a>
    </body></html>"""
    links = dict(ss.find_query_links(page, "https://s.example/", "acme 540"))
    assert links["https://s.example/lamps/acme/x4/desk"] == {"acme"}  # its path, not the "540" in its text


def test_wordy_403_wall_with_few_links_is_blocked():
    wall = "<html><body><h1>Zugang gesperrt</h1><p>" + "Wir haben ungewoehnliche Aktivitaet bemerkt. " * 30
    wall += '</p><a href="/help">Hilfe</a></body></html>'
    assert detect(403, wall, {}, rendered=True).verdict == Verdict.BLOCKED
    page = "<html><body>" + "".join(f'<a href="/c/{i}">Category {i} lots of text here</a>' for i in range(40))
    assert detect(403, page + "</body></html>", {}, rendered=True).verdict == Verdict.OK  # stale status, real page
    assert detect(403, "<title>Zugriff verweigert</title>" + "x " * 400, {}, rendered=True).verdict == Verdict.BLOCKED


async def test_search_page_without_entries_over_http_is_rendered_in_a_browser():
    shell = "<html><body>" + "<p>Search results app loading, filters, help text and footer</p>" * 20 + "</body></html>"
    cards = "".join(
        f'<div class="lot"><h3><a href="/lot/{n}">Acme 550 lot {n}</a></h3><p>Price: $ {n}</p></div>' for n in range(5)
    )

    class Http:
        route = Route.HTTP

        def skip_reason(self, req, profile):
            return None if req.url else "needs a URL"

        async def run(self, req, profile):
            data = {"title": "t", "canonical": None, "json_ld": []}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=shell.encode(), final_url=req.url, status_code=200)

    class Browser(Http):
        route = Route.BROWSER
        calls = 0

        async def run(self, req, profile):
            from carstat.extract.items import extract_items

            Browser.calls += 1
            body = f"<html><body>{cards}</body></html>"
            data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)

    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.SKIPPED, detail="no op")

    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="lots.example", search_url="https://lots.example/results?query={query}"))
    r = Router([Catalog(), Http(), Browser()], store)
    res, url = await ss.fetch(r, FetchRequest(site="lots.example", query="acme 550", max_pages=1))
    assert res.status == JobStatus.DONE and res.route == Route.BROWSER and len(res.data["items"]) == 5
    assert url == "https://lots.example/results?query=acme+550" and Browser.calls >= 1


def test_regress_seeds_hold_a_query_placeholder_or_say_why_not():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).parent.parent / "scripts" / "site_regress.py"
    spec = importlib.util.spec_from_file_location("site_regress", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert set(mod.SEEDS) <= {site for site, _ in mod.CASES}
    assert "{query}" in mod.SEEDS["willhaben.at"] and "{query}" in mod.SEEDS["copart.com"]


# ---- third run: entries in script data, date-only titles, junk entries over HTTP ---------------------------


def _next_data(n):
    ads = [
        {
            "id": str(1262736460 + i),
            "description": f"Acme 550 lamp no {i}",
            "attributes": {
                "attribute": [
                    {"name": "HEADING", "values": [f"Acme 550 lamp no {i}"]},
                    {"name": "PRICE", "values": [str(100 + i)]},
                    {"name": "YEAR_MODEL", "values": ["2021"]},
                    {"name": "LOCATION", "values": ["Wien"]},
                    {"name": "SEO_URL", "values": [f"lamps/d/acme-550-{1262736460 + i}/"]},
                ]
            },
        }
        for i in range(n)
    ]
    blob = {"props": {"pageProps": {"searchResult": {"rowsFound": n, "advertSummaryList": {"advertSummary": ads}}}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(blob)}</script>'


def test_entries_in_next_data_beat_the_few_rendered_cards():
    from carstat.extract.items import extract_items

    shown = "".join(
        f'<div class="c"><h3><a href="/shop/lamps/d/acme-550-{1262736460 + i}/">Acme 550 lamp no {i}</a></h3>'
        f"<p>Price: {100 + i}</p></div>"
        for i in range(3)
    )
    page = f"<html><body><div>{shown}</div>{_next_data(12)}</body></html>"
    items = extract_items(page, "https://s.example/shop/lamps/search?keyword=acme")
    assert len(items) == 12
    assert items[0]["title"] == "Acme 550 lamp no 0" and items[0]["price"] == "100"
    assert items[5]["url"] == "https://s.example/shop/lamps/d/acme-550-1262736465/"
    assert "YEAR_MODEL: 2021" in items[0]["text"]


def test_menu_lists_in_script_data_are_not_entries():
    from carstat.extract.embedded import embedded_items

    menu = {"nav": [{"name": f"Section {i}", "url": f"/s/{i}"} for i in range(30)]}
    page = f'<script type="application/json">{json.dumps(menu)}</script>'
    assert embedded_items(page, "https://s.example/") == []


def test_date_only_link_text_is_not_a_title():
    from carstat.extract.items import extract_items

    cards = "".join(
        f'<div class="offer"><a href="/offer/{n}"><span>15.12.26</span></a>'
        f'<a href="/offer/{n}"><img alt="Acme 550 lamp {n}"></a>'
        f'<a href="/offer/{n}">Acme 550 lamp {n}, brass</a><p>Price: {n} EUR</p></div>'
        for n in range(4)
    )
    items = extract_items(f"<html><body>{cards}</body></html>", "https://s.example/list")
    assert [i["title"] for i in items] == [f"Acme 550 lamp {n}, brass" for n in range(4)]


async def test_http_page_whose_entries_miss_the_words_is_rendered_in_a_browser():
    junk = "".join(f'<div class="m"><h3><a href="/account/{n}">Menu entry {n}</a></h3><p>x</p></div>' for n in range(7))
    cards = "".join(
        f'<div class="lot"><h3><a href="/lot/{n}">Acme 550 lot {n}</a></h3><p>$ {n}</p></div>' for n in range(5)
    )

    def page(body, url):
        from carstat.extract.items import extract_items

        html = f"<html><body>{body}</body></html>"
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(html, url)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=html.encode(), final_url=url, status_code=200)

    class Http:
        route = Route.HTTP

        def skip_reason(self, req, profile):
            return None if req.url else "needs a URL"

        async def run(self, req, profile):
            return page(junk, req.url)

    class Browser(Http):
        route = Route.BROWSER

        async def run(self, req, profile):
            return page(cards, req.url)

    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.SKIPPED, detail="no op")

    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="lots.example", search_url="https://lots.example/results?query={query}"))
    res, _ = await ss.fetch(
        Router([Catalog(), Http(), Browser()], store), FetchRequest(site="lots.example", query="acme 550", max_pages=1)
    )
    assert res.status == JobStatus.DONE and res.route == Route.BROWSER and len(res.data["items"]) == 5
