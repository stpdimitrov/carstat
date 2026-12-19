"""Fixes from the fourth live run: async page setup, the right search box, the list that names the words."""

import inspect

from carstat.adapters.scrapling.fetchers import _FIND_BOX_JS, _record_json
from carstat.core.models import AdapterResult, FetchRequest, FetchResult, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss
from carstat.extract.items import extract_item_groups


class Rung:
    def __init__(self, route, outcome, status=None):
        self.route, self.outcome, self.status, self.calls = route, outcome, status, 0

    def skip_reason(self, req, profile):
        return None

    async def run(self, req, profile):
        self.calls += 1
        return AdapterResult(outcome=self.outcome, detail=self.outcome.value, status_code=self.status, raw=b"x")


def test_page_setup_is_awaitable():
    # async sessions await page_setup(page): a plain function returned None and broke every browser fetch
    assert inspect.iscoroutinefunction(_record_json([]))


def test_search_box_finder_skips_location_fields():
    assert "location" in _FIND_BOX_JS and "postcode" in _FIND_BOX_JS


def _page() -> bytes:
    facets = "".join(f'<li><a href="/f/{i}">Make {i} option</a></li>' for i in range(30))
    cards = "".join(
        f'<div class="card"><a href="/item/{i}"><h3>Acme Rocket {i}</h3></a><span>{i} 000 EUR</span></div>'
        for i in range(5)
    )
    return f'<html><body><ul class="facets">{facets}</ul><section>{cards}</section></body></html>'.encode()


def _res(items, raw=None, meta=None) -> FetchResult:
    return FetchResult(
        status=JobStatus.DONE,
        attempts=[],
        data={"items": items},
        raw=raw,
        meta={"final_url": "https://shop.example/results", **(meta or {})},
    )


def test_page_keeps_the_list_that_names_the_words():
    raw = _page()
    assert extract_item_groups(raw, "https://shop.example/results")
    # the page's biggest list was the filter options: another list on the page names the words
    facets = [{"title": f"Make {i} option", "url": f"https://shop.example/f/{i}"} for i in range(30)]
    out = ss.by_content(_res(facets, raw), ["rocket"])
    titles = [i.get("title") or "" for i in out.data["items"]]
    assert titles and all("Rocket" in t for t in titles)


def test_data_call_entries_win_when_they_name_the_words():
    page = [{"title": f"Filter {i}", "url": f"https://shop.example/f/{i}"} for i in range(20)]
    called = [{"title": f"Acme Rocket {i}", "url": f"https://shop.example/i/{i}"} for i in range(8)]
    call = {"url": "https://shop.example/api/search?q=rocket", "method": "GET", "post": None}
    other = [{"title": f"Sale day {i}", "url": f"https://shop.example/d/{i}"} for i in range(40)]
    lists = [{"items": other, "call": {"url": "https://shop.example/api/calendar"}}, {"items": called, "call": call}]
    out = ss.by_content(_res(page, meta={"data_lists": lists}), ["rocket"])
    assert out.data["items"] == called
    assert out.meta["data_call"] == call and "data_lists" not in out.meta


def test_a_wrong_data_call_is_not_credited_when_the_page_list_wins():
    raw = _page()
    calendar = [{"title": f"Sale day {i}", "url": f"https://shop.example/d/{i}"} for i in range(40)]
    wrong = {"url": "https://shop.example/api/calendar", "method": "GET", "post": None}
    out = ss.by_content(_res(calendar, raw, meta={"data_call": wrong}), ["rocket"])
    assert all("Rocket" in i["title"] for i in out.data["items"])
    assert "data_call" not in out.meta


def test_page_list_stays_when_it_already_names_the_words():
    page = [{"title": f"Acme Rocket {i}", "url": f"https://shop.example/i/{i}"} for i in range(5)]
    out = ss.by_content(
        _res(page, meta={"data_lists": [{"items": [{"title": "x"}] * 9, "call": {"url": "u"}}]}), ["rocket"]
    )
    assert out.data["items"] == page and "data_call" not in out.meta


def test_default_port_is_not_a_move():
    assert ss._same_place("https://www.site.example:443/iad") == ss._same_place("https://www.site.example/iad/")
    assert ss._same_place("https://site.example:8443/a") != ss._same_place("https://site.example/a")


async def test_server_error_in_a_browser_does_not_go_to_stealth():
    http = Rung(Route.HTTP, Outcome.EMPTY, 500)
    browser, stealth = Rung(Route.BROWSER, Outcome.EMPTY, 500), Rung(Route.STEALTH, Outcome.OK)
    res = await Router([http, browser, stealth], MemoryProfileStore()).fetch(FetchRequest(url="https://a.example/x"))
    assert res.status != JobStatus.DONE
    assert (http.calls, browser.calls, stealth.calls) == (1, 1, 0)
