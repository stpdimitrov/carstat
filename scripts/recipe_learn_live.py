"""Live check of the automatic setup on sites the code has never seen. Needs the model settings (CARSTAT_LLM_*), or
CARSTAT_LLM_PROVIDER=claude-code for the machine owner's own Claude Code sign-in.

    uv run python scripts/recipe_learn_live.py                       # all five, one at a time
    uv run python scripts/recipe_learn_live.py donedeal.ie           # one site
    uv run python scripts/recipe_learn_live.py --home /tmp/learned   # where recipes are kept

Per site: the model sets it up with 3 test searches, then 5 other searches run twice without the model, two of them
to the last page, and the first, middle and last entry of each are opened. Only then the recipe is kept in
<home>/recipes. The stealth route and its challenge solver are never used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from carstat.app import build_app
from carstat.config import Settings
from carstat.core.models import FetchRequest, JobStatus, Route
from carstat.core.router import Router
from carstat.discovery.query import parse
from carstat.ops.logs import setup_logging
from carstat.recipes import load, replay
from carstat.recipes.ai import make_ai
from carstat.recipes.learn import learn, link_problem
from carstat.recipes.model import save

SITES = ["nettiauto.com", "polovniautomobili.com", "standvirtual.com", "donedeal.ie", "blocket.se"]
# common models all over Europe; the second list is never shown to the model
SETUP = ["Volkswagen Golf from 2016 to 2020", "Skoda Octavia from 2017 to 2021", "BMW X5 from 2015 to 2021"]
FRESH = [  # (search, pages; 0 = all of them)
    ("Ford Focus from 2016 to 2019", 2),
    ("Audi A4 from 2017 to 2020", 2),
    ("Toyota Corolla from 2019 to 2022", 0),
    ("Alfa Romeo Giulietta from 2014 to 2018", 0),  # a make of two words
    ("BMW 3 Series from 2017 to 2019", 2),  # many sites keep it as a group of models, under a name of their own
]


async def one(router: Router, settings: Settings, site: str) -> bool:
    print(f"{site}: started", flush=True)
    trial = settings.home / "trial"  # a recipe goes live only after the searches below
    ai, t = make_ai(settings), time.monotonic()
    try:
        got = await learn(router, ai, site, SETUP, trial, max_steps=24)
    finally:
        await ai.aclose()
    row = {
        "site": site,
        "set_up": got.recipe is not None,
        "why_not": got.why[:1500],
        "minutes": round((time.monotonic() - t) / 60, 1),
        "model_calls": ai.usage.calls,
        "tokens": [ai.usage.input_tokens, ai.usage.output_tokens],
        "models": sorted(ai.usage.models),
        "refused": got.refused,
        "steps": got.steps,
        "recipe": got.recipe.model_dump(exclude_defaults=True, exclude={"names"}) if got.recipe else None,
    }
    print(json.dumps(row, ensure_ascii=False), flush=True)
    ok = got.recipe is not None
    answered = 0
    for n in (1, 2) if ok else ():
        for query, pages in FRESH:
            recipe = load(site, trial)
            assert recipe is not None
            req = FetchRequest(site=site, query=query, max_pages=pages, max_route=Route.BROWSER)
            res, url = await replay(router, recipe, req, parse(query), home=trial)
            items = res.data["items"] if res.status == JobStatus.DONE else []
            links = [
                await link_problem(router, items[x])
                for x in ({0, len(items) // 2, len(items) - 1} if items and n == 1 else ())
            ]
            bad = [x for x in links if x]
            refused = res.status == JobStatus.NEEDS_HUMAN and url is None  # the site's own list has no such model
            good = bool(items) and not bad
            answered += good
            ok &= good or refused
            row = {
                "site": site,
                "round": n,
                "query": query,
                "verdict": "pass" if good else "refused" if refused else "FAIL",
                "items": len(items),
                "from_search": sum("from_search" in x for x in items),
                "completeness": res.meta.get("completeness"),
                "all_pages": res.meta.get("pages_complete"),
                "url": url,
                "why": res.meta.get("site_search"),
                "bad_links": bad,
                "sample": items[:1],
            }
            print(json.dumps(row, ensure_ascii=False), flush=True)
    ok = ok and answered > len(FRESH)  # at least half of the searches gave entries
    if ok and (recipe := load(site, trial)):
        print(f"{site}: saved {save(recipe, settings.home)}")
    print(f"{site}: {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sites", nargs="*", default=SITES)
    ap.add_argument("--home", type=Path, help="keep recipes here (default: a new temporary folder)")
    a = ap.parse_args()
    setup_logging("INFO", json_logs=False)  # every step and model answer as it happens: a cut-off run still tells
    home = a.home or Path(tempfile.mkdtemp(prefix="carstat-learned-"))
    settings = Settings(home=home, apianything_enabled=False)
    gate = asyncio.Semaphore(1)  # free models allow few calls: finish one site before the next
    async with build_app(settings, use_db=False) as app:

        async def run(site: str) -> bool:
            async with gate:
                try:
                    return await one(app.router, settings, site)
                except Exception as e:
                    print(f"{site}: FAIL ({type(e).__name__}: {e})", flush=True)
                    return False

        passed = sum(await asyncio.gather(*(run(s) for s in a.sites)))
    print(f"set up alone and searched: {passed}/{len(a.sites)} sites; recipes in {home / 'recipes'}")
    return 0 if passed == len(a.sites) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
