"""The site's own search form, read and filled generically (lists, year/price fields, POST, non-UTF-8)."""

from urllib.parse import parse_qsl

from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.discovery import site_search as ss
from carstat.discovery.forms import best_fill, read_forms, search_page_links
from carstat.discovery.query import parse

YEARS = "".join(f"<option value='{y}'>{y}</option>" for y in range(2026, 1990, -1))
FORM_PAGE = (
    "<html><head><meta charset='windows-1251'><title>Търсене</title></head><body>"
    "<form method='post' action='/pcgi/find.cgi'><input type='hidden' name='act' value='3'>"
    "<select name='marka'><option value=''>Марка</option><option>Acme (717)</option><option>Zenith</option>"
    "<option>Alfa Blue</option></select>"
    "<select name='model'><option value=''>Модел</option></select>"
    f"<select name='f10'><option value=''>от</option>{YEARS}</select>"
    f"<select name='f11'><option value=''>до</option>{YEARS}</select>"
    "<label for='p1'>Цена от</label><input id='p1' name='price' type='text'>"
    "<label for='p2'>Цена до</label><input id='p2' name='price1' type='text'>"
    "<input type='submit' value='Търси'></form></body></html>"
).encode("cp1251")


def test_read_and_fill_lists_years_and_encoding():
    forms = read_forms(FORM_PAGE, "https://cars.example/search/goods")
    assert len(forms) == 1 and forms[0].method == "post" and forms[0].encoding.lower() == "windows-1251"
    filled = best_fill(forms, parse("Acme 540 from 2024 to 2024 under 30000"))
    p = dict(filled.params)
    assert p["marka"] == "Acme (717)" and p["f10"] == "2024" and p["f11"] == "2024" and p["price1"] == "30000"
    assert p["act"] == "3" and "price" not in p and filled.left == ["540"] and filled.ranges == ["price", "year"]
    url, post = filled.request()
    assert url == "https://cars.example/pcgi/find.cgi" and post.page == "https://cars.example/search/goods"
    assert post.words == ["540"]  # a browser places it in the model list the page fills after the make


def test_multi_word_option_and_text_box():
    page = (
        "<form action='/s'><input name='q' placeholder='Search'>"
        "<select name='m'><option value=''>any</option><option value='7'>Alfa Blue</option></select></form>"
    )
    filled = best_fill(read_forms(page, "https://x.example/"), parse("alfa blue lamp"))
    assert dict(filled.params) == {"q": "lamp", "m": "7"} and filled.listed == ["alfa", "blue"]
    assert filled.request()[0] == "https://x.example/s?q=lamp&m=7"


def test_search_link_and_guarded_form():
    home = '<a href="/search/goods">Търсене</a> <a href="/about">About</a> <a href="https://o.example/search">x</a>'
    assert search_page_links(home, "https://cars.example/") == ["https://cars.example/search/goods"]
    guarded = "<form><input type=hidden name=token2 value=''><select name=m><option>Acme</option></select></form>"
    assert read_forms(guarded, "https://x.example/") == []


def row(i, name, year):
    return f'<div class="ad"><h3><a href="/ad-{i:08d}">{name}</a></h3><p>{i} €</p><span>{year} y.</span></div>'


HOME = '<html><body><a href="/search/goods">Търсене</a><a href="/about">About</a></body></html>'
RESULTS = (
    "<html><body><div class='list'>"
    + "".join(row(i, n, y) for i, (n, y) in enumerate([("Acme 540 d", 2024), ("Acme 530", 2024), ("Acme 540 i", 2024)]))
    + "</div></body></html>"
)


class Site:
    route = Route.HTTP

    def __init__(self):
        self.posts = []

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        from carstat.extract.items import extract_items

        body, final = HOME.encode(), "https://cars.example/"
        if req.url == "https://cars.example/search/goods":
            body, final = FORM_PAGE, req.url
        elif req.form is not None:
            self.posts.append(dict(req.form.fields))
            body, final = RESULTS.encode(), "https://cars.example/obiavi/acme?y=2024"
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, final)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body, final_url=final, status_code=200)


class Catalog:
    route = Route.CATALOG

    def skip_reason(self, req, profile):
        return None if req.query else "no query"

    async def run(self, req, profile):
        return AdapterResult(outcome=Outcome.EMPTY, detail="no op")


async def test_site_search_uses_the_search_page_form_and_remembers_it():
    site, store = Site(), MemoryProfileStore()
    r = Router([Catalog(), site], store)
    res, url = await ss.fetch(r, FetchRequest(site="cars.example", query="Acme 540 from 2024 to 2024"))
    assert res.status == JobStatus.DONE and site.posts[0]["marka"] == "Acme (717)"
    assert sorted(i["title"] for i in res.data["items"]) == ["Acme 540 d", "Acme 540 i"]  # 540 narrowed here
    assert url == "https://cars.example/obiavi/acme?y=2024" and "form on" in res.meta["site_search"]
    assert (await store.get("cars.example")).search_form_page == "https://cars.example/search/goods"
    res, _ = await ss.fetch(r, FetchRequest(site="cars.example", query="Zenith"))
    assert len(site.posts) == 2 and site.posts[1]["marka"] == "Zenith"


def test_form_fields_encode_in_the_page_charset():
    from urllib.parse import urlencode

    filled = best_fill(read_forms(FORM_PAGE, "https://cars.example/s"), parse("Acme"))
    body = urlencode([("t", "Марка")], encoding=filled.form.encoding)
    assert dict(parse_qsl(body, encoding="cp1251")) == {"t": "Марка"}


def _ad(i, title):
    return f'<div class="item"><h3><a href="/obiava-{i:08d}">{title}</a></h3><div class="price">{i} 000 €</div></div>'


RE_HOME = (
    "<html><body><div class='top'><a href='/search'>Търсене</a> <a href='/search/kupuva'>Купува</a></div>"
    "<p>Продажби: <a href='/obiavi/prodazhbi/grad-sofiya/mezonet'>Мезонети (38 637)</a></p>"
    "<p>Наеми: <a href='/obiavi/naemi/grad-sofiya/mezonet'>Мезонети</a></p></body></html>"
)
WANTED_FORM = "<form action='/search/kupuva/find'><input name='q' placeholder='Търсене'></form>"
WANTED = (
    "<div class='list'>"
    + "".join(
        _ad(i, t)
        for i, t in enumerate(["Купува мезонет", "Купува къща", "Купува офис", "Купува гараж", "Купува парцел"])
    )
    + "</div>"
)
SALES = "<div class='list'>" + "".join(_ad(i, f"Продава мезонет София {i}") for i in range(6)) + "</div>"


class EstateSite(Site):
    def __init__(self, home=RE_HOME):
        super().__init__()
        self.urls, self.home = [], home

    async def run(self, req, profile):
        from carstat.extract.items import extract_items

        self.urls.append(req.url)
        pages = {
            "https://re.example/search/kupuva": WANTED_FORM,
            "https://re.example/search/kupuva/find?q=%D0%BC%D0%B5%D0%B7%D0%BE%D0%BD%D0%B5%D1%82": WANTED,
            "https://re.example/obiavi/prodazhbi/grad-sofiya/mezonet": SALES,
        }
        body = pages.get(req.url, self.home)
        final = req.url if req.url in pages else "https://re.example/"
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, final)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=final, status_code=200)


async def test_category_link_beats_a_side_search_page_and_a_stray_match_is_not_a_result():
    from carstat.core.router import SiteProfile

    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="re.example", search_form_page="https://re.example/search/kupuva"))
    site = EstateSite()
    r = Router([Catalog(), site], store)
    res, url = await ss.fetch(r, FetchRequest(site="re.example", query="мезонет"))
    assert res.status == JobStatus.DONE and url == "https://re.example/obiavi/prodazhbi/grad-sofiya/mezonet"
    assert len(res.data["items"]) == 6 and "browsed" in res.meta["site_search"]
    assert (await store.get("re.example")).search_form_page is None  # the wanted-ads form is forgotten
    assert not any("kupuva/find" in u for u in site.urls)  # a free-text side form waits for category links


async def test_a_form_whose_results_mostly_miss_the_words_is_not_a_result():
    site = EstateSite(home="<html><body><a href='/search/kupuva'>Търсене Купува</a></body></html>")
    r = Router([Catalog(), site], MemoryProfileStore())
    res, url = await ss.fetch(r, FetchRequest(site="re.example", query="мезонет"))
    assert res.status == JobStatus.NEEDS_HUMAN and url is None
    assert "1/5 items name the words" in res.meta["site_search"]
