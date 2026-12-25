"""Setting up a new site: the model is scripted here; what matters is what the code accepts and refuses."""

import asyncio
import json
import re
import time
from typing import ClassVar
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from carstat.config import Settings
from carstat.core.models import AdapterResult, FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router
from carstat.core.router.profiles import SiteProfile
from carstat.discovery import site_search
from carstat.discovery.query import parse
from carstat.recipes import ai as ai_module
from carstat.recipes import load, onboard, replay
from carstat.recipes.ai import AIError, MessagesAI, make_ai
from carstat.recipes.learn import learn
from carstat.recipes.model import Name, SiteRecipe, UnknownModel, build_url, dig, misfit, norm, read_page, resolve
from carstat.recipes.names import _models
from carstat.recipes.observe import describe, grep

QUERIES = ["Skoda Octavia from 2018 to 2022", "VW Golf from 2018 to 2022", "Land Rover Defender from 2018 to 2022"]
STOCK = {("skoda", "octavia"): "Škoda Octavia", ("volkswagen", "golf"): "Volkswagen Golf"}
STOCK[("land-rover", "defender")] = "Land Rover Defender"


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr("carstat.recipes.run.PAGE_PAUSE_S", 0)
    monkeypatch.setattr(ai_module, "WAITS_S", (0, 0))


class Shop:
    """cars.example: /cars/<make>/<model>?from=&to=&max=&p=, entries only as HTML; an unknown name is a 404."""

    route = Route.HTTP

    def __init__(self, ids=False, moves=False):
        self.log, self.ids, self.moves = [], ids, moves

    def skip_reason(self, req, profile):
        return None if req.url else "no url"

    def cards(self, name, q):
        lo, hi, cap = (int(q.get(k, [d])[0]) for k, d in (("from", 0), ("to", 9999), ("max", 10**9)))
        cars = [(i, 2010 + i % 15, 5000 + 100 * i) for i in range(300)]
        cars = [c for c in cars if lo <= c[1] <= hi and c[2] <= cap]
        at = (int(q.get("p", ["1"])[0]) - 1) * 20
        cards = "".join(
            f'<article class="card big"><a href="/ad/{name[:3]}{i}"><h3>{name} 1.5</h3></a>'
            f'<span class="y">{y}</span><span class="km">12 000 km</span><b class="price">{p:,} €</b></article>'
            for i, y, p in cars[at : at + 20]
        )
        return f'<h1 class="count">{len(cars):,} {name} for sale</h1>{cards}<a href="?p=2">2</a>'

    async def run(self, req, profile):
        self.log.append(req.url)
        final = req.url
        parts = urlsplit(req.url)
        q = parse_qs(parts.query)
        path = tuple(p for p in parts.path.split("/") if p)
        if not path:
            body = '<h1>Cars</h1><a href="/cars/skoda/octavia">Skoda Octavia</a><script src="/app.js"></script>'
        elif path[0] == "ad":
            name = {"Š": "Škoda Octavia", "V": "Volkswagen Golf", "L": "Land Rover Defender"}[unquote(path[1])[0]]
            body = f"<h1>{name} 1.5</h1>"
        elif path == ("found", "17"):
            body = self.cards(*self.kept[0], {**self.kept[1], "p": q.get("p", ["1"])})
        elif self.ids and path == ("names",):
            made = q.get("make", [""])[0]
            opts = [("7", "Octavia (300)")] if made == "93" else [("93", "Škoda"), ("5", "Volkswagen")]
            kind = "model" if made else "make"
            body = f'<select name="{kind}">' + "".join(f'<option value="{v}">{t}</option>' for v, t in opts)
        elif self.ids and q.get("make") == ["93"] and q.get("model") == ["7"]:
            body = self.cards("Škoda Octavia", q)
        elif path[1:] in STOCK and self.moves and "from" in q:  # every search is kept under one address
            self.kept = ((STOCK[path[1:]],), q)
            body, final = self.cards(STOCK[path[1:]], {**q, "p": ["1"]}), "https://www.cars.example/found/17"
        elif path[1:] in STOCK:
            body = self.cards(STOCK[path[1:]], q)
        else:
            return AdapterResult(outcome=Outcome.EMPTY, status_code=404, final_url=req.url, raw=b"gone")
        body = f"<html><body>{body}</body></html>"
        return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=final, raw=body.encode())


GOOD = {
    "route": "http",
    "url": "https://cars.example/cars/{make}/{model}",
    "slug": "-",
    "ranges": {"year_min": "from", "year_max": "to", "price_max": "max"},
    "paging": {"param": "p", "size": 20},
    "source": {"kind": "html"},
    "items": "article.card",
    "total": "h1.count",
    "fields": {"title": "h3", "url": "a@href", "year": ".y", "price": ".price"},
}


class Script:
    """A model that says the given lines and keeps what it was told."""

    def __init__(self, *steps):
        self.steps, self.told = list(steps), []

    async def ask(self, system, messages):
        self.told.append(messages[-1]["content"])
        step = self.steps.pop(0)
        return step if isinstance(step, str) else json.dumps(step)


async def setup(tmp_path, *steps, shop=None, queries=QUERIES, code="x.minYear='from'", **kw):
    shop, model = shop or Shop(), Script(*steps)

    async def script(url):
        return code

    router = Router([shop], MemoryProfileStore())
    got = await learn(router, model, "cars.example", queries, tmp_path, scripts=script, **kw)
    return got, model, shop, router


def submit(**change):
    return {"action": "submit", "recipe": {**GOOD, **change}}


async def test_a_site_is_set_up_and_then_searched_without_the_model(tmp_path):
    got, model, shop, router = await setup(
        tmp_path,
        {"action": "open", "url": "/cars/skoda/octavia"},
        "Let me look.\n```json\n" + json.dumps({"action": "grep", "words": "minyear"}) + "\n```",
        submit(),
    )
    assert got.recipe is not None, got.why
    assert "HTML entries 'article.card.big' (20)" in model.told[1] and "h1.count: 300" in model.told[1]
    assert "minYear='from'" in model.told[2]
    assert len(shop.log) == len(set(shop.log))  # no page is asked for twice during a setup
    recipe = load("cars.example", tmp_path)
    q = "Skoda Octavia from 2012 to 2014"
    res, _ = await replay(router, recipe, FetchRequest(site="cars.example", query=q), parse(q))
    assert res.status == JobStatus.DONE and len(res.data["items"]) == 60
    assert not model.steps and len(model.told) == 3


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"ranges": {"year_min": "yearFrom", "year_max": "yearTo"}}, "year is"),  # ignored by the site
        ({"paging": {"param": "page", "size": 20}}, "pages repeat"),
        ({"ranges": {**GOOD["ranges"], "price_max": "priceTo"}}, "price is"),
        ({"total": "h1.nothing"}, "no longer shows its total"),
        ({"items": "article["}, "not a CSS selector"),
        ({"fields": {"title": "h3", "url": "a@href"}}, "fields needs year"),
        ({"url": "https://evil.example/{make}/{model}"}, "is not on cars.example"),
        ({"url": "https://cars.example/cars/{make}"}, "needs both"),
        ({"slug": None}, "exactly one of"),
        ({"route": "stealth"}, 'route is "http" or "browser"'),
        ({"surprise": 1}, "not valid"),
        ({"fields": {**GOOD["fields"], "url": ".price"}}, "does not open the page of"),
    ],
)
async def test_a_wrong_recipe_is_refused_with_the_reason_and_can_be_fixed(tmp_path, change, says):
    got, model, _shop, _router = await setup(tmp_path, submit(**change), submit())
    assert says in model.told[1]
    assert got.recipe is not None and got.path == tmp_path / "recipes" / "cars.example.json"


async def test_a_site_that_moves_a_search_to_its_own_address_is_paged_there(tmp_path):
    got, _model, _shop, _router = await setup(tmp_path, submit(), shop=Shop(moves=True), queries=QUERIES[:1])
    assert got.recipe is not None, got.steps
    assert got.recipe.paging.landed


async def test_a_site_without_a_count_is_read_until_its_pages_end(tmp_path):
    recipe = {k: v for k, v in GOOD.items() if k != "total"}
    got, _model, _shop, router = await setup(tmp_path, {"action": "submit", "recipe": recipe})
    assert got.recipe is not None, got.steps
    q = "Skoda Octavia from 2012 to 2014"
    res, _ = await replay(router, got.recipe, FetchRequest(site="cars.example", query=q), parse(q))
    assert len(res.data["items"]) == 60 and res.meta["pages_complete"] and res.meta["total"] is None
    assert res.meta["completeness"] == "unconfirmed"
    for wrong, says in (({"param": "page", "size": 20}, "pages repeat"),):
        _got, model, *_ = await setup(
            tmp_path, {"action": "submit", "recipe": {**recipe, "paging": wrong}}, {"action": "give_up"}
        )
        assert says in model.told[1]
    ignored = {**recipe, "ranges": {"year_min": "a", "year_max": "b"}}
    _got, model, *_ = await setup(tmp_path, {"action": "submit", "recipe": ignored}, {"action": "give_up"})
    assert "year is" in model.told[1]


def test_a_count_may_sit_in_a_text_of_json_or_in_a_heading():
    state = json.dumps({"search": {"totalCount": 731, "padding": "x" * 40}})
    page = f"""<h1>1 204 cars</h1><script id="s">{json.dumps({"q": {"1": {"data": state}}})}</script>
    <script id="l">{json.dumps({"e": [{"t": "Ford Focus", "u": "/1", "y": 2018}]})}</script>"""
    base = {**GOOD, "domain": "cars.example", "version": 1, "source": {"kind": "script", "name": "l"}, "items": "e"}
    base["fields"] = {"title": "t", "url": "u", "year": "y"}
    for total, source, n in (
        ("q.1.data.search.totalCount", {"kind": "script", "name": "s"}, 731),
        ("h1", {"kind": "html"}, 1204),
    ):
        recipe = SiteRecipe.model_validate({**base, "total": total, "total_source": source})
        assert read_page(recipe, page.encode())[1] == n


def test_links_are_clean_addresses():
    source = {"kind": "json"}
    fields = {"title": "t", "url": "text https://cars.example/{id}/{t}", "year": "y"}
    recipe = SiteRecipe.model_validate(
        {**GOOD, "domain": "cars.example", "version": 1, "source": source, "items": "e", "total": "n", "fields": fields}
    )
    body = json.dumps({"n": 1, "e": [{"t": "Ford Focus", "id": 7, "y": 2018}]}).encode()
    assert read_page(recipe, body)[0][0]["url"] == "https://cars.example/7/Ford%20Focus"


async def test_nothing_is_saved_when_no_recipe_passes(tmp_path):
    bad = submit(paging={"param": "page", "size": 20})
    got, _model, _shop, _router = await setup(tmp_path, bad, "no idea", bad, max_steps=3)
    assert got.recipe is None and "3 steps" in got.why
    got, _model, _shop, _router = await setup(tmp_path, {"action": "give_up", "why": "login needed"})
    assert got.recipe is None and "login needed" in got.why
    assert load("cars.example", tmp_path) is None


async def test_every_address_tried_is_explained_and_a_repeat_costs_the_site_nothing(tmp_path):
    bad = submit(fields={**GOOD["fields"], "year": ".km"})
    stop = {"action": "give_up", "why": "-"}
    _got, model, shop, _router = await setup(tmp_path, bad, bad, stop, queries=["Volkswagen Golf from 2018 to 2022"])
    assert "volkswagen/golf?from=2018&to=2022: 20 of 20 entries don't fit, the first: year is None" in model.told[1]
    assert "vw/golf" in model.told[1] and "With your recipe that page reads as 20 entries" in model.told[1]
    assert "already submitted" in model.told[2] and len(shop.log) == len(set(shop.log))


async def test_the_model_cannot_leave_the_site(tmp_path):
    _got, model, shop, _router = await setup(
        tmp_path,
        {"action": "open", "url": "https://cars.example.evil.com/x"},
        {"action": "open", "url": "file:///etc/passwd"},
        {"action": "give_up", "why": "-"},
    )
    assert all("is not on cars.example" in t for t in model.told[1:])
    assert {urlsplit(u).hostname for u in shop.log} == {"www.cars.example"}


async def test_a_refused_site_never_reaches_the_model(tmp_path):
    class Wall(Shop):
        async def run(self, req, profile):
            return AdapterResult(outcome=Outcome.BLOCKED, detail="challenge", status_code=403, raw=b"no")

    got, model, _shop, _router = await setup(tmp_path, shop=Wall())
    assert got.recipe is None and "challenge" in got.why and model.told == []


async def test_models_are_read_when_a_make_is_first_asked(tmp_path):
    names = {
        "url": "https://cars.example/names",
        "source": {"kind": "html"},
        "items": "select[name=make] option",
        "label": "",
        "id": "@value",
        "model_url": "https://cars.example/names?make={make}",
        "models": "select[name=model] option",
    }
    step = submit(slug=None, names_from=names, url="https://cars.example/s?make={make}&model={model}")
    got, _model, shop, router = await setup(tmp_path, step, shop=Shop(ids=True), queries=QUERIES[:1])
    assert got.recipe is not None, got.why
    recipe = load("cars.example", tmp_path)
    assert set(recipe.names) == {"Škoda", "Volkswagen"} and set(recipe.names["Škoda"].children) == {"Octavia"}
    shop.log.clear()
    req = FetchRequest(site="cars.example", query="Skoda Fabia", max_pages=1)
    res, _ = await replay(router, recipe, req, parse("Skoda Fabia"))
    assert res.status == JobStatus.NEEDS_HUMAN and shop.log == []  # known names only, no request spent
    res, _ = await replay(router, recipe, req, parse("Skoda"))
    assert res.status == JobStatus.NEEDS_HUMAN and "needs a model" in res.meta["site_search"]


def test_words_become_slugs_in_the_ways_a_site_may_write_them():
    recipe = SiteRecipe.model_validate({**GOOD, "domain": "cars.example", "version": 1})
    tries = [(s["make"], s["model"]) for s, _ in resolve(recipe, parse("Land Rover Defender"))]
    assert tries[0] == ("land-rover", "defender")
    assert {s["make"] for s, _ in resolve(recipe, parse("VW Golf"))} == {"vw", "volkswagen"}
    tries = [(s["make"], s["model"]) for s, _ in resolve(recipe, parse("Tesla Model 3"))]
    assert tries[0] == ("tesla", "model-3")
    assert resolve(recipe, parse("Tesla Model S from 2018 to 2020"))[0][0]["model"] == "model-s"


def test_the_page_summary_shows_data_names_and_parameters():
    rows = [{"id": i, "title": f"SEAT León {i}", "year": 2020, "price": 9000 + i, "url": f"/x{i}"} for i in range(30)]
    makes = [{"id": i, "label": n, "models": [{"id": 410, "label": "León"}]} for i, n in enumerate("abcdefgh")]
    makes.append({"id": 39, "label": "SEAT", "models": [{"id": 410, "label": "León"}]})
    data = {"list": {"0-100": {"items": rows, "totalResults": 1359}}, "makes": makes}
    page = f"""<title>1.359 cars</title><script>window.__DATA__ = JSON.parse({json.dumps(json.dumps(data))});</script>
    <a href="/s?MakeIds=39&MinYear=2019&pg=2">2</a><form action="/s"><input name="MaxPrice"></form>"""
    text = describe(page.encode(), "https://cars.example/s", ["seat", "leon"])
    for part in (
        "DATA assigned 'window.__DATA__'",
        "entries at 'list.*.items' (30)",
        "'list.*.totalResults' = 1359",
        "names at 'makes' (9)",
        '"id": 39',
        "MinYear",
        "input MaxPrice",
    ):
        assert part in text
    assert grep(["a.maxPrice(b)", "x"], "maxprice|(a+)+$") == ["a.maxPrice(b)"]  # plain words, not a pattern


def test_sections_are_shown_when_links_name_only_one_of_the_words():
    links = "".join(f'<a href="/sport/golf/{i}">Golf {i}</a>' for i in range(8)) + '<a href="/mobility">Cars</a>'
    text = describe(f"<html><body>{links}</body></html>".encode(), "https://cars.example/", ["volkswagen", "golf"])
    assert "Cars -> https://cars.example/mobility" in text


def client(answers, **kw):
    seen = []

    def handler(request):
        seen.append(request)
        status, text = answers.pop(0)
        return httpx.Response(status, json={"content": [{"type": "text", "text": text}], "model": "m"})

    base = {"llm_api_key": "k", "llm_base_url": "https://openrouter.ai/api", "llm_model": "a:free"}
    s = Settings(_env_file=None, **{**base, "llm_fallback_models": "b:free, paid", "llm_free_only": True, **kw})
    return MessagesAI(s, httpx.MockTransport(handler)), seen


async def test_the_client_moves_to_the_next_free_model_when_one_is_limited():
    ai, seen = client([(429, ""), (200, "hi"), (200, "again")])
    assert ai.models == ["a:free", "b:free"]
    assert await ai.ask("s", [{"role": "user", "content": "x"}]) == "hi"
    await ai.ask("s", [{"role": "user", "content": "x"}])
    assert [json.loads(r.content)["model"] for r in seen] == ["a:free", "b:free", "b:free"]
    assert seen[0].headers["authorization"] == "Bearer k" and "x-api-key" not in seen[0].headers


async def test_the_client_says_why_there_is_no_answer():
    with pytest.raises(AIError, match="CARSTAT_LLM_API_KEY"):
        client([], llm_api_key=None)
    with pytest.raises(AIError, match="free"):
        client([], llm_model="paid", llm_fallback_models=[])
    ai, _ = client([(401, "")])
    with pytest.raises(AIError, match="401"):
        await ai.ask("s", [])
    ai, _ = client([(429, "")] * 4)
    with pytest.raises(AIError, match=r"a:free HTTP 429; b:free HTTP 429"):
        await ai.ask("s", [])


async def test_the_client_stops_at_the_daily_limit():
    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "Rate limit exceeded: free-models-per-day."}})

    calls = []
    s = Settings(_env_file=None, llm_api_key="k", llm_model="a:free", llm_fallback_models=["b:free"])
    with pytest.raises(AIError, match="daily allowance"):
        await MessagesAI(s, httpx.MockTransport(handler)).ask("s", [])
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("answer", "code", "says"),
    [
        ({"result": "hello", "usage": {"input_tokens": 5, "output_tokens": 2}}, 0, None),
        ({"result": "usage limit reached", "is_error": True}, 1, "usage limit reached"),
        ("Not JSON", 1, "failed"),
    ],
)
async def test_claude_code_answers_with_the_owners_sign_in(tmp_path, monkeypatch, answer, code, says):
    text = answer if isinstance(answer, str) else json.dumps(answer)
    fake = tmp_path / "claude"
    log = tmp_path / "log"
    fake.write_text(
        f'#!/bin/sh\n(echo "key=$ANTHROPIC_API_KEY"; echo "$@"; cat) > {log}\necho \'{text}\'\nexit {code}\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    ai = make_ai(Settings(_env_file=None, llm_provider="claude-code"))
    ask = ai.ask("rules", [{"role": "user", "content": "page text"}])
    if says:
        with pytest.raises(AIError, match=says):
            await ask
        return
    assert await ask == "hello" and ai.usage.calls == 1
    seen = log.read_text()
    assert seen.startswith("key=\n") and "page text" in seen and "--safe-mode --tools  --no-session" in seen


async def test_a_link_that_opens_the_general_list_is_replaced_by_the_pages_own(tmp_path):
    """Seen live: /ad/<id> shows all cars (its menu names every make); the page links to /ad/<id>/<name>."""

    class Data(Shop):
        async def run(self, req, profile):
            parts = [p for p in urlsplit(req.url).path.split("/") if p]
            if parts[:1] == ["ad"]:
                name = "Skoda Octavia 1.5" if len(parts) == 3 else "All cars"
                body = f"<title>{name}</title><h1>{name}</h1><nav>Skoda Octavia</nav>".encode()
                return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=req.url, raw=body)
            res = await super().run(req, profile)
            if parts[:1] == ["cars"]:
                ids = re.findall(rb"/ad/\D+(\d+)", res.raw)
                years = re.findall(rb'class="y">(\d+)', res.raw)
                cars = zip(ids, years, strict=True)
                rows = [{"id": f"77{int(i):03}", "t": "Skoda Octavia 1.5", "y": int(y)} for i, y in cars]
                total = int(re.search(rb'"count">([\d,]+)', res.raw)[1].replace(b",", b""))
                links = "".join(f'<a class="c" href="/ad/{r["id"]}/skoda#x">x</a>' for r in rows)
                res.raw = (
                    f'<a href="/">x</a>{links}<script id="d">{json.dumps({"e": rows, "n": total})}</script>'.encode()
                )
            return res

    recipe = {
        **GOOD,
        "ranges": {"year_min": "from", "year_max": "to"},
        "source": {"kind": "script", "name": "d"},
        "items": "e",
        "total": "n",
        "fields": {"title": "t", "url": "/ad/{id}", "year": "y"},
    }
    got, _model, *_ = await setup(tmp_path, {"action": "submit", "recipe": recipe}, shop=Data(), queries=QUERIES[:1])
    assert got.recipe is not None, got.steps
    assert got.recipe.fields["url"] == "link:id"


def test_a_property_is_found_by_its_name_in_a_list():
    def car(i, *params):
        return {"node": {"title": f"VW Golf {i}", "url": f"/{i}", "parameters": list(params)}}

    year, fuel = {"key": "first_year", "displayValue": "2018"}, {"key": "fuel", "displayValue": "Diesel"}
    rows = [car(i, *((year, fuel) if i % 2 else (fuel, year))) for i in range(6)]
    page = f'<script id="d">{json.dumps({"e": rows, "n": 6})}</script>'.encode()
    path = "node.parameters.[key=first_year].displayValue"
    assert f"{path} = 2018" in describe(page, "https://cars.example/", ["vw", "golf"])
    fields = {"title": "node.title", "url": "node.url", "year": path}
    change = {"source": {"kind": "script", "name": "d"}, "items": "e", "total": "n", "fields": fields}
    recipe = SiteRecipe.model_validate({**GOOD, "domain": "cars.example", "version": 1, **change})
    assert {i["year"] for i in read_page(recipe, page)[0]} == {2018}


def test_the_count_may_be_in_data_when_the_entries_are_html():
    page = b'<article class="card"><a href="/1"><h3>A</h3></a></article><script id="d">{"n": 117}</script>'
    count = {"total": "n", "total_source": {"kind": "script", "name": "d"}}
    recipe = SiteRecipe.model_validate({**GOOD, "domain": "cars.example", "version": 1, **count})
    assert read_page(recipe, page)[1] == 117


async def test_a_nearly_right_recipe_is_told_what_to_keep(tmp_path):
    bad = submit(fields={**GOOD["fields"], "year": ".nothing"})
    _got, model, *_ = await setup(tmp_path, bad, {"action": "give_up"}, queries=QUERIES[:1])
    assert "Change only fields.year" in model.told[1]


def test_a_makes_models_are_found_in_a_list_of_filters():
    """The shape seen live: one flat list of filters, the model filter repeated for every make."""
    makes = {"filterId": "make", "conditions": [], "values": [{"values": []}]}
    names = ["Audi", "BMW", "Skoda", "Volkswagen", "Seat", "Fiat", "Ford", "Opel"]
    makes["values"][0]["values"] = [{"id": n.lower(), "name": n, "counter": 5} for n in names]

    def models(make, *known):
        values = [{"id": norm(k).replace(" ", "-"), "name": k, "counter": 1} for k in known]
        return {
            "filterId": "model",
            "conditions": [{"filterId": "make", "value": make}],
            "values": [{"name": None, "values": values}],
        }

    states = [models(n.lower(), "One", "Two") for n in names if n not in ("BMW", "Volkswagen")]
    states += [makes, models("bmw", "Série 3", "Série X"), models("volkswagen", "Golf", "Polo"), {"filterId": "year"}]
    page = f'<script id="d">{json.dumps({"q": {"-12": {"states": states}}})}</script>'.encode()
    text = describe(page, "https://cars.example/", ["bmw", "x5"])
    makes_at = "q.*.states.[filterId=make].values.0.values"
    assert "'name'" not in text and "names that belong to 'bmw'" in text and "Série X" in text
    models_at = re.search(r"belong to 'bmw' at '([^']+)'", text)[1]
    found_makes = re.search(r"names at '([^']+)'", text)[1]
    data = {"q": {"-12": {"states": states}}}
    assert dig(data, found_makes) == dig(data, makes_at)
    assert [m["name"] for m in dig(data, models_at.replace("bmw", "volkswagen"))] == ["Golf", "Polo"]
    assert "filterId=model" in models_at  # not only the make: another filter may depend on the make too


async def test_names_from_one_page_with_a_path_per_make(tmp_path):
    rows = [{"f": "make", "v": [{"id": "skoda", "name": "Skoda"}, {"id": "volkswagen", "name": "Volkswagen"}]}]
    rows += [{"f": "model", "of": "skoda", "v": [{"id": "octavia", "name": "Octavia"}]}]
    rows += [{"f": "model", "of": "volkswagen", "v": [{"id": "golf", "name": "Golf"}]}]

    class Listed(Shop):
        async def run(self, req, profile):
            if urlsplit(req.url).path == "/names":
                raw = f'<html><script id="d">{json.dumps(rows)}</script></html>'.encode()
                return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=req.url, raw=raw)
            return await super().run(req, profile)

    names = {
        "url": "https://cars.example/names",
        "source": {"kind": "script", "name": "d"},
        "items": "[f=make].v",
        "label": "name",
        "models": "[f=model&of={make}].v",
    }
    queries = [*QUERIES[:2], "Skoda Fabia from 2018 to 2022"]
    loose = submit(slug=None, names_from={**names, "models": "[of={make}].v"})  # seen live: an engine list came first
    rows.insert(0, {"f": "engine", "of": "volkswagen", "v": [{"id": "tdi", "name": "TDI"}]})
    good = submit(slug=None, names_from=names)
    got, model, *_ = await setup(tmp_path, loose, good, shop=Listed(), queries=queries)
    assert "fits 2 different lists for 'Volkswagen'" in model.told[1]
    assert got.recipe is not None, got.steps
    assert len(got.refused) == 1 and "fabia" in got.refused[0]  # the site's list has no Fabia: said, not guessed


async def test_no_results_are_believed_only_for_a_name_the_site_knows(tmp_path):
    class Empty(Shop):
        async def run(self, req, profile):
            if "/lada/" in req.url:
                raw = b'<html><h1 class="count">0 for sale</h1></html>'
                return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=req.url, raw=raw)
            return await super().run(req, profile)

    recipe = SiteRecipe.model_validate({**GOOD, "domain": "cars.example", "version": 1})
    router = Router([Empty()], MemoryProfileStore())
    for query, status in (
        ("Lada Niva from 2018 to 2022", JobStatus.NEEDS_HUMAN),
        ("Skoda Octavia from 1990 to 1992", JobStatus.NO_DATA),
    ):
        res, _ = await replay(router, recipe, FetchRequest(site="cars.example", query=query), parse(query))
        assert res.status == status, res.meta


async def test_a_title_without_the_make_is_accepted_only_after_a_search_by_the_sites_own_names(tmp_path):
    class Sellers(Shop):
        """Every tenth seller writes no make or model; `lie` puts another car there."""

        lie = b"Lovely car, one owner"
        every = 10

        async def run(self, req, profile):
            res = await super().run(req, profile)
            parts = re.split(rb"(<h3>[^<]*</h3>)", res.raw)
            for i in range(1, len(parts), 2 * self.every):
                parts[i] = b"<h3>" + self.lie + b"</h3>"
            res.raw = b"".join(parts)
            return res

    names = {
        "Skoda": {"slots": {"make": "skoda"}, "expect": {"make": "Skoda"}},
        "Ford": {"slots": {"make": "ford"}, "expect": {"make": "Ford"}},
    }
    octavia = {"Octavia": {"slots": {"model": "octavia"}, "expect": {"model": "Octavia"}}}
    names["Skoda"]["children"] = octavia
    base = {**GOOD, "domain": "cars.example", "version": 1}
    listed = SiteRecipe.model_validate({**base, "slug": None, "names": names})
    q = "Skoda Octavia from 2018 to 2022"

    async def status(recipe, **kw):
        shop = Sellers()
        vars(shop).update(kw)
        router = Router([shop], MemoryProfileStore())
        return (await replay(router, recipe, FetchRequest(site="cars.example", query=q), parse(q)))[0]

    res = await status(listed)
    assert res.status == JobStatus.DONE, res.meta
    assert sum("from_search" in i for i in res.data["items"]) == res.meta["total"] // 10
    assert (await status(listed, lie=b"Ford Focus")).status == JobStatus.NEEDS_REVIEW
    assert (await status(listed, every=1)).status == JobStatus.NEEDS_REVIEW
    assert (await status(SiteRecipe.model_validate(base))).status == JobStatus.NEEDS_REVIEW  # words, not its names


async def test_makes_and_models_may_come_from_different_kinds_of_page(tmp_path):
    class Api(Shop):
        async def run(self, req, profile):
            path = urlsplit(req.url).path
            if path == "/names":
                raw = b'<html><script id="d">{"m": [{"id": "skoda", "name": "Skoda"}]}</script></html>'
            elif path == "/api/skoda":
                known = ["Citigo", "Enyaq", "Fabia", "Felicia", "Kamiq", "Karoq", "Kodiaq", "Octavia", "Superb"]
                raw = json.dumps({"all": [{"id": n.lower(), "name": n} for n in known]}).encode()
            else:
                return await super().run(req, profile)
            return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=req.url, raw=raw)

    names = {
        "url": "https://cars.example/names",
        "source": {"kind": "script", "name": "d"},
        "items": "m",
        "label": "name",
        "model_url": "https://cars.example/api/{make}",
        "model_source": {"kind": "json"},
    }
    wrong = submit(slug=None, names_from={**names, "models": "every"})
    right = submit(slug=None, names_from={**names, "models": "all"})
    got, model, *_ = await setup(tmp_path, wrong, right, shop=Api(), queries=QUERIES[:1])
    assert "makes are right" in model.told[1] and "names at 'all'" in model.told[1]
    assert got.recipe is not None, got.steps


def test_everyday_names_find_the_sites_own():
    states = {
        "BMW": ["Série 3", "Série X"],
        "Mercedes-Benz": ["Classe C", "Classe GLE", "Classe CL", "Classe CLA"],
        "Porsche": ["911 (Todos)", "912", "Cayenne", "Cayenne Coupé"],
    }
    recipe = SiteRecipe.model_validate({**GOOD, "domain": "cars.example", "version": 1, "slug": None})
    at = {"url": "https://cars.example", "source": {"kind": "json"}, "items": "x"}
    recipe = SiteRecipe.model_validate({**recipe.model_dump(exclude_none=True), "names_from": at})
    names = {}
    for make, known in states.items():
        kids = _models(recipe, [{"label": n, "id": norm(n)} for n in known])
        names[make] = Name(slots={"make": make}, expect={"make": make}, children=kids)
    recipe = recipe.model_copy(update={"names": names})
    for asked, model in (
        ("BMW 3 Series", "serie 3"),
        ("BMW 3er", "serie 3"),
        ("Mercedes C-Class", "classe c"),
        ("Mercedes-Benz GLE", "classe gle"),
        ("Mercedes CLA", "classe cla"),
        ("Porsche 911", "911 todos"),
        ("Porsche Cayenne Coupe", "cayenne coupe"),
        ("BMW Série X", "serie x"),
    ):
        assert resolve(recipe, parse(asked))[0][0]["model"] == model, asked
    for asked in ("BMW X5", "BMW 320d", "Mercedes C"):
        with pytest.raises(UnknownModel):
            resolve(recipe, parse(asked))


async def test_a_price_goes_to_the_site_as_a_round_number_and_is_exact_in_the_result(tmp_path):
    shop, recipe = Shop(), SiteRecipe.model_validate({**GOOD, "domain": "cars.example", "version": 1})
    q = "Skoda Octavia under 16995"
    res, _ = await replay(
        Router([shop], MemoryProfileStore()), recipe, FetchRequest(site="cars.example", query=q), parse(q)
    )
    assert "max=17000" in shop.log[0] and res.status == JobStatus.DONE
    assert max(i["price"] for i in res.data["items"]) == 16900 and "1 left out" in res.meta["site_search"]


async def test_a_blocked_address_is_not_tried_in_other_ways(tmp_path):
    class Picky(Shop):
        async def run(self, req, profile):
            if "max=" in req.url:
                self.log.append(req.url)
                return AdapterResult(outcome=Outcome.BLOCKED, detail="403", status_code=403, raw=b"no")
            return await super().run(req, profile)

    def look(query, **kw):
        return {"action": "open", "url": f"/cars/skoda/octavia?{query}", **kw}

    steps = [look("max=1&p=1"), look("p=1&max=1"), look("max=1&p=1", route="browser"), look("max=2"), look("max=3")]
    got, model, shop, _ = await setup(tmp_path, *steps, shop=Picky())
    assert sum("max=" in u for u in shop.log) == 3
    assert "blocked 3 addresses" in got.why and "leave it" in model.told[1]


def test_models_inside_a_group_are_searched_with_it():
    at = {
        "url": "https://cars.example",
        "source": {"kind": "json"},
        "items": "x",
        "models": "models",
        "parts": "parts.[of={make}/{model}].v",
    }
    raw = {**GOOD, "domain": "cars.example", "version": 1, "slug": None, "names_from": at}
    raw["url"] = "https://cars.example/{make}?m={model}&g={group}"
    recipe = SiteRecipe.model_validate(raw)

    def rows(*names):
        return [{"label": n, "id": norm(n).replace(" ", "-")} for n in names]

    data = {
        "parts": [
            {"of": "b/serie-x", "v": rows("X5", "X5 M", "Twin")},
            {"of": "b/serie-3", "v": rows("318", "M3", "Twin")},
        ]
    }
    kids = _models(recipe, rows("Série X", "Série 3", "Isetta"), data, "b")
    recipe = recipe.model_copy(
        update={"names": {"BMW": Name(slots={"make": "b"}, expect={"make": "BMW"}, children=kids)}}
    )
    for asked, query, expect in (
        ("BMW X5", "m=x5&g=serie-x", {"model": "X5"}),
        ("BMW X5 M", "m=x5-m&g=serie-x", {"model": "X5 M"}),
        ("BMW 3 Series", "m=serie-3&g=", {"group": "Série 3"}),
        ("BMW Isetta", "m=isetta&g=", {"model": "Isetta"}),
    ):
        slots, says = resolve(recipe, parse(asked))[0]
        assert build_url(recipe, slots, parse(asked)).endswith("?" + query), asked
        assert says == {"make": "BMW", **expect}
    with pytest.raises(UnknownModel):  # in two groups: one of them would miss entries
        resolve(recipe, parse("BMW Twin"))


def test_a_number_in_brackets_is_part_of_a_name_in_data():
    raw = {**GOOD, "domain": "cars.example", "version": 1, "slug": None}
    raw["names_from"] = {"url": "https://cars.example", "source": {"kind": "json"}, "items": "x"}
    rows = [{"label": n, "id": norm(n)} for n in ("911 (964)", "911 (992)", "W123 (1976-1986)", "Fabia (120)")]
    assert list(_models(SiteRecipe.model_validate(raw), rows)) == ["911 (964)", "911 (992)", "W123", "Fabia"]


class HalfData(Shop):
    """The page's data has everything but the year, which only the page itself shows."""

    def cards(self, name, q):
        page = super().cards(name, q)
        rows = re.findall(r'href="([^"]+)"><h3>([^<]+).*?price">([\d,]+)', page)
        total = int(re.search(r'count">([\d,]+)', page).group(1).replace(",", ""))
        data = {"n": total, "cars": [{"t": t, "u": u, "p": int(p.replace(",", ""))} for u, t, p in rows]}
        return f'{page}<script id="d" type="application/json">{json.dumps(data)}</script>'


async def test_a_field_missing_from_the_data_is_read_from_the_page(tmp_path):
    data = {"source": {"kind": "script", "name": "d"}, "items": "cars", "total": "n"}
    fields = {"title": "t", "url": "u", "price": "p", "year": "modelYear|year"}
    fixed = submit(total="n", total_source={"kind": "script", "name": "d"})
    got, model, *_ = await setup(tmp_path, submit(**data, fields=fields), fixed, shop=HalfData())
    told = model.told[1]
    assert "Change only fields.year" in told and "HTML 'article.card.big' (20 on the page)" in told
    assert re.search(r"span\.y: 20\d\d", told)
    assert got.recipe is not None, got.steps


class Town(Shop):
    """A shop with every model of the standard searches."""

    stock: ClassVar = {
        ("ford", "focus"): "Ford Focus",
        ("audi", "a4"): "Audi A4",
        ("toyota", "corolla"): "Toyota Corolla",
        ("alfa-romeo", "giulietta"): "Alfa Romeo Giulietta",
        ("bmw", "3-series"): "BMW 3 Series",
        ("bmw", "x5"): "BMW X5",
    }

    async def run(self, req, profile):
        parts = urlsplit(req.url)
        path = tuple(p for p in unquote(parts.path).split("/") if p)
        body = None
        if path[1:] in self.stock:
            name = self.stock[path[1:]]
            body = self.cards(name, parse_qs(parts.query)).replace("/ad/", f"/car/{'-'.join(path[1:])}/")
        elif path[:1] == ("car",):
            body = f"<h1>{next(v for k, v in self.stock.items() if '-'.join(k) == path[1])} 1.5</h1>"
        if body is None:
            return await super().run(req, profile)
        self.log.append(req.url)
        raw = f"<html><body>{body}</body></html>".encode()
        return AdapterResult(outcome=Outcome.OK, status_code=200, final_url=req.url, raw=raw)


@pytest.fixture
def new_site(monkeypatch, tmp_path):
    """Search a site without a recipe; the model says the given lines."""
    monkeypatch.setenv("CARSTAT_HOME", str(tmp_path))

    def start(*steps, shop=None):
        model = Script(*steps)
        model.aclose = lambda: asyncio.sleep(0)
        monkeypatch.setattr("carstat.recipes.onboard.make_ai", lambda s: model)
        shop = shop or Town()
        return model, shop, Router([shop], MemoryProfileStore())

    return start


ASK = FetchRequest(site="cars.example", query="Skoda Octavia from 2012 to 2014", max_route=Route.BROWSER)


async def test_the_first_search_on_a_new_site_sets_it_up(new_site, tmp_path):
    model, _shop, router = new_site(submit())
    res, _ = await site_search.fetch(router, ASK)
    assert res.status == JobStatus.DONE and len(res.data["items"]) == 60, res.meta
    assert res.meta["recipe"] == "cars.example@1" and load("cars.example", tmp_path)
    again, _ = await site_search.fetch(router, ASK)  # no model left to ask
    assert again.meta["recipe"] == "cars.example@1" and not model.steps


async def test_a_light_worker_leaves_the_setup_to_the_browser_pool(new_site):
    model, _shop, router = new_site(submit())
    res, url = await site_search.fetch(router, ASK.model_copy(update={"pool_max": Route.HTTP}))
    assert (res.status, res.next_route, url) == (JobStatus.ESCALATE, Route.BROWSER, None) and model.steps


async def test_a_site_that_fails_the_proof_is_not_used_and_not_tried_again(new_site, tmp_path):
    class NoFocus(Town):
        def cards(self, name, q):
            return super().cards("Ford Fiesta" if name == "Ford Focus" else name, q)

    model, _shop, router = new_site(submit(), submit(), shop=NoFocus())
    res, _ = await site_search.fetch(router, ASK)
    assert "recipe" not in res.meta and load("cars.example", tmp_path) is None
    assert "Ford Focus" in onboard.last_failure(tmp_path, "cars.example").why
    await site_search.fetch(router, ASK)
    assert len(model.steps) == 1


async def test_only_known_kinds_and_open_sites_are_set_up(new_site, tmp_path):
    _model, _shop, router = new_site()
    s = Settings(home=tmp_path)
    assert onboard.wanted(s, "cars.example", parse("Skoda Octavia"))
    assert not onboard.wanted(s, "cars.example", parse("mini desk lamp"))
    assert not onboard.wanted(s, "sauto.cz", parse("Skoda Octavia"))  # has a recipe
    assert not onboard.wanted(Settings(home=tmp_path, onboarding=False), "cars.example", parse("Skoda Octavia"))
    await router.profiles.put(SiteProfile(domain="cars.example", confirmed_routes=["browse"]))
    await site_search.fetch(router, ASK)  # a person approved a way already: the model has no line to say
    assert onboard.last_failure(tmp_path, "cars.example") is None


async def test_a_model_that_cannot_answer_is_asked_again_sooner(new_site, tmp_path):
    model, _shop, router = new_site()

    async def limit(system, messages):
        raise AIError("limit reached")

    model.ask = limit
    await site_search.fetch(router, ASK)
    kept = json.loads((tmp_path / "onboarding" / "cars.example.json").read_text())
    assert "limit" in kept["why"] and kept["until"] - time.time() <= onboard.AI_RETRY_S


class Guarded(Town):
    """Every page is behind a bot check, or only those of one model."""

    def __init__(self, only=""):
        super().__init__()
        self.only = only

    async def run(self, req, profile):
        if self.only in req.url:
            self.log.append(req.url)
            return AdapterResult(outcome=Outcome.BLOCKED, status_code=403, final_url=req.url, detail="bot check")
        return await super().run(req, profile)


class Stealth(Town):
    route = Route.STEALTH


@pytest.mark.parametrize("only", ["", "volkswagen", "ford"])  # the front page, the setup, the proof
async def test_a_bot_check_ends_the_search_and_the_next_ones(new_site, tmp_path, only):
    guarded, stealth = Guarded(only), Stealth()
    give_up = {"action": "give_up", "why": "blocked"}
    new_site(submit(), give_up, shop=guarded)
    router = Router([guarded, stealth], MemoryProfileStore())
    ask = ASK.model_copy(update={"max_route": Route.STEALTH})
    for _ in range(2):  # the second search meets the remembered failure
        res, _url = await site_search.fetch(router, ask)
        assert res.status == JobStatus.NEEDS_HUMAN and "blocks automated access" in res.meta["site_search"]
    assert onboard.last_failure(tmp_path, "cars.example").blocked and stealth.log == []


async def test_a_set_up_site_that_starts_to_block_is_not_worked_around(tmp_path):
    await setup(tmp_path, submit())
    guarded, stealth = Guarded(), Stealth()
    router = Router([guarded, stealth], MemoryProfileStore())
    ask = ASK.model_copy(update={"max_route": Route.STEALTH})
    res, _ = await replay(router, load("cars.example", tmp_path), ask, parse(ASK.query))
    assert res.status != JobStatus.DONE and guarded.log and stealth.log == []


async def test_a_wrong_turn_gets_a_second_try_and_every_step_is_kept(new_site, tmp_path):
    lost = {"action": "give_up", "why": "lost"}
    model, _shop, router = new_site(lost, submit())
    res, _ = await site_search.fetch(router, ASK)
    assert res.meta["recipe"] and not model.steps
    (tmp_path / "recipes" / "cars.example.json").unlink()
    model.steps = [lost, lost]
    for _ in range(2):  # the answer says each time that it came the general way
        res, _ = await site_search.fetch(router, ASK)
        assert "recipe" not in res.meta and "is not set up" in str(res.meta["site_search"])
    kept = json.loads((tmp_path / "onboarding" / "cars.example.json").read_text())
    assert [x for x in kept["steps"] if x.startswith("try")] == ["try 1", "try 2"] and "lost" in str(kept["steps"])


def test_a_model_counts_for_its_group():
    f = parse("BMW 3 Series")
    for model, group, fits in (
        ("320 GT", "3 series", True),
        ("318d", "Série 3", True),
        ("M3", "3 series", True),
        ("X3", "3 series", False),
        ("530", "3 series", False),
        ("3000", "3 series", False),
        ("C 220", "c class", True),
        ("CLA 200", "c class", False),
        ("E 200", "c class", False),
        ("Golf", "polo", False),
    ):
        item = {"title": "a car, 300 hp", "url": "u", "model": model}
        assert (misfit(item, f, {"model": group}) is None) == fits, (model, group)
    assert misfit({"title": "BMW 530, 300 hp", "url": "u"}, f, {"model": "3 series"})  # a title says too little


async def test_a_site_without_a_group_name_still_goes_into_service(new_site):
    class NoGroups(Town):
        def cards(self, name, q):
            return super().cards("BMW anything" if name == "BMW 3 Series" else name, q)

    _model, _shop, router = new_site(submit(), shop=NoGroups())
    res, _ = await site_search.fetch(router, ASK)
    assert res.meta["recipe"] and len(res.data["items"]) == 60
    held, _ = await site_search.fetch(router, ASK.model_copy(update={"query": "BMW 3 Series from 2017 to 2019"}))
    assert held.status not in (JobStatus.DONE, JobStatus.NO_DATA) and not held.data
    assert "don't fit" in held.meta["site_search"]
