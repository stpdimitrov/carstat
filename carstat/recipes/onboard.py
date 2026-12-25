"""Put a new site into service by itself: set it up, prove it with searches the model never saw, only then keep it.

A search that names a site without a recipe comes here (see `ensure`). A failure is remembered, so the next search
doesn't pay for another try. The stealth route and its challenge solver are never used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from carstat.config import Settings
from carstat.core.models import FetchRequest, JobStatus, Outcome, Route
from carstat.core.router import Router
from carstat.discovery.query import Filters, parse
from carstat.recipes.ai import AI, AIError, make_ai
from carstat.recipes.learn import Learned, learn, link_problem
from carstat.recipes.model import RecipeError, SiteRecipe, _file, asked, load, norm, save
from carstat.recipes.run import replay

log = logging.getLogger(__name__)
# Kinds of things people search for: the names that tell the kind, 3 searches for the setup, and others that prove
# it, each with a page limit (0: all pages). "group": a name for several models, which a site may not know; when that
# one finds nothing that fits, the site still goes into service and such a search says it can't be done
SEARCHES = Path(__file__).parent / "searches.json"
MAX_STEPS = 24
TRIES = 2  # setups from scratch: a model that took a wrong turn seldom takes it twice
MAX_PAGES = 15  # of one proving search, on a site with very many entries
AI_RETRY_S = 3600.0  # the model couldn't answer (a usage limit, say): that says nothing about the site
_one_at_a_time = asyncio.Lock()

Row = dict[str, Any]


@dataclass(frozen=True)
class Searches:
    setup: list[str]
    proof: list[tuple[str, int, bool]]  # query, pages, is it a group


def standard() -> Searches:
    """The searches of the first kind."""
    kind = json.loads(SEARCHES.read_text())[0]
    return Searches(kind["setup"], [(q, n, bool(group)) for q, n, *group in kind["proof"]])


def searches_for(f: Filters) -> Searches | None:
    """The test searches for the kind of thing asked, None when it isn't one we have searches for."""
    words = f" {asked(f)} "
    for kind in json.loads(SEARCHES.read_text()):
        if any(f" {norm(n)} " in words for n in kind["names"]):
            return Searches(kind["setup"], [(q, n, bool(group)) for q, n, *group in kind["proof"]])
    return None


@dataclass
class Onboarded:
    recipe: SiteRecipe | None = None
    path: Path | None = None
    why: str = ""  # why the site isn't in service
    blocked: bool = False  # the site blocks us: a search must not try another way in
    learned: Learned | None = None
    rows: list[Row] = field(default_factory=list)  # the proving searches
    steps: list[str] = field(default_factory=list)  # all the model did, with the results


async def onboard(
    router: Router,
    ai: AI,
    site: str,
    searches: Searches,
    home: Path,
    *,
    max_steps: int = MAX_STEPS,
    tell: Callable[[Row], None] = lambda row: None,
    **kw: Any,
) -> Onboarded:
    """Set the site up in <home>/trial, prove it there, then put it into <home>/recipes."""
    trial = home / "trial"
    steps: list[str] = []
    for n in range(1, TRIES + 1):
        got = await learn(router, ai, site, searches.setup, trial, max_steps=max_steps, **kw)
        steps += [f"try {n}", *got.steps]
        if got.recipe or got.blocked or got.ai_failed:
            break
    out = Onboarded(why=got.why, blocked=got.blocked, learned=got, steps=steps)
    if got.recipe is None:
        return out
    async for row in _prove(router, got.site, searches, trial):
        out.rows.append(row)
        tell(row)
        if row["verdict"] == "FAIL":
            problem = "; ".join(row["bad_links"]) or row["why"]
            out.blocked = row["blocked"]
            out.why = f"set up, but the search '{row['query']}' failed: {problem}"
            return out
    if sum(r["verdict"] == "pass" for r in out.rows) * 2 <= len(out.rows):
        out.why = "set up, but the site has no name for most of the proving searches"
        return out
    out.recipe = load(got.site, trial)
    assert out.recipe is not None
    out.path = save(out.recipe, home)
    return out


async def _prove(router: Router, site: str, searches: Searches, trial: Path) -> Any:
    for n in (1, 2):
        for query, pages, group in searches.proof:
            recipe = load(site, trial)
            assert recipe is not None
            req = FetchRequest(site=site, query=query, max_pages=pages, max_route=Route.BROWSER)
            res, url = await replay(router, recipe, req, parse(query), cap=MAX_PAGES, home=trial)
            items = res.data["items"] if res.status == JobStatus.DONE and isinstance(res.data, dict) else []
            opened = {0, len(items) // 2, len(items) - 1} if items and n == 1 else set()
            links = [await link_problem(router, items[x]) for x in sorted(opened)]
            bad = [x for x in links if x]
            refused = res.status == JobStatus.NEEDS_HUMAN and url is None  # the site's own list has no such name
            blocked = any(a.outcome == Outcome.BLOCKED for a in res.attempts)
            if group and res.status not in (JobStatus.DONE, JobStatus.NO_DATA) and not blocked:
                refused = True  # said plainly: no wrong entries and no false "none" come out of it
            yield {
                "site": site,
                "round": n,
                "query": query,
                "verdict": "pass" if items and not bad else "refused" if refused else "FAIL",
                "items": len(items),
                "from_search": sum("from_search" in x for x in items),
                "completeness": res.meta.get("completeness"),
                "all_pages": res.meta.get("pages_complete"),
                "url": url,
                "why": str(res.meta.get("site_search")),
                "bad_links": bad,
                "blocked": blocked,
                "sample": items[:1],
            }


def _failed(home: Path, site: str) -> Path:
    return _file(home / "onboarding", site)


@dataclass(frozen=True)
class Failure:
    why: str
    blocked: bool


def last_failure(home: Path, site: str) -> Failure | None:
    """How the last try failed, as long as it isn't time for another."""
    path = _failed(home, site)
    if not path.is_file():
        return None
    said = json.loads(path.read_text())
    return Failure(str(said["why"]), bool(said["blocked"])) if said["until"] > time.time() else None


def _remember(home: Path, site: str, failure: Failure, seconds: float, got: Onboarded) -> None:
    path = _failed(home, site)
    path.parent.mkdir(parents=True, exist_ok=True)
    said = {"why": failure.why, "blocked": failure.blocked, "until": time.time() + seconds}
    said |= {"steps": got.steps, "searches": got.rows}
    path.write_text(json.dumps(said, indent=1, ensure_ascii=False) + "\n")


def wanted(s: Settings, site: str, f: Filters) -> bool:
    """Would a search for `f` set this site up now?"""
    try:
        if not (s.recipes and s.onboarding) or searches_for(f) is None or last_failure(s.home, site):
            return False
        make_ai(s)
    except (AIError, RecipeError):  # no model to do it with, or not a domain
        return False
    return load(site, s.home) is None


async def ensure(router: Router, s: Settings, site: str, f: Filters) -> SiteRecipe | Failure:
    """The site's recipe, set up now if needed, or why there is none."""
    async with _one_at_a_time:
        if recipe := load(site, s.home):  # another search has just set it up
            return recipe
        searches = searches_for(f)
        if searches is None or not wanted(s, site, f):
            return last_failure(s.home, site) or Failure("no setup for this search", False)
        log.warning("%s is new: setting it up first, this takes some minutes", site)
        ai, t = make_ai(s), time.monotonic()
        wait = s.onboarding_retry_days * 86400.0
        try:
            async with asyncio.timeout(s.onboarding_timeout_s):
                got = await onboard(router, ai, site, searches, s.home)
            why = got.why
            if got.learned and got.learned.ai_failed:
                wait = AI_RETRY_S
        except TimeoutError:
            got, why = Onboarded(), f"not finished in {s.onboarding_timeout_s / 60:.0f} minutes"
        except Exception as e:  # the search goes on without a recipe
            log.exception("setting up %s failed", site)
            got, why = Onboarded(), f"{type(e).__name__}: {e}"
        finally:
            await ai.aclose()
        minutes = (time.monotonic() - t) / 60
        if got.recipe:
            _failed(s.home, site).unlink(missing_ok=True)
            log.warning("%s is set up after %.1f minutes", site, minutes)
            return got.recipe
        failure = Failure(why, got.blocked)
        _remember(s.home, site, failure, wait, got)
        log.warning("%s is not set up after %.1f minutes: %s", site, minutes, why)
        return failure
