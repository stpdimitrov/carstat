"""Generic steps from the fifth live run: the search input by its label, dropdown forms, a box behind a
button, plausible result counts, partial paging, and learning the page's own search call."""

import asyncio

import pytest

from carstat.core.models import AdapterResult, FetchResult, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss
from carstat.normalize.pipeline import normalize
from carstat.quality.checks import check, shown_totals

# ---- the search input, found in a real browser ------------------------------------------------------

LABELLED = """<html><body><form action="/loc"><input type=search id=locationText aria-label="Location"></form>
<form action="/s"><label for=q>Wonach suchst du?</label><input id=q name=keyword></form></body></html>"""
DROPDOWNS = """<html><body><input type=search id=place placeholder="City or region">
<form action="/list" method=get><select name=make><option value="">Any</option><option value=7>Acme</option>
<option value=8>Other</option></select><select name=model><option value="">Any</option></select>
<button>Go</button></form><script>
document.querySelector('[name=make]').addEventListener('change', () => setTimeout(() => {
 document.querySelector('[name=model]').innerHTML =
   '<option value="">Any</option><option value=55>540</option><option value=56>530</option>'; }, 200));
</script></body></html>"""
BEHIND_BUTTON = """<html><body><header><button aria-label="Open search"
 onclick="document.getElementById('b').style.display='block'">o</button>
<form id=b style="display:none" action="/r"><input name=x style="width:200px"></form></header></body></html>"""


@pytest.mark.parametrize(
    ("html", "lands"),
    [
        (LABELLED, "/s?keyword=Acme+540"),
        (DROPDOWNS, "/list?make=7&model=55"),
        (BEHIND_BUTTON, "/r?x=Acme+540"),
    ],
)
async def test_search_reaches_the_results_page(html, lands):
    pw = pytest.importorskip("playwright.async_api")
    from carstat.adapters.scrapling.fetchers import _type_search

    async with pw.async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Exception:
            try:
                browser = await p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
            except Exception:
                pytest.skip("no browser here")
        page = await browser.new_page()
        await page.route(
            "**/*",
            lambda r: r.fulfill(
                body=html if r.request.url.endswith("/") else "<p>results</p>", content_type="text/html"
            ),
        )
        await page.goto("http://t.example/")
        await asyncio.wait_for(_type_search("Acme 540")(page), 40)
        url = page.url
        await browser.close()
    assert url == "http://t.example" + lands


# ---- result counts ------------------------------------------------------------------------------------


def _listing(n: int, page_html: str, **meta) -> FetchResult:
    items = [{"title": f"Acme 540 no {i}", "url": f"https://s.example/i/{i}"} for i in range(n)]
    return FetchResult(status=JobStatus.DONE, attempts=[], data={"items": items}, raw=page_html.encode(), meta=meta)


def test_a_count_below_one_page_of_entries_is_not_the_listing_count():
    page = "<p>3 matches in saved searches</p><p>Showing 1-50 of 182 results</p>"
    assert shown_totals(page) == [3, 182]
    _res, rep = check(
        _listing(50, page, pages_complete=False, total_pages=4),
        None,
        min_match_rate=0.6,
        count_tolerance=0.15,
    )
    assert rep.ok and rep.shown_total == 182


def test_a_page_that_shows_too_few_results_still_fails():
    _res, rep = check(
        _listing(5, "<p>40 results</p>", pages_complete=True), None, min_match_rate=0.6, count_tolerance=0.15
    )
    assert not rep.ok


async def test_paging_that_stops_before_the_shown_page_count_is_incomplete():
    from carstat.core.models import FetchRequest
    from carstat.discovery.pagination import paginate

    first_html = '<div class="pager"><a href="/l?page=2">2</a><a href="/l?page=4">4</a></div>'
    other = [{"title": f"Menu {i}", "x": 1} for i in range(5)]

    class Rung:
        route = Route.HTTP

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.OK, raw=b"<p>other</p>", data={"items": other}, status_code=200)

    router = Router([Rung()], MemoryProfileStore())
    first = _listing(20, first_html, final_url="https://s.example/l")
    out = await paginate(router, FetchRequest(url="https://s.example/l"), first, "https://s.example/l", max_pages=3)
    assert out.meta["pages_complete"] is False


# ---- learning the page's own search call ---------------------------------------------------------------


def test_example_args_are_three_real_searches():
    items = [{"title": "2019 Acme 540 xi"}, {"title": "2020 Acme 540 i"}, {"title": "2018 Acme 530 i"}]
    ex = ss.example_args("Acme 540", items)
    assert ex[0] == "Acme 540" and ex[1] == "Acme" and len(ex) == 3 and ex[2].lower() != "acme 540"


async def test_a_captured_search_call_is_learned_with_generated_examples():
    seen = []

    class Learn:
        route = Route.LEARN

        def skip_reason(self, req, profile):
            return None

        async def run(self, req, profile):
            seen.append(req.learn)
            return AdapterResult(outcome=Outcome.OK, detail="learned")

    router = Router([Learn()], MemoryProfileStore())
    call = {"url": "https://s.example/api/search?q={query}", "method": "GET", "post": None, "has_query": True}
    items = [{"title": "Acme 540 xi"}, {"title": "Acme 540 i"}, {"title": "Acme 530 touring"}]
    note = await ss.learn_data_call(router, "s.example", call, "Acme 540", items)
    assert note and "ok" in note
    spec = seen[0]
    assert spec.trigger == "https://s.example/api/search?q={q}"
    assert spec.args == {"q": "Acme 540"} and spec.args2 == {"q": "Acme"} and spec.args3["q"]


async def test_a_post_body_search_call_is_not_learned():
    router = Router([], MemoryProfileStore())
    call = {"url": "https://s.example/api", "method": "POST", "post": '{"q": "{query}"}', "has_query": True}
    assert await ss.learn_data_call(router, "s.example", call, "Acme 540", []) is None


# ---- rows with no telling keys get their schema from their text ------------------------------------------


def test_free_text_rows_are_recognised_by_their_content():
    rows = {
        "columns": ["title", "url", "details"],
        "rows": [
            ["2019 Acme 540", "https://s.example/1", "Lot 1234 | 3,528 mi | Estimate $8,000 USD"],
            ["2018 Acme 530", "https://s.example/2", "120,000 km | runs"],
        ],
    }
    out = normalize(rows, source="s.example")
    assert out[0].schema == "vehicle"
    assert out[0].data["attributes"]["estimate"] == "$8,000 USD"


# ---- consent walls -------------------------------------------------------------------------------------

CONSENT = """<html><body><div id=wall style="position:fixed;inset:0;background:#fff;z-index:9">
<p>We use cookies</p><button onclick="document.getElementById('wall').remove()">Reject</button>
<button onclick="document.getElementById('wall').remove(); document.body.dataset.ok='1'">Alle akzeptieren</button>
</div><form action="/s"><input type=search name=q placeholder="Search"></form></body></html>"""


async def test_consent_dialog_is_accepted_before_searching():
    pw = pytest.importorskip("playwright.async_api")
    from carstat.adapters.scrapling.fetchers import _type_search, _with_consent

    async with pw.async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Exception:
            try:
                browser = await p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
            except Exception:
                pytest.skip("no browser here")
        page = await browser.new_page()
        await page.route(
            "**/*",
            lambda r: r.fulfill(
                body=CONSENT if r.request.url.endswith("/") else "<p>results</p>", content_type="text/html"
            ),
        )
        await page.goto("http://t.example/")
        accepted = None

        async def look(pg):
            nonlocal accepted
            accepted = await pg.evaluate("document.body.dataset.ok")
            await _type_search("Acme 540")(pg)

        await asyncio.wait_for(_with_consent(look)(page), 40)
        url = page.url
        await browser.close()
    assert accepted == "1" and url == "http://t.example/s?q=Acme+540"


def test_a_redirect_to_a_consent_page_is_not_the_page():
    from carstat.adapters.scrapling.fetchers import consent_page

    assert consent_page("https://www.site.example/list?q=x", "https://cmp.other.example/nastaveni-souhlasu?x=1")
    assert consent_page("https://site.example/a", "https://site.example/consent?return=/a")
    assert not consent_page("https://site.example/a", "https://site.example/a?page=1")
    assert not consent_page("https://site.example/a", "https://site.example/b")


def test_406_is_a_block():
    from carstat.core.block_detector import Verdict, detect

    assert detect(406, b"<html>Not Acceptable</html>").verdict == Verdict.BLOCKED


# ---- entries must be named, linked to pages, and answer the words asked ------------------------------


def test_price_labels_are_not_titles():
    from carstat.extract.items import extract_items

    cards = "".join(
        f'<div class="card"><a href="/ad/{i}"><img alt="Acme Golf {i} TSI"></a><h3>€ {100 + i}</h3>'
        f'<a href="/ad/{i}">Acme Golf {i} TSI comfort</a><span>Excl. Govt. Charges</span></div>'
        for i in range(6)
    )
    items = extract_items(f"<html><body><main>{cards}</main></body></html>", "https://s.example/q")
    assert items and all("Acme Golf" in i["title"] for i in items), [i.get("title") for i in items]


def test_links_to_data_endpoints_are_not_entry_links():
    from carstat.extract.items import extract_items

    cards = "".join(
        f'<div class="card"><a href="/_details/api/v1/price-guide/x/AD-{i}">price guide</a>'
        f'<a href="/cars/details/acme-golf-{i}/AD-{i}"><h3>Acme Golf {i}</h3></a></div>'
        for i in range(6)
    )
    items = extract_items(f"<html><body><main>{cards}</main></body></html>", "https://s.example/q")
    assert items and all("/cars/details/" in i["url"] for i in items)


def test_other_models_on_the_page_are_not_matches():
    from carstat.discovery.query import Filters

    items = [
        {"title": f"VW Golf {i}", "url": f"https://s.example/vw/golf/{i}", "text": f"Volkswagen VW Golf {i}"}
        for i in range(8)
    ]
    items += [
        {"title": "VW up", "url": "https://s.example/vw/up/9", "text": "VW up Volkswagen Golf alternative"},
        {"title": "Other Fabia", "url": "https://s.example/other/fabia/10", "text": "Fabia vs Volkswagen Golf"},
    ]
    res = FetchResult(status=JobStatus.DONE, attempts=[], data={"items": items})
    out, rep = check(res, Filters(words=["volkswagen", "golf"]), min_match_rate=0.6, count_tolerance=0.15)
    assert rep.ok and [i["title"] for i in out.data["items"]] == [f"VW Golf {i}" for i in range(8)]


def test_a_listing_for_other_words_is_held():
    from carstat.discovery.query import Filters

    items = [{"title": f"Acme Panda 4x4 {i}", "url": f"https://s.example/a/{i}", "text": "x"} for i in range(5)]
    res = FetchResult(
        status=JobStatus.DONE,
        attempts=[],
        data={"items": items},
        meta={"browsed_url": "https://s.example/auto/?q=panda+4x4"},
    )
    _out, rep = check(res, Filters(words=["acme", "panda"]), min_match_rate=0.6, count_tolerance=0.15)
    assert not rep.ok and "searched for 'panda 4x4'" in rep.reasons[0]


def test_entries_named_by_prices_are_held():
    items = [{"title": f"€ {100 + i}", "url": f"https://s.example/a/{i}", "text": "Acme Golf"} for i in range(5)]
    res = FetchResult(status=JobStatus.DONE, attempts=[], data={"items": items})
    _out, rep = check(res, None, min_match_rate=0.6, count_tolerance=0.15)
    assert not rep.ok and "no name" in rep.reasons[0]
