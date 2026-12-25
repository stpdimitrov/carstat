"""Run a recipe: fill the address, fetch, read, check. No discovery and no model, ever.

A result that fails a check comes back NEEDS_REVIEW with the reason: the recipe is broken for that site and has to
be set up again. It never falls back to guessing.
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any

from carstat.core.models import Attempt, FetchRequest, FetchResult, JobStatus, Route
from carstat.core.router import Router
from carstat.discovery.query import Filters
from carstat.recipes.model import (
    RecipeError,
    SiteRecipe,
    build_url,
    misfit,
    others,
    page_on,
    read_page,
    resolve,
    unnamed,
)
from carstat.recipes.names import complete

MIN_FIT = 0.95  # share of entries that must be what was asked
MAX_UNNAMED = 0.3  # share of entries that may leave the make or model out of their title
MIN_COVERAGE = 0.95  # share of the entries the fetched pages should hold (from the site's own total)
PAGE_PAUSE_S = 1.0


async def replay(
    router: Router, recipe: SiteRecipe, req: FetchRequest, f: Filters, *, cap: int = 100, home: Path | None = None
) -> tuple[FetchResult, str | None]:
    attempts: list[Attempt] = []
    meta: dict[str, Any] = {"recipe": f"{recipe.domain}@{recipe.version}", "route_key": f"recipe:{recipe.domain}"}

    dropped: list[str] = []  # why the other ways to read the words were given up

    def stop(status: JobStatus, why: str) -> FetchResult:
        if dropped:
            why = "; ".join([*dropped, why])
        reasons = {"review": {"ok": False, "reasons": [why]}} if status == JobStatus.NEEDS_REVIEW else {}
        return FetchResult(
            status=status, domain=recipe.domain, attempts=attempts, meta={**meta, "site_search": why, **reasons}
        )

    f, exact = _round_prices(f), f
    try:
        recipe = await complete(router, recipe, req, f, home)
        ways = resolve(recipe, f)
        urls = [build_url(recipe, slots, f) for slots, _ in ways]
    except RecipeError as e:
        return stop(JobStatus.NEEDS_HUMAN, str(e)), None

    def next_way(why: str) -> tuple[dict[str, str], dict[str, str], str]:
        dropped.append(f"{urls.pop(0)}: {why}")
        ways.pop(0)
        return *ways[0], urls[0]

    slots, expect, first_url = *ways[0], urls[0]
    # a set-up site that starts to block is reported, not worked around
    top = Route.STEALTH if recipe.route == "stealth" else min(req.max_route, Route.BROWSER)
    seen: dict[str, dict[str, Any]] = {}
    bad: list[str] = []
    rows = unsure = 0
    total: int | None = None
    per_page = recipe.paging.size
    last: FetchResult | None = None
    landed, ended = "", False
    page, pages = 1, 1
    while page <= pages:
        if page > 1:
            await asyncio.sleep(PAGE_PAUSE_S)
        res = await router.fetch(
            req.model_copy(
                update={
                    "url": page_on(recipe, landed, page) if landed else build_url(recipe, slots, f, page),
                    "query": None,
                    "start_route": Route[recipe.route.upper()],
                    "max_route": top,
                    "selectors": {},
                }
            )
        )
        attempts.extend(res.attempts)
        if res.status == JobStatus.ESCALATE:
            return res.model_copy(update={"attempts": attempts}), None
        another = page == 1 and len(ways) > 1
        if another and res.status in (JobStatus.NOT_FOUND, JobStatus.NO_DATA):
            slots, expect, first_url = next_way("no such page")
            continue
        if total is None and page > 1 and res.status in (JobStatus.NOT_FOUND, JobStatus.NO_DATA):
            pages, ended = page - 1, True  # no count to go by: the pages have ended
            break
        if res.status != JobStatus.DONE or not res.raw:
            return stop(res.status, f"page {page} of {first_url} could not be fetched"), first_url
        try:
            items, shown = read_page(recipe, res.raw)
        except RecipeError as e:
            if another:
                slots, expect, first_url = next_way(str(e))
                continue
            return stop(JobStatus.NEEDS_REVIEW, f"{first_url} page {page}: {e}"), first_url
        other = others(recipe, expect)
        whys = []
        for item in items:
            silent = unnamed(item, expect, other)
            whys.append(misfit(item, f, {k: v for k, v in expect.items() if k not in silent}, recipe.year_slack))
            if silent:
                item["from_search"] = silent  # not in the entry itself: known only from the site's filter
                unsure += whys[-1] is None
        if another and (not items or sum(w is None for w in whys) < len(items) * MIN_FIT):
            # the words read another way ("land rover" + "defender"): the entries' own fields decide
            wrong = [w for w in whys if w]
            slots, expect, first_url = next_way(
                f"{len(wrong)} of {len(items)} entries don't fit, the first: {wrong[0]}" if items else "no entries"
            )
            continue
        last = res
        if page == 1 and recipe.paging.landed:
            landed = str(res.meta.get("final_url") or first_url)
        if page == 1:
            total = shown
            if total == 0:
                if not recipe.names and not await _known(router, recipe, req, f):
                    # the words went into the address as they are: nothing says the site calls it that
                    says = "the site shows nothing at all for these words, it may use another name"
                    return stop(JobStatus.NEEDS_HUMAN, f"{first_url}: {says}"), first_url
                return stop(JobStatus.NO_DATA, f"{first_url}: the site has no results"), first_url
            if not items:
                says = f"the site shows {total} results but page 1 has none" if total else "page 1 has no entries"
                return stop(JobStatus.NEEDS_REVIEW, f"{first_url}: {says}"), first_url
            pages = min(math.ceil(total / per_page) if total else cap, req.max_pages or cap, cap)
        before = len(seen)
        rows += len(items)
        for item, why in zip(items, whys, strict=True):
            if why:
                bad.append(why)
            else:
                seen.setdefault(str(item["url"]), item)
        if total is None and (len(items) < per_page or len(seen) == before):
            if page == 2 and items and len(seen) == before:
                return stop(JobStatus.NEEDS_REVIEW, f"{first_url}: page 2 has nothing new, pages repeat"), first_url
            pages, ended = page, True
        page += 1

    assert last is not None
    expected = min(total, pages * per_page) if total is not None else len(seen)
    complete_ = pages * per_page >= total if total is not None else ended
    # entries that are missing show only against the site's own count
    meta["completeness"] = "checked" if total is not None else "unconfirmed"
    meta |= {"total": total, "pages": list(range(1, pages + 1)), "pages_complete": complete_}
    known = f"site total {total}" if total is not None else "the site shows no total"
    note = f"{first_url}: {len(seen)} of {expected} expected on {pages} page(s), {known}, {len(bad)} misfits"
    if (rows - len(bad)) / rows < MIN_FIT:
        return stop(JobStatus.NEEDS_REVIEW, f"{note}: {bad[0]}"), first_url
    if unsure > rows * MAX_UNNAMED:
        why = f"{unsure} of {rows} entries don't name what was asked: nothing shows the site filters on it"
        return stop(
            JobStatus.NEEDS_REVIEW, f"{note}: {why}; give fields.make and fields.model if they exist"
        ), first_url
    if len(seen) < expected * MIN_COVERAGE - len(bad):
        return stop(JobStatus.NEEDS_REVIEW, f"{note}: entries are missing or pages repeat"), first_url
    found = [i for i in seen.values() if _priced(i, exact)] if f != exact else list(seen.values())
    if len(found) < len(seen):
        note += f"; {len(seen) - len(found)} left out for their price"
        if not found:
            return stop(JobStatus.NO_DATA, f"{note}: none in the range"), first_url
    return (
        last.model_copy(
            update={
                "data": {"items": found, "source": "recipe"},
                "attempts": attempts,
                "meta": {**meta, "final_url": first_url, "site_search": note, "misfits": bad[:5]},
            }
        ),
        first_url,
    )


def _round_prices(f: Filters) -> Filters:
    """The range as a site's own menu would have it (16,995 -> up to 17,000): some refuse any other number."""

    def near(v: float | None, up: bool) -> float | None:
        if v is None or v < 100:
            return v
        step = 10.0 ** (len(str(int(v))) - 2)
        return (math.ceil(v / step) if up else math.floor(v / step)) * step

    return f.model_copy(update={"price_min": near(f.price_min, False), "price_max": near(f.price_max, True)})


def _priced(item: dict[str, Any], f: Filters) -> bool:
    p = item.get("price")
    return isinstance(p, int | float) and (f.price_min or 0) <= p <= (f.price_max or math.inf)


async def _known(router: Router, recipe: SiteRecipe, req: FetchRequest, f: Filters) -> bool:
    """No results in the range: does the site have any without it?"""
    if not f.has_ranges:
        return False
    await asyncio.sleep(PAGE_PAUSE_S)
    one = req.model_copy(update={"max_pages": 1})
    return (await replay(router, recipe, one, Filters(words=f.words, text=f.text)))[0].status == JobStatus.DONE


async def prove(router: Router, recipe: SiteRecipe, req: FetchRequest, f: Filters) -> list[str]:
    """Setup check for a query with a range: does the site really filter and page? Problems found, [] when none."""
    two = req.model_copy(update={"max_pages": 2})
    narrow, _ = await replay(router, recipe, two, f)
    if narrow.status != JobStatus.DONE:
        return [str(narrow.meta.get("site_search"))]
    await asyncio.sleep(PAGE_PAUSE_S)
    wide, _ = await replay(router, recipe, req.model_copy(update={"max_pages": 1}), Filters(words=f.words, text=f.text))
    if wide.status != JobStatus.DONE:
        return [str(wide.meta.get("site_search"))]
    problems = []
    if f.has_ranges and wide.meta["total"] is None:
        await asyncio.sleep(PAGE_PAUSE_S)  # no count to compare: a one-year search has to hold that year only
        year = f.year_min or f.year_max
        single = Filters(words=f.words, text=f.text, year_min=year, year_max=year)
        res, _ = await replay(router, recipe, req.model_copy(update={"max_pages": 1}), single)
        if res.status != JobStatus.DONE:
            problems.append(str(res.meta.get("site_search")))
    elif f.has_ranges and not narrow.meta["total"] < wide.meta["total"]:
        problems.append(f"the range does not change the site's count ({wide.meta['total']})")
    if len(narrow.meta["pages"]) < 2:
        problems.append("only one page: paging is not proven")
    return problems
