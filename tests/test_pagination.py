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
    assert len(res.meta["pages"]) == 4 and "no next page" in res.meta["pagination"]


async def test_max_pages_caps_and_one_page_means_no_paging():
    site = Pages(last=9)
    r = Router([site], MemoryProfileStore())
    res, _ = await ss.fetch(r, FetchRequest(url="https://s.example/acme/", max_pages=3))
    assert len(res.data["items"]) == 9 and "max_pages=3" in res.meta["pagination"]
    site.urls.clear()
    res, _ = await ss.fetch(r, FetchRequest(url="https://s.example/acme/", max_pages=1))
    assert site.urls == ["https://s.example/acme/"] and "pages" not in res.meta


async def test_stops_when_a_page_adds_nothing_new():
    site = Pages(last=9, repeat_after=2)
    res, _ = await ss.fetch(Router([site], MemoryProfileStore()), FetchRequest(url="https://s.example/acme/"))
    assert len(res.data["items"]) == 6 and "repeated an earlier page" in res.meta["pagination"]
