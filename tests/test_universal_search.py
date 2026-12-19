"""Universal site search: typing into the site's search box, and the page's own data calls."""

from carstat.adapters.scrapling.fetchers import _prefer_data_calls, _record_json
from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss


def test_template_from_results_address():
    t = ss.template_from("https://s.example/lotSearchResults?free=true&query=acme%20550&qId=9f3", "acme 550")
    assert t == "https://s.example/lotSearchResults?free=true&query={query}"
    t = ss.template_from("https://s.example/iad/lamps/search?keyword=Acme+550&sfId=x1&rows=30", "Acme 550")
    assert t == "https://s.example/iad/lamps/search?keyword={query}&rows=30"
    assert ss.template_from("https://s.example/shop/acme-550/", "acme 550") == "https://s.example/shop/{query_slug}/"
    assert ss.template_from("https://s.example/shop/acme/550", "acme 550") == "https://s.example/shop/{query_path}"
    assert ss.template_from("https://s.example/results?id=77", "acme 550") is None  # the words aren't in it


def test_data_call_template():
    call = {"url": "https://s.example/api/search", "method": "POST", "post": '{"query":"acme 550","page":0}'}
    t = ss.data_call_template(call, "acme 550")
    assert t["post"] == '{"query":"{query}","page":0}' and t["has_query"]


def _entries(n):
    return [
        {"id": 1000 + i, "title": f"Acme 550 lot {i}", "price": 10 + i, "year": 2021, "place": "X", "lot": f"L{i}"}
        for i in range(n)
    ]


def test_page_data_call_entries_beat_the_rendered_ones():
    res = AdapterResult(outcome=Outcome.OK, data={"items": [{"title": "one card"}]}, final_url="https://s.example/r")
    calls = [
        {"url": "https://s.example/api/facets", "method": "GET", "status": 200, "data": {"facets": [{"n": 1}] * 5}},
        {
            "url": "https://s.example/api/search",
            "method": "POST",
            "post": "{}",
            "status": 200,
            "data": {"hits": _entries(12)},
        },
    ]
    out = _prefer_data_calls(res, calls, "https://s.example/r")
    assert len(out.data["items"]) == 12 and out.data["items"][0]["title"] == "Acme 550 lot 0"
    assert out.meta["data_call"] == {"url": "https://s.example/api/search", "method": "POST", "post": "{}"}
    # rendered entries that hold as many: the page wins
    many = AdapterResult(outcome=Outcome.OK, data={"items": [{"title": "c"}] * 10}, final_url="https://s.example/r")
    assert _prefer_data_calls(many, calls, "https://s.example/r").data["items"] == [{"title": "c"}] * 10


async def test_record_json_keeps_only_data_calls():
    sink = []

    class Req:
        def __init__(self, kind, method="GET"):
            self.resource_type, self.method, self.post_data = kind, method, None

    class Resp:
        def __init__(self, kind, ctype, body):
            self.request, self.headers, self.url, self.status, self._b = (
                Req(kind),
                {"content-type": ctype},
                "u",
                200,
                body,
            )

        async def body(self):
            return self._b

    handlers = []

    class Page:
        def on(self, ev, fn):
            handlers.append(fn)

    await _record_json(sink)(Page())
    await handlers[0](Resp("xhr", "application/json", b'{"a": [1]}'))
    await handlers[0](Resp("document", "application/json", b"{}"))
    await handlers[0](Resp("fetch", "text/html", b"<p>"))
    assert [c["data"] for c in sink] == [{"a": [1]}]


async def test_search_box_typed_in_a_browser_becomes_the_template():
    home = (
        "<html><body><div id='app'>" + "<p>Welcome to the lot finder, browse and bid</p>" * 20 + "</div></body></html>"
    )
    cards = "".join(
        f'<div class="lot"><h3><a href="/lot/{n}">Acme 550 lot {n}</a></h3><p>$ {n}</p></div>' for n in range(5)
    )
    typed = []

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
            if req.url.startswith("https://lots.example/results"):
                return page(cards, req.url)
            if req.url.rstrip("/") == "https://lots.example":
                return AdapterResult(outcome=Outcome.OK, data={"title": "t"}, raw=home.encode(), final_url=req.url)
            return AdapterResult(outcome=Outcome.EMPTY, detail="not found", status_code=404, raw=b"x")

    class Browser(Http):
        route = Route.BROWSER

        async def run(self, req, profile):
            if req.type_query:
                typed.append(req.type_query)
                return page(cards, "https://lots.example/results?free=true&query=acme%20550&qId=1")
            return await super().run(req, profile)

    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.SKIPPED, detail="no op")

    r = Router([Catalog(), Http(), Browser()], MemoryProfileStore())
    res, _ = await ss.fetch(r, FetchRequest(site="lots.example", query="acme 550", max_pages=1))
    assert res.status == JobStatus.DONE and len(res.data["items"]) == 5, res.meta.get("site_search")
    assert typed == ["acme 550"] and "typed into the search box" in res.meta["site_search"]
    p = await r.profiles.get("lots.example")
    assert p.search_url == "https://lots.example/results?free=true&query={query}"
    typed.clear()
    _, url2 = await ss.fetch(r, FetchRequest(site="lots.example", query="acme 551", max_pages=1))
    assert url2 == "https://lots.example/results?free=true&query=acme+551" and typed == []  # the template, no typing
