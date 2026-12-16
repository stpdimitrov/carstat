"""Phase 1 spike: run the router on diverse targets, twice each (2nd run shows route memory).

uv run python scripts/spike.py            # writes spike-results/report.md + results.json
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from carstat.app import build_app
from carstat.core.models import FetchRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)

CASES: list[tuple[str, FetchRequest]] = [
    (
        "static (books.toscrape.com)",
        FetchRequest(
            url="https://books.toscrape.com/catalogue/category/books/mystery_3/index.html",
            selectors={"title": "article.product_pod h3 a::attr(title)", "price": ".price_color::text"},
        ),
    ),
    (
        "JS-rendered (quotes.toscrape.com/js)",
        FetchRequest(
            url="https://quotes.toscrape.com/js/",
            selectors={"quote": ".quote .text::text", "author": ".quote .author::text"},
        ),
    ),
    (
        "Cloudflare-protected (nopecha demo)",
        # No selectors: after the solve the demo redirects to /demo, so judge the page itself.
        FetchRequest(url="https://nopecha.com/demo/cloudflare"),
    ),
    ("free-text query via catalog", FetchRequest(query="BMW 550 lots")),
]


def summarize(data: Any) -> str:
    if isinstance(data, dict) and "fields" in data:
        return ", ".join(f"{k}={len(v)}" for k, v in data["fields"].items())
    if isinstance(data, dict) and "rows" in data:
        return f"{len(data['rows'])} rows"
    if isinstance(data, list):
        return f"{len(data)} items"
    return type(data).__name__


async def main(only: set[int] | None) -> None:
    out: list[dict[str, Any]] = []
    async with build_app(use_db=False) as app:
        router = app.router
        for i, (name, req) in enumerate(CASES):
            if only and i not in only:
                continue
            for run in (1, 2):
                t0 = time.monotonic()
                res = await router.fetch(req)
                secs = round(time.monotonic() - t0, 1)
                row = {
                    "case": name,
                    "run": run,
                    "status": res.status.value,
                    "route": res.route.label if res.route else None,
                    "secs": secs,
                    "ladder": " → ".join(
                        f"{a.route.label}:{a.outcome.value}" + (f"({a.detail})" if a.detail else "")
                        for a in res.attempts
                    ),
                    "got": summarize(res.data) if res.data is not None else "-",
                    "sample": json.dumps(res.data, default=str, ensure_ascii=False)[:600],
                }
                if res.raw:
                    Path("spike-results").mkdir(exist_ok=True)
                    Path(f"spike-results/case{i}-run{run}.html").write_bytes(res.raw)
                row["final_url"] = res.meta.get("final_url")
                out.append(row)
                print(json.dumps(row, ensure_ascii=False), flush=True)
    Path("spike-results").mkdir(exist_ok=True)
    Path("spike-results/results.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))
    lines = ["| case | run | status | route | secs | got | ladder |", "|---|---|---|---|---|---|---|"]
    for r in out:
        lines.append(
            f"| {r['case']} | {r['run']} | {r['status']} | **{r['route']}** | {r['secs']} | {r['got']} | "
            f"{r['ladder'].replace('|', '/')} |"
        )
    Path("spike-results/report.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    sel = {int(a) for a in sys.argv[1:]} or None
    asyncio.run(main(sel))
