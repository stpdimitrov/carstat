"""Score extraction v1 against v2 on saved pages, offline (no fetching): the same strict clean-entry audit
as site_regress.py.

    uv run python scripts/site_regress.py --set holdout --save /tmp/pages     # once, live: saves the pages
    uv run python scripts/extract_compare.py /tmp/pages                       # any number of times, offline
    uv run python scripts/extract_compare.py /tmp/pages --no-llm              # v2 without Claude

Each page is read twice by v2: the first read may call Claude and learn a recipe, the second shows what a
later page of the same layout costs (the recipe runs, no model call).
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(__file__))


def narrow(items: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """As a site+query run does: entries naming the words when any does, then the year/price ranges."""
    from carstat.discovery.query import Filters, item_matches, parse

    f = parse(query)

    def share(w: str) -> float:
        return sum(w in str(i).lower() for i in items) / max(len(items), 1)

    words = [w for w in f.words if share(w) >= 0.25] or f.words  # the site's own spelling let off, as the checks do
    named = [i for i in items if item_matches(i, Filters(words=words))]
    items = named or items
    ranges = Filters(**{**f.model_dump(), "words": []})
    return [i for i in items if item_matches(i, ranges)]


def score(items: list[dict[str, Any]], query: str) -> str:
    from site_regress import audit

    from carstat.discovery.query import parse

    if not items:
        return "no items"
    good, bad = audit(items, parse(query))
    verdict = "ok" if not bad else "partial"
    return f"{verdict} {len(good)}/{len(items)}" + (f" ({bad[0][:40]})" if bad else "")


def v1(page: bytes, url: str, query: str) -> list[dict[str, Any]]:
    from carstat.discovery.query import Filters, item_matches, parse
    from carstat.extract.items import extract_item_groups, extract_items

    f = parse(query)
    best = extract_items(page, url)
    hits = sum(item_matches(i, Filters(words=f.words)) for i in best)
    for g in extract_item_groups(page, url):  # what by_content does
        n = sum(item_matches(i, Filters(words=f.words)) for i in g)
        if n > hits:
            best, hits = g, n
    return narrow(best, query)


async def v2(page: bytes, url: str, query: str, profile: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from carstat.discovery.query import Filters, item_matches, parse
    from carstat.extract import v2 as engine

    got = await engine.extract(page, url, profile)
    f = parse(query)
    best, lists = got["items"], got["lists"]
    hits = sum(item_matches(i, Filters(words=f.words)) for i in best)
    for g in lists:
        n = sum(item_matches(i, Filters(words=f.words)) for i in g)
        if n > hits:
            best, hits = g, n
    return narrow(best, query), got["extract"]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args()
    if a.no_llm:
        os.environ["CARSTAT_EXTRACT_LLM"] = "false"
    from carstat.core.router.profiles import SiteProfile
    from carstat.extract.v2.llm import USAGE

    rows = []
    for meta_path in sorted(glob.glob(os.path.join(a.folder, "*.json"))):
        with open(meta_path) as fh:
            meta = json.load(fh)
        with open(meta_path[:-5] + ".html", "rb") as fh:
            page = fh.read()
        site, query, url = meta["site"], meta["query"], meta["url"]
        profile = SiteProfile(domain=site)
        one = v1(page, url, query)
        two, how = await v2(page, url, query, profile)
        before = USAGE[site.removeprefix("www.")].calls
        _again, how2 = await v2(page, url, query, profile)  # a later page of the same layout
        reuse_calls = USAGE[site.removeprefix("www.")].calls - before
        u = USAGE[site.removeprefix("www.")]
        rows.append(
            {
                "site": site,
                "v1": score(one, query),
                "v2": score(two, query),
                "source": how.get("source"),
                "llm": u.as_dict() if u.calls else None,
                "second_read": f"{how2.get('source')}, {reuse_calls} model calls",
            }
        )
        print(json.dumps(rows[-1], ensure_ascii=False), flush=True)
    print("\n| site | v1 | v2 | v2 source | LLM calls / tokens in+out / $ | 2nd page |\n|---|---|---|---|---|---|")
    for r in rows:
        u = r["llm"]
        cost = f"{u['calls']} / {u['input_tokens']}+{u['output_tokens']} / {u['usd']:.4f}" if u else "-"
        print(f"| {r['site']} | {r['v1']} | {r['v2']} | {r['source']} | {cost} | {r['second_read']} |")
    for k in ("v1", "v2"):
        print(f"{k}: {sum(r[k].startswith('ok') for r in rows)}/{len(rows)} ok")


if __name__ == "__main__":
    asyncio.run(main())
