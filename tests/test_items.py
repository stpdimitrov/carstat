"""Automatic list extraction, search-template unescaping, re-navigation after a challenge."""

from pathlib import Path

import pytest

from carstat.adapters.scrapling.fetchers import landed_elsewhere
from carstat.discovery import site_search as ss
from carstat.extract.items import extract_items
from carstat.normalize import normalize

FIX = Path(__file__).parent / "fixtures"
BASE = "https://shop.example/search?q=lamp"


def test_cards_become_items_with_generic_fields():
    items = extract_items((FIX / "listing_cards.html").read_bytes(), BASE)
    assert [i["title"] for i in items] == [
        "Blue lamp, brass base",
        "Red lamp, steel base",
        "Green lamp, oak base",
        "White desk lamp",
    ]  # nav and footer lists are ignored
    first = items[0]
    assert first["url"] == "https://shop.example/lot/101" and first["image"] == "https://shop.example/img/101.jpg"
    assert first["price"] == "$ 1,250" and first["condition"] == "Used" and first["location"] == "Berlin"
    assert items[2]["price"] == "€ 450"


def test_table_rows_become_items_with_column_names():
    items = extract_items((FIX / "listing_table.html").read_bytes(), BASE)
    assert items[0] == {
        "lot": "A-1",
        "name": "Blue lamp",
        "date": "2026-11-01",
        "final_bid": "$1,250",
        "url": "https://shop.example/lot/A-1",
        "title": "Blue lamp",
    }
    assert len(items) == 3


@pytest.mark.parametrize("name", ["static_product.html", "cloudflare_challenge.html", "spa_shell.html"])
def test_non_list_pages_have_no_items(name):
    assert extract_items((FIX / name).read_bytes(), BASE) == []


def test_list_items_become_one_record_each_with_their_own_urls():
    items = extract_items((FIX / "listing_cards.html").read_bytes(), BASE)
    data = {"title": "Search results", "canonical": "https://shop.example/", "json_ld": [], "items": items}
    rows = normalize(data, source="shop.example", source_url=BASE)
    assert len(rows) == 4 and len({r.dedupe_key for r in rows}) == 4
    assert rows[0].source_url == "https://shop.example/lot/101"  # not the page's canonical (site root)
    assert rows[0].data["price"] == "1250" and rows[0].data["currency"] == "USD"
    assert rows[0].data["attributes"]["location"] == "Berlin"


def test_page_without_items_still_one_page_record():
    rows = normalize(
        {"title": "About", "canonical": "https://shop.example/about", "json_ld": []}, source="shop.example"
    )
    assert len(rows) == 1 and rows[0].source_url == "https://shop.example/about"


def test_escaped_search_template_is_repaired():
    saved = "https://site.example/?do=search&amp;subaction=search&amp;story={query}"
    assert ss.apply(saved, "search for blue lamp") == "https://site.example/?do=search&subaction=search&story=blue+lamp"
    ld = """<script type="application/ld+json">{"@type":"WebSite","potentialAction":{"@type":"SearchAction",
    "target":"https://site.example/?do=search&amp;subaction=search&amp;story={search_term_string}",
    "query-input":"required name=search_term_string"}}</script>"""
    assert ss.find_search_template(ld, "https://site.example/") == (
        "https://site.example/?do=search&subaction=search&story={query}"
    )


@pytest.mark.parametrize(
    ("wanted", "final", "elsewhere"),
    [
        ("https://a.example/?do=search&story=x", "https://a.example/", True),  # query dropped
        ("https://a.example/lot/1", "https://a.example/", True),
        ("https://a.example/lot/1", "https://a.example/lot/1/", False),
        ("https://a.example/s?q=x", "https://a.example/s?q=x", False),
    ],
)
def test_landed_elsewhere(wanted, final, elsewhere):
    assert landed_elsewhere(wanted, final) is elsewhere


async def test_stealth_reopens_target_when_challenge_lands_on_home(monkeypatch):
    from carstat.adapters.scrapling.fetchers import StealthAdapter
    from carstat.config import Settings
    from carstat.core.models import FetchRequest

    class Page:
        def __init__(self, url):
            self.url, self.status, self.headers = url, 200, {}
            self.body = b"<html><body>" + b"<p>text</p>" * 100 + b"</body></html>"

        def css(self, q):
            class E(list):
                first = None

            return E()

    class Pool:
        def __init__(self):
            self.calls = []

        async def fetch(self, site, url, **kw):
            self.calls.append(url)
            return Page("https://a.example/" if len(self.calls) == 1 else url)

    pool = Pool()
    target = "https://a.example/?do=search&story=x"
    res = await StealthAdapter(Settings(), pool).run(FetchRequest(url=target), None)  # type: ignore[arg-type]
    assert pool.calls == [target, target] and res.final_url == target


def test_items_inside_a_form_and_with_mixed_classes():
    from carstat.extract.items import extract_items

    rows = "".join(
        f'<div class="item{" TOP" if i < 2 else ""}"><a href="/ad-{i}">Acme 540 number {i}</a>'
        f"<div>{i}9 900 € · {2018 + i} · mark <input type=checkbox name=m{i}></div></div>"
        for i in range(5)
    )
    page = f"<html><body><form name='list'>{rows}</form></body></html>"
    items = extract_items(page, "https://x.example/")
    assert [i["url"] for i in items] == [f"https://x.example/ad-{i}" for i in range(5)]


def test_title_is_the_entrys_own_repeated_link_not_the_sellers():
    from carstat.extract.items import extract_items

    rows = "".join(
        f'<div class="item"><a href="/ad-{i}"><img alt="Photo"></a><a href="/ad-{i}">Acme 540 xDrive {i}</a>'
        f'<span>{i}9 900 €</span><a href="https://dealer{i}.example/">Big Dealer Name Sofia - importer and lease</a>'
        f'<a href="/ad-{i}">More details and 5 photos</a></div>'
        for i in range(4)
    )
    items = extract_items(f"<html><body><div>{rows}</div></body></html>", "https://x.example/")
    assert items[0]["url"] == "https://x.example/ad-0" and items[0]["title"] == "Acme 540 xDrive 0"
    assert all(i["url"].startswith("https://x.example/ad-") for i in items)


def test_price_from_the_price_element_before_free_text():
    card = (
        '<div class="item"><h3><a href="/ad-{i}">Мезонет {i}</a></h3>'
        '<div class="price">193 000 €</div><div class="info">193 000 € 78 кв.м, 3 спални</div></div>'
    )
    page = "<html><body><div class='ads'>" + "".join(card.format(i=i) for i in range(4)) + "</div></body></html>"
    items = extract_items(page, "https://site.bg/")
    assert len(items) == 4 and all(i["price"] == "193 000 €" for i in items)
