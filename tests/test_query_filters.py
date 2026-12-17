"""Search text -> words + ranges; a site whose front page only links single entries (regression:
'site BMW-like 540 from 2024 to 2024' followed one entry's page and returned an unrelated old item)."""

from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss
from carstat.discovery.query import Filters, item_matches, parse


def test_parse_words_and_ranges():
    f = parse("Acme 540 from 2024 to 2024")
    assert f.words == ["acme", "540"] and (f.year_min, f.year_max) == (2024, 2024)
    f = parse("blue lamp 2019-2021 under 30 000")
    assert f.words == ["blue", "lamp"] and (f.year_min, f.year_max, f.price_max) == (2019, 2021, 30000)
    assert parse("Acme 550").words == ["acme", "550"] and not parse("Acme 550").has_ranges
    assert (parse("lamps 2020+").year_min, parse("x от 2020 до 2022").year_max) == (2020, 2022)


def test_item_year_prefers_title_fields_then_first_year_in_text():
    f = Filters(year_min=2024, year_max=2024)
    assert item_matches({"title": "Acme 540", "text": "Acme 540 59 900 € november 2024 y. 44 028 км; until 2026"}, f)
    assert not item_matches({"title": "Acme 540", "text": "Acme 540 14 900 € november 2018 y. insured to 2024"}, f)
    assert not item_matches({"title": "Acme 540", "text": "no year here"}, f)
    assert not item_matches({"title": "Acme 540", "text": "2024 900 € month 2017 y."}, f)  # a price, not a year
    assert item_matches({"title": "Lamp", "price": "1 200 €"}, Filters(price_max=1500))


def entry(i: int, name: str, year: int) -> str:
    return (
        f'<div class="ad"><h3><a href="/ad-1179{i:07d}-{name.lower().replace(" ", "-")}">{name}</a></h3>'
        f"<p>{10 + i} 900 €</p><span>month {year} y.</span> <span>{100 + i} 000 km</span></div>"
    )


HOME = (
    "<html><head><title>Front</title></head><body>"
    '<div class="best">'
    + "".join(
        entry(i, n, y) for i, (n, y) in enumerate([("Acme X5 E70", 2008), ("Acme iX1", 2023), ("Zen E 200", 2022)])
    )
    + '</div><a href="/list/goods">see more</a><footer><a href="/list/vans">Vans</a> <a href="/list/boats">Boats</a>'
    '<a href="/search/goods">Search</a></footer></body></html>'
)


def listing(rows, page: int, last: int) -> str:
    pager = (
        '<div class="pagination">'
        + "".join(f'<a href="/list/goods/acme/540/p-{n}">{n}</a>' for n in range(2, last + 1))
        + "</div>"
    )
    body = "".join(entry(1000 * page + i, n, y) for i, (n, y) in enumerate(rows))
    return f"<html><head><title>Acme 540 list</title></head><body><div class='list'>{body}</div>{pager}</body></html>"


PAGES = {
    "https://cars.example/": HOME,
    "https://cars.example/list/goods/acme/540": listing(
        [("Acme 540 xDrive", 2018), ("Acme 540 i", 2024), ("Acme 540 B58", 2019)], 1, 2
    ),
    "https://cars.example/list/goods/acme/540/p-2": listing(
        [("Acme 540 d", 2024), ("Acme 540 M", 2017), ("Acme 540 Touring", 2021)], 2, 2
    ),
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
        body = PAGES.get(req.url.rstrip("/") if req.url.count("/") > 3 else req.url)
        if body is None:
            body = (  # an entry page: its own "similar" block holds unrelated entries
                "<html><body><h1>Acme X5 3.0D</h1>"
                + "".join(entry(i, f"Acme X5 3.0D {i}", 2008) for i in range(5))
                + "</body></html>"
                if "/ad-" in req.url
                else HOME
            )
            final = req.url if "/ad-" in req.url else "https://cars.example/"
        else:
            final = req.url
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, final)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=final, status_code=200)


class Catalog:
    route = Route.CATALOG

    def skip_reason(self, req, profile):
        return None if req.query else "no query"

    async def run(self, req, profile):
        return AdapterResult(outcome=Outcome.EMPTY, detail="no op")


async def test_entry_pages_are_not_followed_and_listing_path_is_found_and_filtered():
    site = Site()
    r = Router([Catalog(), site], MemoryProfileStore())
    res, url = await ss.fetch(r, FetchRequest(site="cars.example", query="Acme 540 from 2024 to 2024"))
    assert not any("/ad-" in u for u in site.urls)  # never browses a single entry
    assert res.status == JobStatus.DONE and url == "https://cars.example/list/goods/acme/540"
    assert sorted(i["title"] for i in res.data["items"]) == ["Acme 540 d", "Acme 540 i"]
    assert "2/6 in year 2024..2024" in res.meta["site_search"]


async def test_range_with_no_match_is_no_data_not_wrong_items():
    r = Router([Catalog(), Site()], MemoryProfileStore())
    res, _ = await ss.fetch(r, FetchRequest(site="cars.example", query="Acme 540 from 1990 to 1991"))
    assert res.status == JobStatus.NO_DATA and res.data is None


async def test_explicit_filters_win_over_parsed_text():
    r = Router([Catalog(), Site()], MemoryProfileStore())
    req = FetchRequest(
        site="cars.example", query="Acme 540 from 2024 to 2024", filters=Filters(year_min=2017, year_max=2018)
    )
    res, _ = await ss.fetch(r, req)
    assert sorted(i["title"] for i in res.data["items"]) == ["Acme 540 M", "Acme 540 xDrive"]
