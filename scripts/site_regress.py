"""Live regression over real sites: site + query -> did Carstat return the right listings?

    uv run python scripts/site_regress.py                    # all cases, every rung (stealth after a block)
    uv run python scripts/site_regress.py --max browser      # stop below stealth (faster, walled sites fail)
    uv run python scripts/site_regress.py mobile.bg cars.bg  # only these sites
    uv run python scripts/site_regress.py --pages 3 --out /tmp/regress.json
    uv run python scripts/site_regress.py --dump /tmp/regress-pages   # last page of every case that isn't ok
    uv run python scripts/site_regress.py --set holdout      # only sites the code was never tuned on
    uv run python scripts/site_regress.py --set holdout --engine v2 --save /tmp/pages   # extraction v2 + Claude
        (v2 needs `uv sync --extra llm` and `ant auth login` or ANTHROPIC_API_KEY; without them it runs
        structured data + recipes only). --save keeps the last page of every case for
        scripts/extract_compare.py, which scores v1 against v2 on those pages without the network.

Each case runs the same code as a job (site search -> pages -> filters) without Postgres; learned site recipes
go to a fresh CARSTAT_HOME unless --keep-profiles. Verdicts:
  ok       done, items found, every item names the words and is in the asked range
  partial  done, but some entries are not clean: no name (a price or label as title), the words or range
           missed, a data link or none (wrong data is a bug; judged apart from the code under test)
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
import re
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

# Sites never looked at while the code was written or fixed: the honest score. Do not tune code against these;
# when one fails, fix the general step it shows and move the site to CASES, then add a new unseen site here.
HOLDOUT: list[tuple[str, str]] = [
    ("autobazar.eu", "Skoda Octavia"),
    ("sauto.cz", "Skoda Octavia from 2018 to 2022"),
    ("subito.it", "Fiat Panda"),
    ("coches.net", "Seat Leon from 2019 to 2023"),
    ("marktplaats.nl", "Volkswagen Golf"),
    ("bilbasen.dk", "Volkswagen Golf"),
    ("lacentrale.fr", "Peugeot 308"),
    ("cargurus.com", "Honda Civic from 2018 to 2022"),
    ("autotrader.ca", "Honda Civic"),
    ("carsales.com.au", "Toyota Corolla"),
]


RELAX_ON_FILTERED_PAGE = os.environ.get("REGRESS_STRICT") != "1"  # REGRESS_STRICT=1 undoes the let-off below


def audit(items: list[Any], f: Any, page_url: str | None = None) -> tuple[list[Any], list[str]]:
    """Clean entries only, judged apart from the code under test: a title that is a name (not a price or a
    label), that names the words asked (title or link; a word no entry's name uses, like a make the site
    abbreviates, is let off), a link of its own to a page on the site, and in the asked range.

    On a page the site itself filtered to every word (/fiat/panda/), an entry may leave out the first word
    (the make: "Panda 4x4"); it still has to name the rest ("Fiat 900" doesn't pass)."""
    from urllib.parse import unquote, urlsplit

    from carstat.discovery.query import Filters, item_matches
    from carstat.discovery.utility import names_all
    from carstat.extract.items import INTERNAL_PATH, is_title

    def name(i: dict[str, Any]) -> str:
        return f"{i.get('title') or ''} {unquote(str(i.get('url') or ''))}".lower()

    dicts = [i for i in items if isinstance(i, dict)]
    words = [w for w in f.words if any(names_all(name(i), [w]) for i in dicts)]
    ranges = Filters(**{**f.model_dump(), "words": []})
    urls = [i.get("url") for i in dicts]
    on_page = {w.lower() for w in re.findall(r"[^\W_]+", unquote(urlsplit(page_url or "").path))}
    filtered = RELAX_ON_FILTERED_PAGE and len(words) > 1 and all(w.lower() in on_page for w in words)

    def names(i: dict[str, Any]) -> bool:
        return names_all(name(i), words) or (filtered and names_all(name(i), words[1:]))

    good, bad = [], []
    for i in dicts:
        t, url = str(i.get("title") or ""), str(i.get("url") or "")
        why = (
            "no name"
            if not (t and is_title(t) and any(c.isalpha() for c in t))
            else "words"
            if not words or not names(i)
            else "no link"
            if not url or INTERNAL_PATH.search(urlsplit(url).path)
            else "shared link"
            if urls.count(url) > 1 and urls.count(url) * 3 > len(urls)
            else "range"
            if not item_matches(i, ranges)
            else ""
        )
        if why:
            bad.append(f"{why}: {t[:50]} {url[:80]}")
        else:
            good.append(i)
    return good, bad


def judge(res: Any, query: str) -> dict[str, Any]:
    from carstat.discovery.query import parse

    f = parse(query)
    data = res.data if isinstance(res.data, dict) else {}
    items = data.get("items") if isinstance(data.get("items"), list) else []
    status = res.status.value
    row: dict[str, Any] = {"status": status, "items": len(items), "pages": len(res.meta.get("pages") or []) or None}
    if status == "done" and items:
        good, bad = audit(items, f, res.meta.get("browsed_url"))
        row["matching"] = f"{len(good)}/{len(items)}"
        row["verdict"] = "ok" if not bad else "partial"
        row["sample"] = [str(i.get("title"))[:70] for i in items[:3] if isinstance(i, dict)]
        if bad:
            row["unclean"] = bad[:5]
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
    ext = data.get("extract") if isinstance(data.get("extract"), dict) else None
    if ext:
        row["extract"] = ext.get("source")
    row["last_attempts"] = [f"{a.route.label}:{a.outcome.value} {a.detail[:80]}" for a in res.attempts[-3:]]
    return row


async def run(
    cases: list[tuple[str, str]],
    max_route: str,
    pages: int,
    timeout: int,
    dump: str | None = None,
    save: str | None = None,
) -> list[dict[str, Any]]:
    from carstat.app import build_app
    from carstat.core.models import FetchRequest, Route
    from carstat.discovery import site_search
    from carstat.extract.v2.llm import USAGE

    out = []
    async with build_app(use_db=False) as app:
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
                if save and res.raw:
                    os.makedirs(save, exist_ok=True)
                    with open(os.path.join(save, f"{site}.html"), "wb") as fh:
                        fh.write(res.raw)
                    page_url = str(res.meta.get("final_url") or _url or "")
                    with open(os.path.join(save, f"{site}.json"), "w") as fh:
                        json.dump({"site": site, "query": query, "url": page_url}, fh)
            except TimeoutError:
                row = {"status": "error", "verdict": "blocked", "why": f"timed out after {timeout}s"}
            except Exception as e:  # report and go on
                row = {"status": "error", "verdict": "blocked", "why": f"{type(e).__name__}: {e}"[:300]}
            row |= {"site": site, "query": query, "seconds": round(time.monotonic() - t, 1)}
            used = USAGE.get(site.removeprefix("www."))
            if used and used.calls:
                row["llm"] = used.as_dict()
            print(json.dumps(row, ensure_ascii=False), flush=True)
            out.append(row)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sites", nargs="*", help="only these sites")
    ap.add_argument("--set", default="all", choices=["dev", "holdout", "all"], help="which cases (default all)")
    ap.add_argument("--max", default="stealth", choices=["http", "browser", "stealth"])
    ap.add_argument("--pages", type=int, default=3, help="listing pages per case (0 = all)")
    ap.add_argument("--timeout", type=int, default=420, help="seconds per case")
    ap.add_argument("--keep-profiles", action="store_true", help="use the normal CARSTAT_HOME (learned recipes kept)")
    ap.add_argument("--out", help="write all rows as JSON here")
    ap.add_argument("--dump", help="save the last page seen for every case that isn't ok in this folder")
    ap.add_argument("--engine", choices=["v1", "v2"], help="extraction engine (default: CARSTAT_EXTRACT_ENGINE)")
    ap.add_argument("--ai", choices=["off", "onboard", "always"], help="AI mode (default: CARSTAT_AI_MODE, onboard)")
    ap.add_argument("--save", help="save the last page + its url and query of every case (for extract_compare)")
    a = ap.parse_args()
    if a.engine:
        os.environ["CARSTAT_EXTRACT_ENGINE"] = a.engine
    if a.ai:
        os.environ["CARSTAT_AI_MODE"] = a.ai
    if not a.keep_profiles:
        os.environ["CARSTAT_HOME"] = tempfile.mkdtemp(prefix="carstat-regress-")
    pool = {"dev": CASES, "holdout": HOLDOUT, "all": CASES + HOLDOUT}[a.set]
    cases = [c for c in pool if not a.sites or c[0] in a.sites]
    from carstat.config import get_settings
    from carstat.extract.v2 import llm as llm_mod

    v2 = get_settings().extract_engine == "v2"
    import subprocess

    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    st = get_settings()
    where = st.llm_base_url or os.environ.get("ANTHROPIC_BASE_URL") or "Anthropic"
    print(
        f"code {head or '?'}, engine {st.extract_engine}, AI mode {st.ai_mode}, model {st.llm_model} via {where}",
        flush=True,
    )
    if v2 and llm_mod.get_llm() is None:
        print(f"!! MODEL OFF: {llm_mod.off_reason() or 'CARSTAT_EXTRACT_LLM is false'}", flush=True)
    rows = asyncio.run(run(cases, a.max, a.pages, a.timeout, a.dump, a.save))
    print(
        "\n| site | query | verdict | items (matching) | pages | LLM calls / tokens in+out / $ | why |"
        "\n|---|---|---|---|---|---|---|"
    )
    for r in rows:
        u = r.get("llm") or {}
        cost = f"{u['calls']} / {u['input_tokens']}+{u['output_tokens']} / {u['usd']:.4f}" if u else "-"
        if u.get("models"):
            cost += f" ({', '.join(u['models'])})"
        print(
            f"| {r['site']} | {r['query']} | {r['verdict']} | {r.get('items', 0)} ({r.get('matching', '-')}) "
            f"| {r.get('pages') or '-'} | {cost} | {str(r.get('why', '')).replace('|', '/')[:160]} |"
        )
    spent = [r["llm"] for r in rows if r.get("llm")]
    if spent:
        total = sum(x["usd"] for x in spent)
        print(f"LLM: {sum(x['calls'] for x in spent)} calls, ${total:.4f} total, ${total / len(rows):.4f} per site")
    if v2 and llm_mod.off_reason():
        print(f"!! MODEL OFF for this run: {llm_mod.off_reason()}")
    unseen = {site for site, _ in HOLDOUT}
    for label, part in (
        ("dev", [r for r in rows if r["site"] not in unseen]),
        ("holdout", [r for r in rows if r["site"] in unseen]),
    ):
        if part:
            ok = sum(r["verdict"] == "ok" for r in part)
            print(f"{label}: {ok}/{len(part)} ok")
    if a.out:
        with open(a.out, "w") as fh:
            json.dump(rows, fh, indent=2, ensure_ascii=False)
    sys.exit(0 if all(r["verdict"] != "partial" for r in rows) else 1)


if __name__ == "__main__":
    main()
