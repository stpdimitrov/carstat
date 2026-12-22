"""Extraction engine v2: structured sources, the validation gate, Claude's recipe (faked), navigation.

The pages below reproduce the failure classes of the holdout run (no site's real markup): entries without
links whose addresses sit in the page's script data, prices and logo texts as titles, links to modals on a
CDN and to help pages.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from carstat.core.router.profiles import SiteProfile
from carstat.extract import v2
from carstat.extract.items import extract_items
from carstat.extract.v2 import llm as llm_mod
from carstat.extract.v2.compact import compact
from carstat.extract.v2.llm import Entry, ListingRead, Pair, Picked, RecipeOut, Selector
from carstat.extract.v2.navigate import listing_urls, site_map
from carstat.extract.v2.structured import candidates
from carstat.extract.v2.validate import judge

BASE = "https://www.example-cars.test/search?q=fiat+panda"


def page(body: str, head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


class FakeLLM:
    def __init__(self, read: ListingRead | None = None, picked: Picked | None = None) -> None:
        self.read, self.picked = read, picked
        self.reads = 0
        self.seen: list[str] = []

    async def read_listing(self, page: str, base_url: str) -> tuple[ListingRead, int, int]:
        self.reads += 1
        self.seen.append(page)
        assert self.read is not None
        return self.read, 12_000, 1_500

    async def pick_listing(self, links: str, site: str, words: str) -> tuple[Picked, int, int]:
        self.seen.append(links)
        assert self.picked is not None
        return self.picked, 3_000, 100


@pytest.fixture(autouse=True)
def _llm_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    llm_mod.USAGE.clear()
    llm_mod.set_llm(None)
    monkeypatch.setenv("CARSTAT_EXTRACT_LLM", "false")  # each test that wants the model turns it on
    yield
    llm_mod.set_llm(None)
    llm_mod.USAGE.clear()


def use(monkeypatch: pytest.MonkeyPatch, fake: FakeLLM) -> None:
    monkeypatch.setenv("CARSTAT_EXTRACT_LLM", "true")
    llm_mod.set_llm(fake)


# -- structured sources ---------------------------------------------------------------------------------------

CARDS_NO_LINKS = "".join(
    f'<div class="card"><h2>Fiat Panda 1.2 Lounge {n}</h2><p class="price">{5000 + n} €</p><span>Torino</span></div>'
    for n in range(6)
)
NEXT = {
    "props": {
        "pageProps": {
            "items": [
                {
                    "subject": f"Fiat Panda 1.2 Lounge {n}",
                    "urls": {"default": f"https://www.example-cars.test/auto/fiat-panda-lounge-{n}.htm"},
                    "geo": {"town": "Torino"},
                    "features": {"price": f"{5000 + n} €", "year": "2015"},
                    "images": [{"url": f"https://img.example-cars.test/{n}.jpg"}],
                }
                for n in range(6)
            ]
        }
    }
}


def test_next_data_gives_the_links_the_cards_lack() -> None:
    html = page(CARDS_NO_LINKS + f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(NEXT)}</script>')
    # v1: no entry links to its own page (the page opens entries by script)
    assert not any("/auto/" in str(i.get("url")) for i in extract_items(html, BASE))
    got = v2.extract_sync(html, BASE)
    assert got["extract"]["source"] == "script#__NEXT_DATA__"
    assert [i["url"] for i in got["items"]][:2] == [
        "https://www.example-cars.test/auto/fiat-panda-lounge-0.htm",
        "https://www.example-cars.test/auto/fiat-panda-lounge-1.htm",
    ]
    assert got["items"][0]["title"] == "Fiat Panda 1.2 Lounge 0"
    assert got["items"][0]["price"] == "5000 €"


def test_json_ld_item_list_of_cars() -> None:
    ld = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": n,
                "item": {
                    "@type": "Car",
                    "brand": {"@type": "Brand", "name": "Fiat"},
                    "model": "Panda",
                    "name": f"Fiat Panda Cross {n}",
                    "url": f"/annonce/{n}",
                    "vehicleModelDate": "2019",
                    "mileageFromOdometer": {"@type": "QuantitativeValue", "value": 40000 + n},
                    "offers": {"@type": "Offer", "price": 9000 + n, "priceCurrency": "EUR"},
                },
            }
            for n in range(5)
        ],
    }
    html = page("<p>results</p>", f'<script type="application/ld+json">{json.dumps(ld)}</script>')
    got = v2.extract_sync(html, BASE)
    assert got["extract"]["source"] == "json-ld"
    first = got["items"][0]
    assert first["url"] == "https://www.example-cars.test/annonce/0"
    # the page's own field names stay for the normalizer's schemas (vehicleModelDate, mileageFromOdometer)
    assert (first["vehiclemodeldate"], first["mileagefromodometer"], first["price"]) == ("2019", 40000, 9000)
    assert first["brand"] == "Fiat"


def test_inline_state_assignment() -> None:
    state = {
        "search": {
            "total": 812,
            "ads": [
                {
                    "id": 1000 + n,
                    "make": "Fiat",
                    "model": "Panda",
                    "version": "1.0 Hybrid",
                    "detailUrl": f"/cars/fiat/panda/{1000 + n}",
                    "price": {"amount": 11000 + n, "currency": "EUR"},
                    "year": 2021,
                }
                for n in range(4)
            ],
        },
        "filler": "x" * 2000,
    }
    html = page(f"<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script><div>app</div>")
    got = v2.extract_sync(html, BASE)
    assert got["extract"]["source"].startswith("inline window.__INITIAL_STATE__")
    assert got["items"][0]["title"] == "Fiat Panda 1.0 Hybrid"
    assert got["items"][0]["url"] == "https://www.example-cars.test/cars/fiat/panda/1000"


def test_next_flight_data() -> None:
    rows = [{"name": f"Fiat Panda {n}", "href": f"/v/fiat-panda-{n}", "price": 7000 + n, "km": 9} for n in range(4)]
    payload = '0:["$","div",null,{}]\n' + f"5:{json.dumps({'listings': rows})}\n"
    html = page(f"<script>self.__next_f.push({json.dumps([1, payload])})</script>")
    found = dict(candidates(html, BASE))
    assert next(i["url"] for i in found["next flight"]) == "https://www.example-cars.test/v/fiat-panda-0"


# -- the validation gate ----------------------------------------------------------------------------------------


def test_validation_names_the_holdout_faults() -> None:
    items = [
        {"title": "$25,446 Excl. Govt. Charges", "url": "https://www.example-cars.test/cars/details/1"},
        {"title": "Forhandlerlogo", "url": "https://www.example-cars.test/brugt/bil/1"},
        {"title": "Forhandlerlogo", "url": "https://www.example-cars.test/brugt/bil/2"},
        {"title": "Forhandlerlogo", "url": "https://www.example-cars.test/brugt/bil/3"},
        {
            "title": "Toyota Corolla Ascent",
            "url": "https://resource.cdn-static.test/price-indicator/info-modal-v6.html",
        },
        {"title": "Toyota Corolla SX", "url": "https://www.example-cars.test/help/verified-badge"},
        {"title": "Toyota Corolla Hybrid", "url": None},
        {"title": "Toyota Corolla ZR", "url": "https://www.example-cars.test/cars/details/9"},
    ]
    v = judge("html#0", items, "https://www.example-cars.test/cars/toyota/corolla/")
    assert v.reasons == {"no name": 1, "label as name": 3, "link off site": 1, "link not an entry": 1, "no link": 1}
    assert [i["title"] for i in v.items] == ["Toyota Corolla ZR"]
    assert not v.ok


# -- Claude: read once, recipe kept, later pages without it -------------------------------------------------------

CARSALES_LIKE = page(
    '<div class="results">'
    + "".join(
        f'<div class="listing-item">'
        f'<a class="photo" href="/cars/details/2022-toyota-corolla-{n}/OAG-{n}/"><img src="/p/{n}.jpg" alt=""></a>'
        f'<div class="card-body"><span class="title" data-webm-clickvalue="sv-title">2022 Toyota Corolla Ascent {n}'
        f'</span><a class="price" href="https://resource.cdn-static.test/price-indicator/info-modal-v6.html">'
        f"<span>${20 + n},446</span> <span>Excl. Govt. Charges</span></a>"
        f'<a class="price" href="https://resource.cdn-static.test/price-indicator/info-modal-v6.html">?</a>'
        f'<span class="odometer">{30000 + n} km</span></div></div>'
        for n in range(8)
    )
    + "</div>"
)
URL = "https://www.example-cars.test/cars/toyota/corolla/"


def corolla_read(n: int = 8, recipe: bool = True) -> ListingRead:
    return ListingRead(
        is_listing=True,
        entries=[
            Entry(
                title=f"2022 Toyota Corolla Ascent {k}",
                url=f"/cars/details/2022-toyota-corolla-{k}/OAG-{k}/",
                price=f"${20 + k},446",
                fields=[Pair(name="Odometer", value=f"{30000 + k} km")],
            )
            for k in range(n)
        ]
        + [Entry(title="Lease a Corolla from $127/week", url="/lease/corolla", kind="ad")],
        recipe=RecipeOut(
            card="div.listing-item",
            title="span.title",
            url="a.photo",
            price="a.price",
            fields=[Selector(name="Odometer", css=".odometer")],
        )
        if recipe
        else None,
    )


async def test_model_reads_a_page_no_rule_could_and_its_recipe_is_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLLM(corolla_read())
    use(monkeypatch, fake)
    profile = SiteProfile(domain="example-cars.test")
    got = await v2.extract(CARSALES_LIKE, URL, profile)
    assert fake.reads == 1
    assert len(got["items"]) == 8
    assert got["items"][0]["title"] == "2022 Toyota Corolla Ascent 0"
    assert got["items"][0]["url"] == "https://www.example-cars.test/cars/details/2022-toyota-corolla-0/OAG-0/"
    assert got["items"][0]["odometer"] == "30000 km"
    assert got["extract"]["recipe"]["saved"] is True
    assert profile.extract_recipes[0]["card"] == "div.listing-item"
    assert llm_mod.USAGE["example-cars.test"].as_dict()["calls"] == 1
    # page 2 of the same layout: the stored recipe answers, no model call
    page2 = CARSALES_LIKE.replace("Ascent", "SX")
    again = await v2.extract(page2, URL + "?p=2", profile)
    assert fake.reads == 1
    assert again["extract"]["source"] == "recipe#0"
    assert again["items"][3]["title"] == "2022 Toyota Corolla SX 3"


async def test_model_entries_are_used_when_its_recipe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    read = corolla_read()
    assert read.recipe is not None
    read.recipe.card = "div.nothing-matches"
    use(monkeypatch, FakeLLM(read))
    profile = SiteProfile(domain="example-cars.test")
    got = await v2.extract(CARSALES_LIKE, URL, profile)
    assert got["extract"]["source"] == "llm"
    assert len(got["items"]) == 8  # the lease ad (kind=ad) is not an entry
    assert profile.extract_recipes == []


async def test_no_model_call_when_structured_data_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLLM(corolla_read())
    use(monkeypatch, fake)
    html = page(CARDS_NO_LINKS + f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(NEXT)}</script>')
    got = await v2.extract(html, BASE)
    assert fake.reads == 0 and got["extract"]["source"] == "script#__NEXT_DATA__"


async def test_calls_per_site_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CARSTAT_LLM_CALLS_PER_SITE", "2")
    read = corolla_read()
    assert read.recipe is not None
    read.recipe.card = "div.nothing-matches"  # never learns: every page would ask
    fake = FakeLLM(read)
    use(monkeypatch, fake)
    for _ in range(4):
        await v2.extract(CARSALES_LIKE, URL)
    assert fake.reads == 2


async def test_without_the_model_a_page_of_bad_entries_gives_none() -> None:
    v1 = extract_items(CARSALES_LIKE, URL)  # what the rules made of it: prices or nothing as names, modal links
    assert all("info-modal" in str(i.get("url")) or "Corolla" not in str(i.get("title")) for i in v1)
    got = await v2.extract(CARSALES_LIKE, URL)
    assert got["items"] == []  # held for a person rather than stored as prices with modal links
    assert got["extract"]["llm"].startswith("off")


def test_compact_page_keeps_selectors_and_drops_scripts() -> None:
    html = page('<nav><a href="/x">menu</a></nav><script>var x=1</script>' + CARSALES_LIKE)
    text = compact(html)
    assert 'class="listing-item"' in text and 'href="/cars/details/2022-toyota-corolla-0/OAG-0/"' in text
    assert "2022 Toyota Corolla Ascent 0" in text
    assert "var x" not in text and "menu" not in text


# -- navigation -----------------------------------------------------------------------------------------------


async def test_model_names_the_listing_address(monkeypatch: pytest.MonkeyPatch) -> None:
    home = page(
        '<a href="/buscador-gasolineras/">Gasolineras</a><a href="/segunda-mano/">Coches de segunda mano</a>'
        '<a href="https://other.test/x">ext</a>'
        '<form action="/search" method="get"><input name="MakeIds"><input type="hidden" name="t"></form>'
    )
    links = site_map(home, "https://www.example-cars.test/")
    assert "Coches de segunda mano -> https://www.example-cars.test/segunda-mano/" in links
    assert "other.test" not in links and "fields: MakeIds" in links
    fake = FakeLLM(
        picked=Picked(urls=["/seat/leon/segunda-mano/", "https://other.test/x"], template="/segunda-mano/?q={query}")
    )
    use(monkeypatch, fake)
    urls, tpl, how = await listing_urls(home, "https://www.example-cars.test/", "seat leon")
    assert urls == ["https://www.example-cars.test/seat/leon/segunda-mano/"]
    assert tpl == "https://www.example-cars.test/segunda-mano/?q={query}"
    assert how == {"input_tokens": 3000, "output_tokens": 100}


# -- through site search: the model names the listing no rule found ------------------------------------------


async def test_site_search_asks_the_model_when_no_link_names_the_words(monkeypatch: pytest.MonkeyPatch) -> None:
    from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
    from carstat.core.router import MemoryProfileStore, Router
    from carstat.discovery import site_search as ss

    monkeypatch.setenv("CARSTAT_EXTRACT_ENGINE", "v2")
    ld = {
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "Product", "name": f"Blue lamp model {n}", "url": f"/p/blue-lamp-{n}", "offers": {"price": n}}
            for n in range(1, 5)
        ],
    }
    listing = page("<p>lamps</p>", f'<script type="application/ld+json">{json.dumps(ld)}</script>')
    pages = {
        "https://shop.example/": page('<a href="/stores/">Our stores</a><a href="/c/lighting-2/">Lighting</a>'),
        "https://shop.example/find?text=blue+lamp": listing,
    }

    class Site:
        route = Route.HTTP

        def skip_reason(self, req: Any, profile: Any) -> str | None:
            return None if req.url else "needs a URL"

        async def run(self, req: Any, profile: Any) -> AdapterResult:
            body = pages.get(req.url)
            if body is None:
                return AdapterResult(outcome=Outcome.EMPTY, detail="not found", status_code=404, raw=b"nope")
            got = await v2.extract(body, req.url, profile)
            data = {"items": got["items"], "extract": got["extract"]}
            return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url)

    class Catalog:
        route = Route.CATALOG

        def skip_reason(self, req: Any, profile: Any) -> str | None:
            return None if req.query else "no query"

        async def run(self, req: Any, profile: Any) -> AdapterResult:
            return AdapterResult(outcome=Outcome.SKIPPED, detail="no callable op in catalog")

    fake = FakeLLM(picked=Picked(urls=["/c/lighting-2/"], template="/find?text={query}"))
    use(monkeypatch, fake)
    store = MemoryProfileStore()
    r = Router([Catalog(), Site()], store)
    res, url = await ss.fetch(r, FetchRequest(site="shop.example", query="blue lamp"))
    assert res.status in (JobStatus.DONE, JobStatus.NEEDS_REVIEW), res.meta.get("site_search")
    assert url == "https://shop.example/find?text=blue+lamp"
    assert "the model named https://shop.example/find?text=blue+lamp" in res.meta["site_search"]
    assert len(res.data["items"]) == 4
    assert "Our stores" in fake.seen[0]  # the model saw the site's links


# -- second holdout run: category/filter links passed as entries, the site's own abbreviation, silent sign-in --


def test_entry_ids_tell_records_from_category_links() -> None:
    from carstat.extract.v2.validate import has_entry_id

    assert has_entry_id("https://www.example-cars.test/auto/fiat-panda-lounge-672553916.htm")
    assert has_entry_id("https://www.example-cars.test/v/a1b2c3d4-e5f6-4711-8899-aabbccddeeff")
    assert has_entry_id("https://www.example-cars.test/item/aZ8kQ2xLp9")
    assert not has_entry_id("https://www.example-cars.test/l/fiat/panda/")
    assert not has_entry_id("https://www.example-cars.test/cars?make=fiat&body=hatch")
    assert not has_entry_id("https://www.example-cars.test/reviews/fiat-panda-2015-review")


FILTERS = "".join(
    f'<li class="facet"><a href="/cars/fiat/panda/{b}/">Fiat Panda {b}</a></li>'
    for b in ("hatch", "van", "cross", "sport", "lounge", "easy", "city", "trekking")
)
RECORD_CARDS = "".join(
    f'<article class="tile"><a href="/details/fiat-panda-12-lounge-{90000 + n}"><img alt="photo"></a>'
    f"<div><span>FIAT PANDA 1.2 LOUNGE</span><span>{5000 + n} €</span>"
    f'<a href="/details/fiat-panda-12-lounge-{90000 + n}">Details</a></div></article>'
    for n in range(8)
)


def test_filter_links_lose_to_record_links() -> None:
    html = page(f'<ul class="facets">{FILTERS}</ul><section class="results">{RECORD_CARDS}</section>')
    got = v2.extract_sync(html, BASE)
    items = got["items"]
    assert len(items) == 8 and all("/details/" in i["url"] for i in items)
    assert items[0]["title"].lower() == "fiat panda 1.2 lounge"  # the text that spells the link, not "Details"
    assert "5000" in str(items[0].get("price"))


async def test_a_failed_sign_in_turns_the_model_off_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    class AuthenticationError(Exception):
        pass

    class NoKey(FakeLLM):
        async def read_listing(self, page: str, base_url: str) -> tuple[ListingRead, int, int]:
            self.reads += 1
            raise AuthenticationError("invalid x-api-key")

    fake = NoKey()
    use(monkeypatch, fake)
    for _ in range(3):
        got = await v2.extract(CARSALES_LIKE, URL)
    assert fake.reads == 1  # off after the first failure, not retried per page
    reason = llm_mod.off_reason() or ""
    assert "AuthenticationError" in reason and "ant auth login" in reason
    assert "ant auth login" in str(got["extract"].get("llm"))


async def test_ai_mode_onboard_calls_the_model_only_for_a_new_site(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    fake = FakeLLM(corolla_read(recipe=False))
    use(monkeypatch, fake)
    onboarded = SiteProfile(domain="example-cars.test", last_success_at=datetime.now(UTC))
    got = await v2.extract(CARSALES_LIKE, URL, onboarded)
    assert fake.reads == 0 and "onboarded" in got["extract"]["llm"]
    await v2.extract(CARSALES_LIKE, URL, SiteProfile(domain="example-cars.test"))
    assert fake.reads == 1  # a site with no good run yet is onboarded with the model

    monkeypatch.setenv("CARSTAT_AI_MODE", "off")
    await v2.extract(CARSALES_LIKE, URL, SiteProfile(domain="example-cars.test"))
    assert fake.reads == 1
    monkeypatch.setenv("CARSTAT_AI_MODE", "always")
    await v2.extract(CARSALES_LIKE, URL, onboarded)
    assert fake.reads == 2


async def test_no_credit_turns_the_model_off_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    class BadRequestError(Exception):
        pass

    class Broke(FakeLLM):
        async def read_listing(self, page: str, base_url: str) -> tuple[ListingRead, int, int]:
            self.reads += 1
            raise BadRequestError("400 Your credit balance is too low to access the Anthropic API.")

    fake = Broke()
    use(monkeypatch, fake)
    for _ in range(2):
        await v2.extract(CARSALES_LIKE, URL)
    assert fake.reads == 1 and "credit" in (llm_mod.off_reason() or "")


def test_shared_button_text_is_taken_off_titles_and_off_link_names_dropped() -> None:
    from carstat.extract.v2.validate import judge

    items = [
        {
            "title": f"Save to favourites Fiat Panda 1.{n} Lounge",
            "url": f"{BASE[:30]}/v/cars/fiat-panda-1{n}-lounge-{70000 + n}",
        }
        for n in range(7)
    ]
    items.append({"title": "On request", "url": f"{BASE[:30]}/v/cars/fiat-panda-easy-79999"})
    v = judge("html#0", items, BASE)
    assert v.items[0]["title"] == "Fiat Panda 1.0 Lounge" and len(v.items) == 7
    assert v.reasons["name not in its link"] == 1


async def test_a_gateway_is_read_as_json_text_and_costs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("anthropic")
    from types import SimpleNamespace

    monkeypatch.setenv("CARSTAT_LLM_BASE_URL", "http://localhost:3001")
    monkeypatch.setenv("CARSTAT_LLM_API_KEY", "freellmapi-test")
    client = llm_mod.ClaudeLLM()
    assert client.gateway and not client.paid
    assert client.client.auth_token == "freellmapi-test"  # Bearer, as gateways want
    answers = ["Sure! here it is", '```json\n{"urls": ["/cars/fiat/panda/"], "template": null}\n```']
    sent: list[dict[str, Any]] = []

    async def create(**kw: Any) -> Any:
        sent.append(kw)
        text = answers[len(sent) - 1]
        usage = SimpleNamespace(input_tokens=100, output_tokens=10)
        return SimpleNamespace(model="qwen3-coder", content=[SimpleNamespace(text=text)], usage=usage)

    monkeypatch.setattr(client.client.messages, "create", create)
    picked, i, o = await client.pick_listing("links", "example-cars.test", "fiat panda")
    assert picked.urls == ["/cars/fiat/panda/"] and (i, o) == (200, 20) and len(sent) == 2
    assert "JSON schema" in sent[0]["system"] and "output_config" not in sent[0]
    llm_mod.record("example-cars.test", i, o, client)
    u = llm_mod.USAGE["example-cars.test"].as_dict()
    assert u["usd"] == 0 and u["models"] == ["qwen3-coder"]


def test_free_only_refuses_a_paid_model(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("anthropic")
    monkeypatch.setenv("CARSTAT_EXTRACT_LLM", "true")
    monkeypatch.setenv("CARSTAT_LLM_BASE_URL", "https://openrouter.ai/api")
    monkeypatch.setenv("CARSTAT_LLM_API_KEY", "sk-or-test")
    monkeypatch.setenv("CARSTAT_LLM_FREE_ONLY", "true")
    monkeypatch.setenv("CARSTAT_LLM_MODEL", "anthropic/claude-haiku-5.5")
    assert llm_mod.get_llm() is None and "not a :free model" in (llm_mod.off_reason() or "")
    llm_mod.set_llm(None)
    monkeypatch.setenv("CARSTAT_LLM_MODEL", "z-ai/glm-5.3:free")
    assert llm_mod.get_llm() is not None


async def test_a_rate_limit_turns_the_model_off_with_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    class RateLimitError(Exception):
        pass

    class Limited(FakeLLM):
        async def read_listing(self, page: str, base_url: str) -> tuple[ListingRead, int, int]:
            self.reads += 1
            raise RateLimitError("429 rate limit exceeded: free-models-per-day")

    fake = Limited()
    use(monkeypatch, fake)
    for _ in range(2):
        await v2.extract(CARSALES_LIKE, URL)
    assert fake.reads == 1 and "rate limit" in (llm_mod.off_reason() or "")


async def test_a_rate_limited_free_model_falls_back_to_another_free_one(monkeypatch: pytest.MonkeyPatch) -> None:
    anthropic = pytest.importorskip("anthropic")
    from types import SimpleNamespace

    import httpx

    monkeypatch.setenv("CARSTAT_LLM_BASE_URL", "https://openrouter.ai/api")
    monkeypatch.setenv("CARSTAT_LLM_API_KEY", "sk-or-test")
    monkeypatch.setenv("CARSTAT_LLM_FREE_ONLY", "true")
    monkeypatch.setenv("CARSTAT_LLM_MODEL", "z-ai/glm-5.3:free")
    monkeypatch.setenv("CARSTAT_LLM_FALLBACK_MODELS", '["vendor/paid-model", "qwen/qwen3:free"]')
    monkeypatch.setenv("CARSTAT_LLM_RATE_LIMIT_WAIT_S", "0")
    client = llm_mod.ClaudeLLM()
    assert client.models == ["z-ai/glm-5.3:free", "qwen/qwen3:free"]  # the paid one is never called
    asked: list[str] = []

    async def create(**kw: Any) -> Any:
        asked.append(kw["model"])
        if kw["model"] == "z-ai/glm-5.3:free":
            req = httpx.Request("POST", "https://openrouter.ai/api/v1/messages")
            resp = httpx.Response(429, request=req)
            body = {"error": {"message": "Provider returned error", "metadata": {"raw": "upstream busy"}}}
            raise anthropic.RateLimitError("429", response=resp, body=body)
        text = '{"urls": ["/used/"], "template": null}'
        usage = SimpleNamespace(input_tokens=10, output_tokens=5)
        return SimpleNamespace(model=kw["model"], content=[SimpleNamespace(text=text)], usage=usage)

    monkeypatch.setattr(client.client.messages, "create", create)
    picked, _, _ = await client.pick_listing("links", "example-cars.test", "fiat panda")
    assert picked.urls == ["/used/"] and asked == ["z-ai/glm-5.3:free", "z-ai/glm-5.3:free", "qwen/qwen3:free"]
    assert (
        llm_mod._detail(
            anthropic.RateLimitError(
                "429",
                response=httpx.Response(429, request=httpx.Request("GET", "https://x")),
                body={"error": {"message": "m", "metadata": {"raw": "upstream busy"}}},
            )
        )
        == "m upstream busy"
    )


def test_free_model_chain_defaults_and_comma_list(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("anthropic")
    monkeypatch.setenv("CARSTAT_LLM_BASE_URL", "https://openrouter.ai/api")
    monkeypatch.setenv("CARSTAT_LLM_API_KEY", "sk-or-test")
    monkeypatch.setenv("CARSTAT_LLM_FREE_ONLY", "true")
    monkeypatch.setenv("CARSTAT_LLM_MODEL", "z-ai/glm-5.3:free")
    assert llm_mod.ClaudeLLM().models == list(llm_mod.OPENROUTER_FREE_CHAIN)
    monkeypatch.setenv("CARSTAT_LLM_FALLBACK_MODELS", "a/one:free, b/two ,c/three:free")
    assert llm_mod.ClaudeLLM().models == ["z-ai/glm-5.3:free", "a/one:free", "c/three:free"]


async def test_a_model_with_unusable_answers_falls_through(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("anthropic")
    from types import SimpleNamespace

    monkeypatch.setenv("CARSTAT_LLM_BASE_URL", "https://openrouter.ai/api")
    monkeypatch.setenv("CARSTAT_LLM_API_KEY", "sk-or-test")
    monkeypatch.setenv("CARSTAT_LLM_FREE_ONLY", "true")
    monkeypatch.setenv("CARSTAT_LLM_MODEL", "a/talker:free")
    monkeypatch.setenv("CARSTAT_LLM_FALLBACK_MODELS", "b/json:free")
    client = llm_mod.ClaudeLLM()
    asked: list[str] = []

    async def create(**kw: Any) -> Any:
        asked.append(kw["model"])
        text = "I think the best page is /used/" if kw["model"] == "a/talker:free" else '{"urls": ["/used/"]}'
        usage = SimpleNamespace(input_tokens=1, output_tokens=1)
        return SimpleNamespace(model=kw["model"], content=[SimpleNamespace(text=text)], usage=usage)

    monkeypatch.setattr(client.client.messages, "create", create)
    picked, _, _ = await client.pick_listing("links", "example-cars.test", "fiat panda")
    assert picked.urls == ["/used/"] and asked == ["a/talker:free", "a/talker:free", "b/json:free"]
