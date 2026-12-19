"""Fixes from the live regression run: walls, 404s, utility links, narrow pages, api-anything answers."""

from carstat.adapters.apianything.adapters import _to_result
from carstat.core.models import AdapterResult, Attempt, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss
from carstat.discovery.forms import search_page_links
from carstat.discovery.utility import is_utility
from carstat.extract.api_rows import api_rows
from carstat.normalize.pipeline import extract_rows


class Rung:
    def __init__(self, route, outcome, status=None):
        self.route, self.outcome, self.status, self.calls = route, outcome, status, 0

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        self.calls += 1
        return AdapterResult(outcome=self.outcome, detail=self.outcome.value, status_code=self.status, raw=b"x")


# ---- 404 is not retried on a heavier rung ----------------------------------------------------------------


async def test_404_on_http_ends_the_ladder():
    http = Rung(Route.HTTP, Outcome.EMPTY, 404)
    browser, stealth = Rung(Route.BROWSER, Outcome.OK), Rung(Route.STEALTH, Outcome.OK)
    res = await Router([http, browser, stealth], MemoryProfileStore()).fetch(FetchRequest(url="https://a.example/x"))
    assert res.status == JobStatus.NOT_FOUND
    assert (http.calls, browser.calls, stealth.calls) == (1, 0, 0)


async def test_404_from_remembered_route_does_not_rerun_cheaper_rungs():
    from carstat.core.router import SiteProfile

    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="a.example", winning_route=Route.BROWSER, last_probe_at=ss_now()))
    http, browser = Rung(Route.HTTP, Outcome.OK), Rung(Route.BROWSER, Outcome.EMPTY, 410)
    res = await Router([http, browser], store).fetch(FetchRequest(url="https://a.example/x"))
    assert res.status == JobStatus.NOT_FOUND and http.calls == 0 and browser.calls == 1


def ss_now():
    from carstat.core.models import utcnow

    return utcnow()


async def test_thin_empty_page_still_escalates():
    http, browser = Rung(Route.HTTP, Outcome.EMPTY, 200), Rung(Route.BROWSER, Outcome.OK)
    res = await Router([http, browser], MemoryProfileStore()).fetch(FetchRequest(url="https://a.example/x"))
    assert res.status == JobStatus.DONE and browser.calls == 1


# ---- a walled site says how to get past the wall -----------------------------------------------------------


def test_wall_note_names_the_max_route_ceiling():
    attempts = [
        Attempt(route=Route.HTTP, outcome=Outcome.BLOCKED, detail="cloudflare interstitial"),
        Attempt(route=Route.STEALTH, outcome=Outcome.SKIPPED, detail="above max_route"),
    ]
    note = ss.wall_note(attempts)
    assert note and "cloudflare interstitial" in note and "max_route=stealth" in note
    ran = [attempts[0], Attempt(route=Route.STEALTH, outcome=Outcome.BLOCKED, detail="403 forbidden")]
    assert "still blocked after stealth" in (ss.wall_note(ran) or "")
    assert ss.wall_note([Attempt(route=Route.HTTP, outcome=Outcome.OK)]) is None


async def test_walled_home_reports_the_wall_not_a_search_url():
    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.SKIPPED, detail="no callable op in catalog")

    http = Rung(Route.HTTP, Outcome.BLOCKED, 403)
    stealth = Rung(Route.STEALTH, Outcome.OK)
    r = Router([Catalog(), http, stealth], MemoryProfileStore())
    req = FetchRequest(site="walled.example", query="acme 550", max_route=Route.BROWSER)
    res, _ = await ss.fetch(r, req)
    assert res.status == JobStatus.NEEDS_HUMAN and stealth.calls == 0
    assert "max_route=stealth" in res.meta["site_search"] and "PATCH" not in res.meta["site_search"]


def test_regress_script_allows_stealth_by_default():
    import pathlib

    src = pathlib.Path(__file__).parent.parent.joinpath("scripts/site_regress.py").read_text()
    assert 'ap.add_argument("--max", default="stealth"' in src


# ---- link discovery skips utility pages ------------------------------------------------------------------

HOME = """<html><body>
<a href="/iad/anzeigenaufgabe">Anzeige aufgeben</a>
<a href="/iad/immobilien">Immobilien</a>
<a href="/iad/autos">Autos</a>
<a href="/iad/autos/neu">neu</a><a href="/iad/autos/gebraucht">gebraucht</a><a href="/iad/autos/elektro">e</a>
<a href="/iad/immobilien/miete">miete</a>
<a href="/company/varnamotion">Varna Motion</a><a href="/company/other">Other</a><a href="/company/third">x</a>
<a href="/my-account/lots">My lots</a>
<a href="/sell/acme">Sell your Acme</a>
<a href="/savedsearch">Saved searches</a><a href="/search">Search</a>
</body></html>"""


def test_utility_segments():
    assert is_utility(["iad", "anzeigenaufgabe"]) and is_utility(["company", "x"]) and is_utility(["savedsearch"])
    assert is_utility(["driverseat", "mylots"]) and is_utility(["my-account"])
    assert not is_utility(["obiavi", "avtomobili-dzhipove"]) and not is_utility(["tag", "mysql"])


def test_guess_paths_skip_utility_sections_and_rank_big_categories_first():
    got = ss.guess_paths(HOME, "https://w.example/", ["acme", "550"])
    assert got[0] == "https://w.example/iad/autos/acme/550"  # 4 links under /iad/autos
    assert all("anzeigenaufgabe" not in u and "/company/" not in u for u in got)


def test_query_links_skip_sell_pages():
    links = [u for u, _ in ss.find_query_links(HOME, "https://w.example/", "acme")]
    assert "https://w.example/sell/acme" not in links


def test_search_page_links_skip_saved_searches():
    assert search_page_links(HOME, "https://w.example/") == ["https://w.example/search"]


# ---- a make's page where few entries name the model: try the site's search form --------------------------


def _cards(titles):
    return "".join(f'<div class="c"><h3><a href="/x/{n}">{t}</a></h3><p>Price: $ {n}00</p></div>' for n, t in titles)


async def test_browsed_page_with_few_named_entries_tries_the_search_form():
    home = '<html><body><a href="/cars/acme">Acme</a> <a href="/car-search">Search</a></body></html>'
    make = "<html><body>" + _cards([(i, f"Acme Model {i}") for i in range(1, 12)] + [(99, "Acme 550 i")]) + "</body>"
    form_page = (
        '<html><body><form action="/results" method="get"><input type="search" name="q">'
        '<button type="submit">Go</button></form></body></html>'
    )
    results = "<html><body>" + _cards([(1, "Acme 550 i sport"), (2, "Acme 550 d"), (3, "Acme 550 touring")])
    pages = {
        "https://cars.example/": home,
        "https://cars.example/cars/acme": make,
        "https://cars.example/car-search": form_page,
        "https://cars.example/results?q=550": results,
        "https://cars.example/results?q=acme+550": results,
    }

    class Site:
        route = Route.HTTP

        def __init__(self):
            self.urls = []

        def skip_reason(self, req, profile):
            return None if req.url else "needs a URL"

        async def run(self, req, profile):
            from carstat.extract.items import extract_items

            self.urls.append(req.url)
            body = pages.get(req.url)
            if body is None:
                return AdapterResult(outcome=Outcome.EMPTY, detail="not found", status_code=404, raw=b"nope")
            data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)

    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.SKIPPED, detail="no op")

    site = Site()
    res, url = await ss.fetch(
        Router([Catalog(), site], MemoryProfileStore()), FetchRequest(site="cars.example", query="acme 550")
    )
    assert res.status == JobStatus.DONE, res.meta.get("site_search")
    assert url is not None and url.startswith("https://cars.example/results?q=")
    assert len(res.data["items"]) == 3
    assert "narrower page https://cars.example/cars/acme/550 not used" in res.meta["site_search"]


# ---- api-anything answers become items, and an empty one says why ----------------------------------------


def test_api_rows_shapes():
    assert api_rows({"columns": ["a"], "rows": [[1], [2]]}) == [{"a": 1}, {"a": 2}]
    assert api_rows([{"a": 1}]) == [{"a": 1}]
    assert api_rows({"total": 2, "data": {"results": [{"a": 1}, {"a": 2}]}}) == [{"a": 1}, {"a": 2}]
    assert api_rows({"results": [], "total": 0}) == []
    assert api_rows({"name": "one object"}) is None


def test_wrapped_empty_api_answer_is_empty_not_ok():
    r = _to_result({"ok": True, "tier": 1, "data": {"results": [], "total": 0}}, "iaai", "searchVehicles", {})
    assert r.outcome == Outcome.EMPTY and "no rows" in r.detail and "results" in r.detail


def test_normalizer_reads_wrapped_api_rows():
    rows, kind = extract_rows({"vehicles": [{"vin": "X1"}, {"vin": "X2"}], "count": 2})
    assert kind == "api" and rows == [{"vin": "X1"}, {"vin": "X2"}]
    rows, _ = extract_rows({"items": [{"vin": "X1"}], "source": "api"})
    assert rows == [{"vin": "X1"}]


async def test_catalog_answer_is_a_listing_with_a_note():
    data = {"total": 3, "vehicles": [{"title": "Acme 550 2021"}, {"title": "Acme 551 2022"}, {"title": "Acme 550"}]}

    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(
                outcome=Outcome.OK,
                detail="ok",
                data=data,
                meta={"apianything": {"site": "lots", "op": "searchVehicles"}},
            )

    res, _ = await ss.fetch(
        Router([Catalog()], MemoryProfileStore()), FetchRequest(site="lots.example", query="acme 550")
    )
    assert res.status == JobStatus.DONE
    assert [i["title"] for i in res.data["items"]] == ["Acme 550 2021", "Acme 550"]
    assert res.meta["site_search"].startswith("api-anything lots.searchVehicles: 3 entries")


async def test_catalog_answer_without_entries_says_what_came_back():
    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(
                outcome=Outcome.OK,
                detail="ok",
                data={"status": "ok", "message": "x"},
                meta={"apianything": {"site": "s", "op": "o"}},
            )

    res, _ = await ss.fetch(Router([Catalog()], MemoryProfileStore()), FetchRequest(site="s.example", query="acme"))
    assert "not a list of entries" in res.meta["site_search"] and "status, message" in res.meta["site_search"]
