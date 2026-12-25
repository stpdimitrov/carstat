"""Set up a new site: a model proposes the recipe, code tests it on the live site, the problems go back to it.

The model only picks what to open and what the recipe says. It can't open another site, and its word counts for
nothing: a recipe is kept when `prove` and every test search pass, checked on each entry's own fields.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html
from pydantic import ValidationError

from carstat.adapters.scrapling.fetchers import landed_elsewhere
from carstat.core.models import FetchRequest, FetchResult, JobStatus, Outcome, Route
from carstat.core.router import Router
from carstat.discovery.query import Filters, parse
from carstat.recipes import run
from carstat.recipes.ai import AI, AIError, Message
from carstat.recipes.model import LINK, RecipeError, SiteRecipe, UnknownModel, load, norm, read_page, resolve, save
from carstat.recipes.names import complete
from carstat.recipes.observe import card_of, describe, grep, script_addresses

log = logging.getLogger(__name__)
MAX_STEPS = 16
MAX_REFUSED = 3  # blocked addresses before a setup stops
MAX_SCRIPTS = 30
FULL_PAGES = 3  # page summaries kept whole in the conversation; older ones are cut

SYSTEM = (Path(__file__).parent / "setup_prompt.md").read_text()


class SiteRefuses(Exception):
    """The site blocks us: stop, don't look for a way around."""


class _Session:
    """The router during a setup: one site, a page is fetched once, and a test's pages are kept for the report."""

    def __init__(self, router: Router, site: str) -> None:
        self.router, self.site = router, site
        self.seen: dict[tuple[str | None, Route | None], FetchResult] = {}
        self.tested: list[tuple[str, FetchResult]] = []  # pages of the current test
        self.moved = False  # an address asked for landed on another one
        self.refused: dict[str, FetchResult] = {}  # addresses the site blocked: never asked again, by any route

    def own(self, url: str) -> bool:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        return parts.scheme in ("http", "https") and (host == self.site or host.endswith(f".{self.site}"))

    async def fetch(self, req: FetchRequest) -> FetchResult:
        assert req.url
        if not self.own(req.url):
            raise RecipeError(f"{req.url} is not on {self.site}")
        parts = urlsplit(req.url)
        same = parts._replace(query="&".join(sorted(parts.query.split("&")))).geturl()
        if same in self.refused:
            self.tested.append((req.url, self.refused[same]))
            return self.refused[same]
        key = (req.url, req.start_route)
        if key not in self.seen:
            if self.seen:
                await asyncio.sleep(run.PAGE_PAUSE_S)
            res = await self.router.fetch(req)
            if res.status != JobStatus.DONE:
                self.tested.append((req.url, res))
                if any(a.outcome == Outcome.BLOCKED for a in res.attempts):
                    self.refused[same] = res
                    if len(self.refused) >= MAX_REFUSED:
                        raise SiteRefuses(f"the site blocked {len(self.refused)} addresses: {', '.join(self.refused)}")
                return res
            self.seen[key] = res
            final = str(res.meta.get("final_url") or req.url)
            self.moved |= landed_elsewhere(req.url, final)
        self.tested.append((req.url, self.seen[key]))
        return self.seen[key]


@dataclass
class Learned:
    site: str
    recipe: SiteRecipe | None = None
    path: Path | None = None
    steps: list[str] = field(default_factory=list)
    why: str = ""  # why there is no recipe
    refused: list[str] = field(default_factory=list)  # test searches the site has no name for
    ai_failed: bool = False  # it ended because no model answered
    blocked: bool = False  # the site blocked an address on the way


async def link_problem(router: Router, item: dict[str, Any]) -> str | None:
    """Open an entry's link: None when it is that entry's own page."""
    url, words, said = str(item["url"]), norm(item["title"]).split(), "nothing"
    for route in (Route.HTTP, Route.BROWSER):
        page = await router.fetch(FetchRequest(url=url, start_route=route, max_route=Route.BROWSER))
        said = _headline(page.raw) if page.raw and page.status == JobStatus.DONE else said
        if sum(f" {w} " in f" {norm(said)} " for w in words) >= len(words) * 0.5:
            return None
    return f"{url}, which does not open the page of '{item['title']}' (it says '{said[:120]}')"


def _headline(body: bytes) -> str:
    """What a page says it is about. Its whole text won't do: a site's menu names every make."""
    try:
        doc = lxml_html.fromstring(body.decode("utf-8", "replace"))
    except (ValueError, etree.ParserError):
        return ""
    og = doc.xpath('//meta[@property="og:title"]/@content')
    return " | ".join(" ".join(t.split()) for t in [*doc.xpath("//title/text()"), *og, *map(_text, doc.xpath("//h1"))])


def _text(el: Any) -> str:
    return str(el.text_content())


async def fetch_script(url: str) -> str:
    from scrapling.fetchers import AsyncFetcher

    page: Any = await AsyncFetcher.get(url, impersonate="chrome", stealthy_headers=True, timeout=30, retries=1)
    return bytes(page.body or b"").decode("utf-8", "replace") if page.status == 200 else ""


def _public(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return urlsplit(url).scheme == "https" and bool(re.search(r"\.[a-z]{2,}$", host)) and not host.endswith(".local")


def _answer(text: str) -> dict[str, Any]:
    """The first JSON object in a model's answer (some add a sentence, a fence or their reasoning)."""
    for m in re.finditer(r"\{", text):
        try:
            value = json.JSONDecoder().raw_decode(text, m.start())[0]
        except ValueError:
            continue
        if isinstance(value, dict) and "action" in value:
            return value
    raise ValueError('answer with one JSON object that has an "action"')


class Learner:
    def __init__(
        self,
        router: Router,
        ai: AI,
        site: str,
        queries: Sequence[str],
        *,
        max_steps: int = MAX_STEPS,
        scripts: Callable[[str], Awaitable[str]] = fetch_script,
    ) -> None:
        self.site = site.lower().removeprefix("www.")
        self.net, self.ai, self.queries, self.max_steps = _Session(router, self.site), ai, list(queries), max_steps
        self.parsed = [(q, parse(q)) for q in self.queries]
        self.words = self.parsed[0][1].words
        self.refused: list[str] = []  # searches the site has no name for
        self.fetch_script = scripts
        self.failed: dict[str, str] = {}  # recipe as submitted -> what was wrong
        self.scripts: dict[str, str] = {}  # address -> code ("" until fetched)

    def _req(self, url: str | None = None, **kw: Any) -> FetchRequest:
        return FetchRequest(url=url, query=None if url else "-", site=self.site, max_route=Route.BROWSER, **kw)

    async def open(self, url: str, route: str | None) -> str:
        url = urljoin(f"https://www.{self.site}/", url)
        first = Route.BROWSER if route == "browser" else Route.HTTP
        res = await self.net.fetch(self._req(url, start_route=first, capture_json=True))
        text = self._page(url, res)
        if first == Route.HTTP and res.route == Route.HTTP and "entries" not in text:
            seen = await self.net.fetch(self._req(url, start_route=Route.BROWSER, capture_json=True))
            if seen.status == JobStatus.DONE:
                text = self._page(url, seen)
        return text

    def _page(self, url: str, res: FetchResult) -> str:
        if not res.raw or res.status != JobStatus.DONE:
            tried = "; ".join(f"{a.route.label}: {a.outcome.value} {a.detail or ''}"[:120] for a in res.attempts[-3:])
            if any(a.outcome == Outcome.BLOCKED for a in res.attempts):
                tried += "; the site refuses this address, so leave it: don't try it again in another form"
            return f"{url} did not open ({res.status.value}; {tried})"
        final = str(res.meta.get("final_url") or url)
        for s in script_addresses(res.raw, final):
            if _public(s):
                self.scripts.setdefault(s, "")
        call = res.meta.get("data_call") or {}
        calls = [" ".join(str(call.get(k) or "") for k in ("method", "url", "post"))] if call else None
        how = res.route.label if res.route else "?"
        moved = f"\nIt landed on {final}" if final.rstrip("/") != url.rstrip("/") else ""
        return f"PAGE {url} (opened with: {how}){moved}\n{describe(res.raw, final, self.words, calls)}"

    async def grep(self, words: str) -> str:
        todo = [u for u, code in self.scripts.items() if not code][:MAX_SCRIPTS]
        for i in range(0, len(todo), 6):
            got = await asyncio.gather(*(self.fetch_script(u) for u in todo[i : i + 6]), return_exceptions=True)
            for u, code in zip(todo[i : i + 6], got, strict=True):
                self.scripts[u] = code if isinstance(code, str) and code else " "
        pages = [r.raw.decode("utf-8", "replace") for r in self.net.seen.values() if r.raw]
        hits = grep([c for c in self.scripts.values() if c.strip()] + pages[-2:], words)
        return "\n".join(hits) or f"'{words}' is in none of the {len(self.scripts)} scripts or the last pages"

    def _recipe(self, raw: Any) -> SiteRecipe:
        if not isinstance(raw, dict):
            raise RecipeError('"recipe" must be an object')
        recipe = SiteRecipe.model_validate({**raw, "domain": self.site, "version": 1, "names": {}})
        at = recipe.names_from
        slot = re.search(r"\{([Mm])ake\}.*\{\1odel\}|\{([Mm])odel\}.*\{\2ake\}", recipe.url)
        if not slot:
            raise RecipeError("url needs both {make} and {model}")
        if (at is None) == (recipe.slug is None):
            raise RecipeError('give exactly one of "slug" and "names_from"')
        if at and at.parts and not ("{group}" in recipe.url and "group" in recipe.fields):
            raise RecipeError("names_from.parts needs {group} in the url and fields.group, the group an entry is in")
        if recipe.route == "stealth":
            raise RecipeError('route is "http" or "browser"')
        for url in (recipe.url, *((at.url, at.model_url) if at else ())):
            if url and not self.net.own(url.replace("{", "").replace("}", "")):
                raise RecipeError(f"{url} is not on {self.site}")
        if missing := {"title", "url", "year"} - recipe.fields.keys():
            raise RecipeError(f"fields needs {', '.join(sorted(missing))}")
        if missing := {"year_min", "year_max"} - recipe.ranges.keys():
            raise RecipeError(f"ranges needs {', '.join(sorted(missing))}")
        if recipe.paging.size < 5 or recipe.paging.step < 1 or not 0 <= recipe.year_slack <= 1:
            raise RecipeError("paging.size is at least 5, paging.step at least 1, year_slack 0 or 1")
        return recipe

    async def test(self, recipe: SiteRecipe) -> tuple[SiteRecipe, list[str]]:
        """(the recipe with the site's names filled in, what is wrong with it)"""
        router: Any = self.net
        first, *others = self.parsed
        req = self._req()
        recipe = await complete(router, recipe, req, first[1])
        problems = await run.prove(router, recipe, req, first[1])
        if (
            any("pages repeat" in p for p in problems) and self.net.moved
        ):  # the site keeps a search under its own address
            moved = recipe.model_copy(update={"paging": recipe.paging.model_copy(update={"landed": True})})
            if not (again := await run.prove(router, moved, req, first[1])):
                recipe, problems = moved, again
        if not problems and (problems := await self._links(recipe, first[1])):
            # an address built from the entry's data may lead elsewhere: try the link the page itself has for it
            for path in re.findall(r"\{([^{}]+)\}", recipe.fields["url"]):
                linked = recipe.model_copy(update={"fields": {**recipe.fields, "url": LINK + path}})
                if not await self._links(linked, first[1]):
                    recipe, problems = linked, []
                    break
        if problems:
            return recipe, [f"'{first[0]}': {p}" for p in problems]
        if "price_max" in recipe.ranges and (why := await self._price(recipe, first[1])):
            return recipe, [why]
        passed = 1
        self.refused = []
        for query, f in others:
            recipe = await complete(router, recipe, req, f)
            try:
                resolve(recipe, f)
            except UnknownModel as e:  # the site's own list says it has no such model: a clear answer, not a failure
                self.refused.append(f"'{query}': {e}")
                continue
            res, _url = await run.replay(router, recipe, req.model_copy(update={"max_pages": 2}), f)
            if res.status != JobStatus.DONE:
                works = ", ".join(q for q, _ in self.parsed[: self.queries.index(query)] if q not in str(self.refused))
                return recipe, [
                    f"'{query}': {res.meta.get('site_search')}. The same recipe works for {works}, so keep it and "
                    "find how the site itself names this one: if a page has lists of names, use names_from"
                ]
            passed += 1
        if passed < min(2, len(self.queries)):
            return recipe, ["the names found fit only the first search: " + "; ".join(self.refused)]
        return recipe, []

    async def _links(self, recipe: SiteRecipe, f: Filters) -> list[str]:
        """The entries' links have to be their own pages: different ones, and one opened to see it is that entry."""
        router: Any = self.net
        res, _ = await run.replay(router, recipe, self._req(max_pages=1), f)
        items = res.data["items"] if isinstance(res.data, dict) else []
        if not items:
            return ["no entries to test the links with"]
        url = str(items[0]["url"])
        if not self.net.own(url):
            return [f"fields.url gives {url}, which is not on {self.site}"]
        why = await link_problem(router, items[0])
        return [f"fields.url gives {why}"] if why else []

    async def _price(self, recipe: SiteRecipe, f: Filters) -> str | None:
        """A price range has to change the count too: take the middle price of what the search shows."""
        router: Any = self.net
        one = self._req(max_pages=1)
        res, _ = await run.replay(router, recipe, one, f)
        data = res.data if isinstance(res.data, dict) else {}
        prices = sorted(p for i in data.get("items", []) if isinstance(p := i.get("price"), int | float))
        if len(prices) < 5 or prices[0] == prices[-1]:
            return "price: too few entries have a price to test the price range; fix fields.price or drop the range"
        cut = f.model_copy(update={"price_max": prices[len(prices) // 2]})
        got, _ = await run.replay(router, recipe, one, cut)
        if got.status != JobStatus.DONE:
            return f"price up to {cut.price_max}: {got.meta.get('site_search')}"
        # without a count the entries' own prices are the proof: replay has just checked each one
        if res.meta["total"] is not None and not got.meta["total"] < res.meta["total"]:
            return f"the price range does not change the site's count ({res.meta['total']})"
        return None

    async def submit(self, raw: Any) -> tuple[SiteRecipe | None, str]:
        said = json.dumps(raw, sort_keys=True)
        if said in self.failed:
            return None, f"You already submitted exactly this recipe. Change what was wrong: {self.failed[said]}"
        self.net.tested, self.net.moved = [], False
        try:
            recipe, problems = await self.test(self._recipe(raw))
        except ValidationError as e:
            lines = (f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:6])
            self.failed[said] = "The recipe is not valid. " + "; ".join(lines)
            return None, self.failed[said]
        except RecipeError as e:
            recipe, problems = None, [str(e)]
        if recipe and not problems:
            return recipe, "passed"
        self.failed[said] = "The test failed: " + "; ".join(problems)
        if "can't search for" in problems[-1] and "names_from" in raw:
            self.failed[said] += (
                '. names_from has the makes but no models. Unless you have seen a list of models, use "slug" instead: '
                "the words then go into the address as they are, and the test shows whether the site takes them"
            )
        if field := re.search(r"(\d+) misfits: (\w+) is None$", problems[-1]):
            self.failed[said] += (
                f". The address, the paging and the entries work. Change only fields.{field.group(2)}, which finds "
                "nothing, and send the rest again as it is"
            )
            if card := self._card(recipe):
                self.failed[said] += (
                    f". Don't guess: if the data has no {field.group(2)} but the page shows it, read the entries from "
                    'the page: source {"kind": "html"}, items and all fields as CSS, and total with "total_source" '
                    f"where it was. This is the entry on the page:\n{card}"
                )
        return None, self.failed[said] + self._evidence(recipe)

    def _card(self, recipe: SiteRecipe | None) -> str:
        """An entry of the failed test as the page shows it, for a recipe that reads the page's data."""
        if recipe is None or recipe.source.kind in ("html", "json"):
            return ""
        for _url, res in reversed(self.net.tested):
            try:
                items = read_page(recipe, res.raw)[0] if res.raw else []
            except RecipeError:
                continue
            for item in items[:3]:
                if item.get("url") and res.raw and (card := card_of(res.raw, str(item["url"]))):
                    return card[:3000]
        return ""

    def _evidence(self, recipe: SiteRecipe | None) -> str:
        """What the failed test saw: its last page that lists entries, read with the recipe and without it."""
        if not self.net.tested:
            return ""
        pages = [(u, r, self._page(u, r)) for u, r in reversed(self.net.tested)]
        url, res, text = next((p for p in pages if "entries" in p[2]), pages[0])
        read = ""
        if recipe and res.raw:
            try:
                items, total = read_page(recipe, res.raw)  # total None: the recipe names none
                sample = json.dumps(items[:2], ensure_ascii=False)[:900]
                read = f"\nWith your recipe that page reads as {len(items)} entries, total {total}: {sample}"
            except RecipeError as e:
                read = f"\nWith your recipe: {e}"
        return f"\nA page from the test, {url}:{read}\n{text[:9000]}"

    async def _do(self, step: dict[str, Any]) -> tuple[SiteRecipe | None, str]:
        try:
            match step["action"]:
                case "open":
                    return None, await self.open(str(step.get("url") or "/"), step.get("route"))
                case "grep":
                    return None, await self.grep(str(step.get("words") or ""))
                case "submit":
                    return await self.submit(step.get("recipe"))
        except (RecipeError, ValueError) as e:
            return None, str(e)
        return None, "action is open, grep, submit or give_up"

    async def learn(self, home: Path | None = None) -> Learned:
        out = await self._learn(home)
        out.blocked = out.recipe is None and bool(self.net.refused)
        return out

    async def _learn(self, home: Path | None) -> Learned:
        out = Learned(site=self.site)
        tests = "\n".join(f"- {q}" for q in self.queries)
        start = await self.open(f"https://www.{self.site}/", None)
        out.steps.append("open /")
        if not self.net.seen:  # refused in a plain browser too: nothing for a model to work with
            out.why = start
            return out
        log_: list[Message] = [{"role": "user", "content": f"Site: {self.site}\nTest searches:\n{tests}\n\n{start}"}]
        for n in range(1, self.max_steps + 1):
            try:
                text = await self.ai.ask(SYSTEM, _trim(log_))
            except AIError as e:
                out.why, out.ai_failed = str(e), True
                return out
            try:
                step = _answer(text)
            except ValueError as e:
                out.steps.append("(no usable answer)")
                log_ += [{"role": "assistant", "content": text[:2000]}, {"role": "user", "content": str(e)}]
                continue
            said = json.dumps(step, ensure_ascii=False)
            out.steps.append(said)
            log.info("%s step %d: %s", self.site, n, said[:300])
            if step["action"] == "give_up":
                out.why = f"the model gave up: {str(step.get('why'))[:300]}"
                return out
            try:
                recipe, reply = await self._do(step)
            except SiteRefuses as e:
                out.why = str(e)
                return out
            if recipe is not None:
                old = load(self.site, home)
                recipe = out.recipe = recipe.model_copy(update={"version": old.version + 1 if old else 1})
                out.refused = self.refused
                out.path = save(recipe, home) if home else None
                return out
            out.steps.append(f"  -> {' '.join(reply.split())[:300]}")
            log.info("%s step %d result: %s", self.site, n, " ".join(reply.split())[:600])
            left = self.max_steps - n
            log_ += [
                {"role": "assistant", "content": said},
                {"role": "user", "content": f"{reply}\n\n({left} answers left{'; submit now' if left <= 3 else ''})"},
            ]
        out.why = f"no recipe passed in {self.max_steps} steps"
        return out


def _trim(messages: list[Message]) -> list[Message]:
    """Old page summaries are cut: the first message and the last few stay whole."""
    keep = len(messages) - 2 * FULL_PAGES
    return [
        {**m, "content": m["content"][:1500] + "\n(cut)"}
        if 0 < i < keep and m["role"] == "user" and len(m["content"]) > 1500
        else m
        for i, m in enumerate(messages)
    ]


async def learn(
    router: Router, ai: AI, site: str, queries: Sequence[str], home: Path | None = None, **kw: Any
) -> Learned:
    return await Learner(router, ai, site, queries, **kw).learn(home)
