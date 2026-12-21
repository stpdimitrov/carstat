"""Following a listing's next pages: universal detection, merge, stop conditions."""

from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss
from carstat.discovery.pagination import find_next_page


def listing(n: int, last: int, nav: str = "numbers") -> str:
    lots = "".join(
        f'<div class="lot"><h3><a href="/acme/x/{n}{k}">Acme lamp {n}{k}</a></h3><p>Price: $ {n}{k}</p></div>'
        for k in range(3)
    )
    if nav == "numbers":
        pager = (
            '<div class="navigation">'
            + " ".join(
                f'<a href="/acme/page/{i}/">{i}</a>' if i != n else f"<span>{i}</span>" for i in range(1, last + 1)
            )
            + "</div>"
        )
    elif nav == "rel":
        pager = f'<a rel="next" href="?page={n + 1}">more</a>' if n < last else ""
    else:  # "text"
        pager = f'<a class="btn" href="/acme?p={n + 1}">Next &raquo;</a>' if n < last else ""
    return f'<html><head><title>Acme {n}</title></head><body><div class="list">{lots}</div>{pager}</body></html>'


def test_next_by_rel_text_and_number():
    assert find_next_page(listing(1, 3, "rel"), "https://s.example/acme") == "https://s.example/acme?page=2"
    assert find_next_page(listing(2, 3, "text"), "https://s.example/acme?p=2") == "https://s.example/acme?p=3"
    assert find_next_page(listing(1, 3), "https://s.example/acme/") == "https://s.example/acme/page/2/"
    assert find_next_page(listing(2, 3), "https://s.example/acme/page/2/") == "https://s.example/acme/page/3/"
    assert find_next_page(listing(3, 3), "https://s.example/acme/page/3/") is None
    off_site = '<a rel="next" href="https://other.example/p2">next</a>'
    assert find_next_page(off_site, "https://s.example/") is None


class Pages:
    route = Route.HTTP

    def __init__(self, last: int, repeat_after: int | None = None):
        self.last, self.repeat_after, self.urls = last, repeat_after, []

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        from carstat.extract.items import extract_items

        self.urls.append(req.url)
        n = 1
        if "/page/" in req.url:
            n = int(req.url.rstrip("/").rsplit("/", 1)[1])
        if self.repeat_after and n > self.repeat_after:
            n = self.repeat_after  # a site that serves its last page for any higher number
        body = listing(n, self.last)
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)


async def test_follows_pages_and_merges_items():
    site = Pages(last=4)
    res, _ = await ss.fetch(Router([site], MemoryProfileStore()), FetchRequest(url="https://s.example/acme/"))
    assert res.status == JobStatus.DONE and len(res.data["items"]) == 12
    assert len(res.meta["pages"]) == 4 and "reached the last page" in res.meta["pagination"]


async def test_max_pages_caps_and_one_page_means_no_paging():
    site = Pages(last=9)
    r = Router([site], MemoryProfileStore())
    res, _ = await ss.fetch(r, FetchRequest(url="https://s.example/acme/", max_pages=3))
    assert len(res.data["items"]) == 9 and "stopped at 3 pages" in res.meta["pagination"]
    site.urls.clear()
    res, _ = await ss.fetch(r, FetchRequest(url="https://s.example/acme/", max_pages=1))
    assert site.urls == ["https://s.example/acme/"] and "pages" not in res.meta


async def test_stops_when_a_page_adds_nothing_new():
    site = Pages(last=9, repeat_after=2)
    res, _ = await ss.fetch(Router([site], MemoryProfileStore()), FetchRequest(url="https://s.example/acme/"))
    assert len(res.data["items"]) == 6 and "repeated an earlier page" in res.meta["pagination"]


def test_total_pages_from_pager_text_and_counts():
    from carstat.discovery.pagination import detect_total_pages, json_total

    assert detect_total_pages(listing(1, 7), "https://s.example/acme/") == (7, "pager")
    gap = (
        '<div class="pagination"><a href="/l?page=2">2</a> <a href="/l?page=3">3</a> ... '
        '<a href="/l?page=48">Last</a></div>'
    )
    assert detect_total_pages(gap, "https://s.example/l")[0] == 48
    assert detect_total_pages("<p>Page 1 of 12</p>", "https://s.example/l")[0] == 12
    assert detect_total_pages("<p>Showing 1-20 of 1,234 results</p>", "https://s.example/l", 20) == (
        62,
        "1234 results / 20 per page",
    )
    assert detect_total_pages("<p>just one page</p>", "https://s.example/l", 20) == (None, "")
    assert json_total({"data": [], "meta": {"total": 340, "total_pages": 17}}) == {"total": 340, "total_pages": 17}


async def test_all_pages_mode_uses_detected_total_and_cap():
    site = Pages(last=6)
    r = Router([site], MemoryProfileStore())
    res, _ = await ss.fetch(r, FetchRequest(url="https://s.example/acme/", max_pages=0))
    assert len(res.meta["pages"]) == 6 and res.meta["total_pages"] == 6
    assert res.meta["pagination"].startswith("site shows 6 pages (pager)")
    from carstat.discovery.pagination import paginate

    site.urls.clear()
    first = await r.fetch(FetchRequest(url="https://s.example/acme/"))
    capped = await paginate(
        r, FetchRequest(url="https://s.example/acme/"), first, "https://s.example/acme/", max_pages=0, cap=2
    )
    assert len(capped.meta["pages"]) == 2 and "capped at 2" in capped.meta["pagination"]


def test_page_url_when_pages_are_buttons():
    from carstat.discovery.pagination import page_url

    assert page_url("https://s.example/lst/acme/540", 2) == "https://s.example/lst/acme/540?page=2"
    assert page_url("https://s.example/l?sort=age&page=2", 3) == "https://s.example/l?sort=age&page=3"
    assert page_url("https://s.example/acme/page/2/", 3) == "https://s.example/acme/page/3/"
    assert page_url("https://s.example/l", 2, b'<a href="/x?pg=5">') == "https://s.example/l?pg=2"


async def test_count_without_links_uses_page_param():
    class Buttons(Pages):
        async def run(self, req, profile):
            from carstat.extract.items import extract_items

            self.urls.append(req.url)
            n = int(req.url.split("page=")[1]) if "page=" in req.url else 1
            body = listing(n, 3, "rel").replace('rel="next"', 'rel="nofollow"')
            body = body.replace("</body>", "<p>Showing 1-3 of 9 results</p><button>Next</button></body>")
            data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)

    site = Buttons(last=3)
    res, _ = await ss.fetch(Router([site], MemoryProfileStore()), FetchRequest(url="https://s.example/lst"))
    assert site.urls == ["https://s.example/lst", "https://s.example/lst?page=2", "https://s.example/lst?page=3"]
    assert len(res.data["items"]) == 9


async def test_stops_when_next_page_lists_other_things():
    class SeoTail(Pages):
        async def run(self, req, profile):
            from carstat.extract.items import extract_items

            self.urls.append(req.url)
            n = int(req.url.rstrip("/").rsplit("/", 1)[1]) if "/page/" in req.url else 1
            body = listing(n, 4)
            if n == 3:
                body = body.replace("/acme/x/", "/lst/acme/seo-")
            data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)

    res, _ = await ss.fetch(Router([SeoTail(4)], MemoryProfileStore()), FetchRequest(url="https://s.example/acme/"))
    assert len(res.data["items"]) == 6 and "lists something else" in res.meta["pagination"]


def test_items_from_other_sites_and_script_links_and_data_attributes():
    from carstat.extract.items import extract_items

    cards = "".join(
        f'<article data-guid="g{i}" data-price="{i}9950" data-first-registration="07-201{i}" data-testid="x"'
        ' data-boost-level="7" data-customer-id="555123">'
        f'<a class="t"><h2>Acme 540 {i}</h2></a><a href="/dealer/d{i}">Dealer {i}</a>'
        f"<p>€ {i}9,950 · 07/201{i}</p></article>"
        for i in range(4)
    )
    news = '<article><a href="https://news.example/x"><h2>Some news headline here</h2></a><p>text text</p></article>'
    items = extract_items(f"<html><body><div>{cards}{news}</div></body></html>", "https://www.cars.example/l")
    assert len(items) == 4 and all("url" not in i for i in items)  # never the dealer link
    assert items[0]["id"] == "g0" and items[0]["first_registration"] == "07-2010" and "testid" not in items[0]
    assert "boost_level" not in items[0] and "customer_id" not in items[0]  # tracking values the entry doesn't show


class WindowPages(Pages):
    """A pager that shows only three numbers around the current page (1 2 3, then 2 3 4, ...)."""

    async def run(self, req, profile):  # type: ignore[no-untyped-def]
        from carstat.extract.items import extract_items

        self.urls.append(req.url)
        n = int(req.url.rstrip("/").rsplit("/", 1)[1]) if "/page/" in req.url else 1
        lots = "".join(
            f'<div class="lot"><h3><a href="/acme/x/{n}{k}">Acme lamp {n}{k}</a></h3><p>$ {n}{k}</p></div>'
            for k in range(3)
        )
        nums = range(max(1, n - 1), min(self.last, max(1, n - 1) + 2) + 1)
        pager = '<div class="pagination">' + " ".join(f'<a href="/acme/page/{i}/">{i}</a>' for i in nums)
        pager += f' <a href="/acme/page/{n + 1}/">next</a></div>' if n < self.last else "</div>"
        body = f'<html><body><div class="list">{lots}</div>{pager}</body></html>'
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)


async def test_window_pager_is_a_floor_and_next_links_are_followed_past_it():
    site = WindowPages(last=7)
    res, _ = await ss.fetch(Router([site], MemoryProfileStore()), FetchRequest(url="https://s.example/acme/"))
    assert len(res.meta["pages"]) == 7 and len(res.data["items"]) == 21, res.meta["pagination"]


def test_script_opened_entries_get_their_link_from_the_page_data():
    from carstat.extract.items import extract_items

    ids = ["a977a5fc-ad75-49ba", "0aa1d0c7-1111-2222", "9dabab1c-3333-4444"]
    cards = "".join(
        f'<article data-guid="{g}"><a class="t"><h2>Acme 540 {i}</h2></a><a href="/dealer/d{i}">Dealer {i}</a>'
        f"<p>€ {i}9,950 · 07/201{i}</p></article>"
        for i, g in enumerate(ids)
    )
    blob = ",".join(
        f'{{"id":"{g}","url":"\\/offers\\/acme-540-{g}","fav":"/api/favorites/{g}","img":"/i/{g}.jpg"}}' for g in ids
    )
    page = f'<html><body><div>{cards}</div><script id="data" type="application/json">[{blob}]</script></body></html>'
    items = extract_items(page, "https://www.cars.example/lst")
    assert [i["url"] for i in items] == [f"https://www.cars.example/offers/acme-540-{g}" for g in ids]


def test_script_opened_entries_beat_a_block_of_link_lists():
    from carstat.extract.items import extract_items

    cards = "".join(
        f'<article class="card" data-guid="g{i:04d}-x"><h2>Acme 540 d Touring {i}</h2><p>€ {i}9,950 · 07/2021</p>'
        f"<span>Diesel</span><span>140 kW</span></article>"
        for i in range(20)
    )
    seo = "".join(
        f'<div class="links"><h3>Group {g}</h3><ul><li><a href="/lst/acme/{g}a">Acme 540 {g} one</a></li>'
        f'<li><a href="/lst/acme/{g}b">Acme 540 {g} two</a></li></ul></div>'
        for g in range(6)
    )
    page = f'<html><body><div class="results">{cards}</div><div class="seo">{seo}</div></body></html>'
    items = extract_items(page, "https://www.cars.example/lst")
    assert len(items) == 20 and items[0]["id"] == "g0000-x"


def test_a_pager_link_that_drops_the_search_words_gets_them_back():
    from carstat.discovery.pagination import keep_query

    base = "https://x.test/results/?keyword=Acme+540"
    assert keep_query("https://x.test/results/?page=2", base) == "https://x.test/results/?page=2&keyword=Acme+540"
    assert keep_query("https://x.test/results/?keyword=Acme&page=2", base).count("keyword") == 1
    assert keep_query("https://x.test/other/?page=2", base) == "https://x.test/other/?page=2"
