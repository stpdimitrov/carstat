"""Live check of the site recipes (carstat/recipes/sites): prove each one, then run its searches twice.

    uv run python scripts/recipe_pilot.py                     # the three pilot sites
    uv run python scripts/recipe_pilot.py sauto.cz            # one site
    uv run python scripts/recipe_pilot.py --save /tmp/pages   # keep the last page of every search

Proof: the year range must change the site's own count, and page 2 must hold other entries than page 1. Then 3
searches per site, two rounds. No model is called and nothing is discovered: a search is the recipe or a failure.
The stealth
route and its challenge solver are never used: a site that shows a bot check fails here.
A site passes when its proof and all 6 searches pass. The last search of each site reads every page (3 otherwise).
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
from carstat.discovery.query import parse
from carstat.recipes import load, replay
from carstat.recipes.run import prove

SEARCHES: dict[str, list[tuple[str, int]]] = {  # (query, pages; 0 = all)
    "sauto.cz": [
        ("Skoda Octavia from 2018 to 2022", 3),
        ("Skoda Fabia from 2015 to 2019", 3),
        ("Volkswagen Golf from 2018 to 2019", 0),
    ],
    "bilbasen.dk": [
        ("Volkswagen Golf from 2018 to 2022", 3),
        ("Skoda Octavia from 2018 to 2022", 3),
        ("Volkswagen Passat from 2021 to 2022", 0),
    ],
    "coches.net": [
        ("Seat Leon from 2019 to 2023", 3),
        ("Volkswagen Golf from 2018 to 2022", 3),
        ("Seat Ibiza from 2016 to 2016", 0),
    ],
}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sites", nargs="*", default=list(SEARCHES))
    ap.add_argument("--save", type=Path, help="keep the last page of every search in this folder")
    a = ap.parse_args()
    passed = 0
    settings = Settings(home=Path(tempfile.mkdtemp(prefix="carstat-recipes-")), apianything_enabled=False)
    async with build_app(settings, use_db=False) as app:
        for site in a.sites:
            recipe = load(site)
            if recipe is None or site not in SEARCHES:
                print(f"{site}: no recipe")
                continue
            first = SEARCHES[site][0][0]
            problems = await prove(
                app.router, recipe, FetchRequest(site=site, query=first, max_route=Route.BROWSER), parse(first)
            )
            print(f"{site} proof: {'; '.join(problems) or 'ok'}", flush=True)
            ok = not problems
            for n in (1, 2):
                for query, pages in SEARCHES[site]:
                    t = time.monotonic()
                    req = FetchRequest(site=site, query=query, max_pages=pages, max_route=Route.BROWSER)
                    res, _ = await replay(app.router, recipe, req, parse(query))
                    good = res.status == JobStatus.DONE
                    ok &= good
                    items = res.data["items"] if good else []
                    row = {
                        "site": site,
                        "round": n,
                        "query": query,
                        "verdict": "pass" if good else "FAIL",
                        "items": len(items),
                        "years": sorted({i.get("year") for i in items if i.get("year")}),
                        "seconds": round(time.monotonic() - t, 1),
                        "why": res.meta.get("site_search"),
                        "misfits": res.meta.get("misfits"),
                        "last_attempts": [
                            f"{x.route.label}:{x.outcome.value} {x.detail[:80]}" for x in res.attempts[-2:]
                        ],
                        "sample": items[:1],
                    }
                    print(json.dumps(row, ensure_ascii=False), flush=True)
                    if a.save and res.raw:
                        a.save.mkdir(parents=True, exist_ok=True)
                        (a.save / f"{site}-{n}-{query.replace(' ', '_')}.html").write_bytes(res.raw)
            print(f"{site}: {'PASS' if ok else 'FAIL'}", flush=True)
            passed += ok
    print(f"recipes: {passed}/{len(a.sites)} sites pass")
    return 0 if passed == len(a.sites) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
