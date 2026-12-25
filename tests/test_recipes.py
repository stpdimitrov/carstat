"""Site recipes: exact replay, no guessing. The pages are built in the shapes the three live sites had on 2026-12-22."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from carstat.adapters.scrapling import HttpAdapter
from carstat.config import Settings
from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search
from carstat.discovery.query import Filters, parse
from carstat.recipes import load, replay
from carstat.recipes.model import RecipeError, build_url, read_page, resolve, save
from carstat.recipes.run import prove

SITES = ["sauto.cz", "bilbasen.dk", "coches.net"]


def sauto(rows, total):
    return json.dumps(
        {
            "pagination": {"total": total},
            "results": [
                {
                    "id": i,
                    "name": f"Škoda {model}, Style",
                    "create_date": "2026-12-22T09:33:26",
                    "manufacturing_date": f"{y}-05-01",
                    "price": 355000,
                    "manufacturer_cb": {"name": "Škoda", "seo_name": "skoda"},
                    "model_cb": {"name": model, "seo_name": model.lower()},
                }
                for i, model, y in rows
            ],
        }
    )


def bilbasen(rows, total):
    listing = [
        {
            "externalId": i,
            "uri": f"https://www.bilbasen.dk/brugt/bil/vw/x/{i}",
            "make": "VW",
            "model": model,
            "variant": "1,5 TSi",
            "price": {"price": 129900},
            "properties": {"firstregistrationdate": {"displayTextShort": f"11/{y}"}},
        }
        for i, model, y in rows
    ]
    queries = [{"state": {"data": {"favorites": {}}}}, {"state": {"data": {"listings": listing, "hits": total}}}]
    data = {"props": {"pageProps": {"dehydratedState": {"queries": queries}}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


def coches(rows, total):
    items = [
        {
            "title": f"SEAT {model} 1.5 TSI",
            "url": f"/seat-{i}-covo.aspx",
            "make": "SEAT",
            "model": model,
            "year": y,
            "creationDate": "2026-12-18T15:52:46Z",
            "price": 17900,
        }
        for i, model, y in rows
    ]
    data = {"loaderData": {"0-100": {"initialResults": {"items": items, "totalResults": total}}}}
    return f"<script>window.__staticRouterHydrationData = JSON.parse({json.dumps(json.dumps(data))});</script>"


CASES = {
    "sauto.cz": (sauto, "Skoda Octavia from 2018 to 2022", "Octavia", "offset", 100),
    "bilbasen.dk": (bilbasen, "Volkswagen Golf from 2018 to 2022", "Golf VII", "page", 30),
    "coches.net": (coches, "Seat Leon from 2019 to 2023", "León", "pg", 30),
}


class Site:
    """Serves a recipe's pages the way the site does; `break_` changes what it answers."""

    route = Route.HTTP

    def __init__(self, domain, route, total=250, wide=900, break_=None):
        self.make, _q, self.model, self.param, self.size = CASES[domain]
        self.route, self.total, self.wide, self.break_, self.log = route, total, wide, break_, []

    def skip_reason(self, req, profile):
        return None

    async def run(self, req, profile):
        self.log.append(req.url)
        q = parse_qs(urlsplit(req.url).query)
        at = int(q.get(self.param, ["0"])[0])
        page = at // self.size if self.param == "offset" else max(at - 1, 0)
        ranged = any("from" in k or "Min" in k for k in q) and self.break_ != "range"
        total = self.total if ranged else self.wide
        ids = range(page * self.size, min((page + 1) * self.size, total))
        if self.break_ == "paging":
            ids = range(self.size)
        rows = [(1000 + i, "Karoq" if self.break_ == "model" else self.model, 2020) for i in ids]
        body = "<html>new layout</html>" if self.break_ == "layout" else self.make(rows, total)
        return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=req.url, raw=body.encode())


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr("carstat.recipes.run.PAGE_PAUSE_S", 0)


def setup(domain, **kw):
    recipe = load(domain)
    site = Site(domain, Route[recipe.route.upper()], **kw)
    query = CASES[domain][1]
    return recipe, site, Router([site], MemoryProfileStore()), FetchRequest(site=domain, query=query), parse(query)


@pytest.mark.parametrize("domain", SITES)
async def test_a_search_is_replayed_the_same_way_twice(domain):
    recipe, site, router, req, f = setup(domain)
    runs = []
    for _n in range(2):
        site.log.clear()
        res, _url = await replay(router, recipe, req, f)
        assert res.status == JobStatus.DONE, res.meta
        runs.append((list(site.log), res.data["items"]))
    assert runs[0] == runs[1]
    urls, items = runs[0]
    assert len(items) == 250 and len(urls) == -(-250 // recipe.paging.size)  # every page, nothing else
    assert {i["year"] for i in items} == {2020}  # not the advert's date


@pytest.mark.parametrize("domain", SITES)
@pytest.mark.parametrize(
    ("break_", "says"), [("model", "model is"), ("paging", "pages repeat"), ("layout", "the page has no data")]
)
async def test_a_broken_recipe_is_held_not_guessed_around(domain, break_, says):
    recipe, _site, router, req, f = setup(domain, break_=break_)
    res, _url = await replay(router, recipe, req, f)
    assert res.status == JobStatus.NEEDS_REVIEW and res.data is None
    assert says in res.meta["review"]["reasons"][0]


@pytest.mark.parametrize("domain", SITES)
async def test_proof_needs_the_range_to_change_the_count(domain):
    recipe, _site, router, req, f = setup(domain)
    assert await prove(router, recipe, req, f) == []
    recipe, _site, router, req, f = setup(domain, break_="range")
    assert "does not change" in (await prove(router, recipe, req, f))[0]


@pytest.mark.parametrize("query", ["Skoda", "Skoda Nosuch", "Skoda Octavia Combi", "blue lamp"])
def test_words_the_recipe_does_not_know_are_refused(query):
    with pytest.raises(RecipeError):
        resolve(load("sauto.cz"), parse(query))


def test_site_names_and_parameters():
    b, c = load("bilbasen.dk"), load("coches.net")
    for said in ("VW Golf", "volkswagen golf"):
        f = parse(f"{said} from 2018 to 2022")
        url = build_url(b, resolve(b, f)[0][0], f, 2)
        assert url.startswith("https://www.bilbasen.dk/brugt/bil/vw/ms-golf-serie?")
        assert url.endswith("yearfrom=2018&yearto=2022&page=2")
    f = parse("Seat León from 2019 to 2023")
    assert "ModelIds%5B0%5D=410&MinYear=2019&MaxYear=2023" in build_url(c, resolve(c, f)[0][0], f)
    with pytest.raises(RecipeError, match="no price_max"):
        build_url(b, resolve(b, parse("VW Golf"))[0][0], Filters(price_max=9))


def test_the_newer_recipe_wins(tmp_path):
    shipped = load("sauto.cz")
    save(shipped.model_copy(update={"route": "browser"}), tmp_path)
    assert load("sauto.cz", tmp_path).route == "browser"  # same version: the copy with the names read so far
    save(shipped.model_copy(update={"version": shipped.version - 1, "route": "browser"}), tmp_path)
    assert load("sauto.cz", tmp_path) == shipped


async def test_site_search_uses_the_recipe_unless_turned_off(monkeypatch, tmp_path):
    monkeypatch.setenv("CARSTAT_HOME", str(tmp_path))
    _recipe, site, router, req, _f = setup("sauto.cz")
    monkeypatch.setenv("CARSTAT_RECIPES", "false")
    res, _url = await site_search.fetch(router, req)
    assert "recipe" not in res.meta
    site.log.clear()
    monkeypatch.delenv("CARSTAT_RECIPES")
    res, _url = await site_search.fetch(router, req)
    assert res.meta["recipe"] == "sauto.cz@1" and all("/api/v1/" in u for u in site.log)
    # this recipe's names were written by hand: another one is searched as on any site, not refused
    unknown, _url = await site_search.fetch(router, req.model_copy(update={"query": "Tesla 3"}))
    assert "recipe" not in unknown.meta


async def test_the_http_fetcher_hands_a_json_answer_through(tmp_path):
    body = sauto([(i, "Octavia", 2020) for i in range(100)], 100).encode()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/api"
        got = await HttpAdapter(Settings(home=tmp_path)).run(FetchRequest(url=url), None)
    finally:
        srv.shutdown()
    assert got.outcome == Outcome.OK, got.detail
    assert len(read_page(load("sauto.cz"), got.raw)[0]) == 100
