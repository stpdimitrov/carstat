"""Live regression over real sites: site + query -> did Carstat return the right listings?

    uv run python scripts/site_regress.py                    # all cases, every rung (stealth after a block)
    uv run python scripts/site_regress.py --max browser      # stop below stealth (faster, walled sites fail)
    uv run python scripts/site_regress.py mobile.bg cars.bg  # only these sites
    uv run python scripts/site_regress.py --pages 3 --out /tmp/regress.json
    uv run python scripts/site_regress.py --dump /tmp/regress-pages   # last page of every case that isn't ok

Each case runs the same code as a job (site search -> pages -> filters) without Postgres; learned site recipes
go to a fresh CARSTAT_HOME unless --keep-profiles. Verdicts:
  ok       done, items found, every item names the words and is in the asked range
  partial  done, but some items miss the words or range (wrong data is a bug)
  no_data  the site answered but nothing matched
  held     a check failed (wrong page, count mismatch): held for a person, nothing would be stored
  blocked  needs_human / not_found / error: captcha, sign-in, bot wall (never wrong data)
The cases are cars because that is the first use; the code under test knows nothing about cars.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from typing import Any

CASES: list[tuple[str, str]] = [
    ("en.bidfax.info", "BMW 550"),
    ("mobile.bg", "BMW 540 from 2024 to 2024"),
    ("cars.bg", "BMW 540 from 2020 to 2024"),
    ("autoscout24.com", "BMW 540 from 2020 to 2024"),
    ("mobile.de", "BMW 540 from 2020 to 2024"),
    ("autotrader.co.uk", "BMW 540 from 2020 to 2024"),
    ("otomoto.pl", "BMW 540 from 2020 to 2024"),
    ("willhaben.at", "BMW 540"),
    ("cars.com", "BMW 540 from 2020 to 2024"),
    ("copart.com", "BMW 540"),
    ("iaai.com", "BMW 540"),
]

# Search pages a person set for sites whose search can't be found from their pages (a script-built search box,
# or a search that takes the site's own make/model ids). Applied to the run's site profiles like
# `PATCH /v1/sites/{domain} {"search_url": ...}`; --no-seeds runs discovery alone.
SEEDS: dict[str, str] = {
    # the home page has no form or search link (built by script); keyword search inside used cars
    "willhaben.at": "https://www.willhaben.at/iad/gebrauchtwagen/auto/gebrauchtwagenboerse?keyword={query}",
    # an Angular search box with no name; the results page renders in a browser
    "copart.com": "https://www.copart.com/lotSearchResults?free=true&query={query}",
    # search by ids only (brandId=10 BMW, models[]=130 540, from carmodel.php?brandId=10): fixed for this case
    "cars.bg": "https://www.cars.bg/carslist.php?subm=1&add_search=1&typeoftransport=1&brandId=10&models[]=130",
}


async def seed(profiles: Any, sites: list[str]) -> None:
    from carstat.core.router.profiles import SiteProfile

    for site in sites:
        if site in SEEDS:
            p = await profiles.get(site) or SiteProfile(domain=site)
            p.search_url, p.search_url_unusable = SEEDS[site], False
            if (key := f"search_url:{SEEDS[site]}") not in p.confirmed_routes:
                p.confirmed_routes.append(key)
            await profiles.put(p)


def judge(res: Any, query: str) -> dict[str, Any]:
    from carstat.discovery.query import item_matches, parse

    f = parse(query)
    data = res.data if isinstance(res.data, dict) else {}
    items = data.get("items") if isinstance(data.get("items"), list) else []
    status = res.status.value
    row: dict[str, Any] = {"status": status, "items": len(items), "pages": len(res.meta.get("pages") or []) or None}
    if status == "done" and items:
        good = [i for i in items if item_matches(i, f)]
        row["matching"] = f"{len(good)}/{len(items)}"
        row["verdict"] = "ok" if len(good) == len(items) else "partial"
        row["sample"] = [str(i.get("title"))[:70] for i in items[:3] if isinstance(i, dict)]
    elif status == "needs_review":
        row["verdict"] = "held"
        row["held_because"] = (res.meta.get("review") or {}).get("reasons")
    elif status in ("done", "no_data"):
        row["verdict"] = "no_data"
    else:
        row["verdict"] = "blocked"
    row["why"] = (res.meta.get("site_search") or "")[:400]
    row["pagination"] = res.meta.get("pagination")
    row["urls"] = [i.get("url") for i in items if isinstance(i, dict)][:50]
    row["route"] = res.route.label if res.route else None
    row["last_attempts"] = [f"{a.route.label}:{a.outcome.value} {a.detail[:80]}" for a in res.attempts[-3:]]
    return row


async def run(
    cases: list[tuple[str, str]],
    max_route: str,
    pages: int,
    timeout: int,
    dump: str | None = None,
    seeds: bool = True,
) -> list[dict[str, Any]]:
    from carstat.app import build_app
    from carstat.core.models import FetchRequest, Route
    from carstat.discovery import site_search

    out = []
    async with build_app(use_db=False) as app:
        if seeds:
            await seed(app.router.profiles, [site for site, _ in cases])
        for site, query in cases:
            req = FetchRequest(site=site, query=query, max_route=Route[max_route.upper()], max_pages=pages)
            t = time.monotonic()
            try:
                res, _url = await asyncio.wait_for(site_search.fetch(app.router, req), timeout)
                row = judge(res, query)
                if dump and row["verdict"] != "ok" and res.raw:
                    # the last page the run saw (wall, wrong page, empty listing): to see why without a rerun
                    os.makedirs(dump, exist_ok=True)
                    with open(os.path.join(dump, f"{site}.html"), "wb") as fh:
                        fh.write(res.raw)
            except TimeoutError:
                row = {"status": "error", "verdict": "blocked", "why": f"timed out after {timeout}s"}
            except Exception as e:  # report and go on
                row = {"status": "error", "verdict": "blocked", "why": f"{type(e).__name__}: {e}"[:300]}
            row |= {"site": site, "query": query, "seconds": round(time.monotonic() - t, 1)}
            print(json.dumps(row, ensure_ascii=False), flush=True)
            out.append(row)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sites", nargs="*", help="only these sites")
    ap.add_argument("--max", default="stealth", choices=["http", "browser", "stealth"])
    ap.add_argument("--pages", type=int, default=3, help="listing pages per case (0 = all)")
    ap.add_argument("--timeout", type=int, default=420, help="seconds per case")
    ap.add_argument("--keep-profiles", action="store_true", help="use the normal CARSTAT_HOME (learned recipes kept)")
    ap.add_argument("--out", help="write all rows as JSON here")
    ap.add_argument("--no-seeds", action="store_true", help="don't set the SEEDS search pages: discovery alone")
    ap.add_argument("--dump", help="save the last page seen for every case that isn't ok in this folder")
    a = ap.parse_args()
    if not a.keep_profiles:
        os.environ["CARSTAT_HOME"] = tempfile.mkdtemp(prefix="carstat-regress-")
    cases = [c for c in CASES if not a.sites or c[0] in a.sites]
    rows = asyncio.run(run(cases, a.max, a.pages, a.timeout, a.dump, not a.no_seeds))
    print("\n| site | query | verdict | items (matching) | pages | why |\n|---|---|---|---|---|---|")
    for r in rows:
        print(
            f"| {r['site']} | {r['query']} | {r['verdict']} | {r.get('items', 0)} ({r.get('matching', '-')}) "
            f"| {r.get('pages') or '-'} | {str(r.get('why', '')).replace('|', '/')[:160]} |"
        )
    if a.out:
        with open(a.out, "w") as fh:
            json.dump(rows, fh, indent=2, ensure_ascii=False)
    sys.exit(0 if all(r["verdict"] != "partial" for r in rows) else 1)


if __name__ == "__main__":
    main()
