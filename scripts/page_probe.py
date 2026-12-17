"""Why did Carstat read a page the way it did? Fetch one URL and print what each step sees.

    uv run python scripts/page_probe.py URL [--route http|browser] [--query "acme 540 from 2020 to 2024"]
    uv run python scripts/page_probe.py URL --save /tmp/page.html     # keep the raw body too

Prints: status, final URL, charset, items extracted (count + first 3), the 6 best sibling groups the item
finder considered, the next page and page count found, and the forms on the page with how the query would fill
them. Never solves captchas (http and browser rungs only).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from statistics import median
from typing import Any


def groups(raw: bytes, base: str) -> list[dict[str, Any]]:
    from lxml import html as lxml_html

    from carstat.extract.items import _links, _text, decode_html

    doc = lxml_html.fromstring(decode_html(raw))
    for bad in doc.xpath("//script|//style|//noscript|//template|//svg"):
        bad.drop_tree()
    out = []
    for parent in doc.iter():
        if not isinstance(parent.tag, str):
            continue
        kids = [k for k in parent if isinstance(k.tag, str)]
        if len(kids) < 3:
            continue
        g: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for k in kids:
            for c in set((k.get("class") or "").split()) or {""}:
                g[(k.tag, c)].append(k)
        for (tag, c), m in g.items():
            if len(m) < 3:
                continue
            lens = [len(_text(x)) for x in m]
            out.append(
                {
                    "parent": f"{parent.tag}.{(parent.get('class') or '')[:40]}#{parent.get('id') or ''}",
                    "child": f"{tag}.{c}",
                    "n": len(m),
                    "with_links": sum(1 for x in m if _links(x)),
                    "median_text": median(lens),
                    "ancestors": "/".join(a.tag for a in list(parent.iterancestors())[:6]),
                    "sample": _text(m[0])[:120],
                }
            )
    out.sort(key=lambda r: -(r["n"] * min(r["median_text"], 400)))
    return out[:6]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--route", default="http", choices=["http", "browser"])
    ap.add_argument("--query", default="")
    ap.add_argument("--save")
    ap.add_argument("--html", action="store_true", help="also print the first entry's and the pager's HTML")
    a = ap.parse_args()

    from carstat.app import build_app
    from carstat.core.models import FetchRequest, Route
    from carstat.discovery.forms import best_fill, read_forms
    from carstat.discovery.pagination import detect_total_pages, find_next_page
    from carstat.discovery.query import parse

    async with build_app(use_db=False) as app:
        r = Route[a.route.upper()]
        res = await app.router.fetch(FetchRequest(url=a.url, start_route=r, max_route=r, max_pages=1))
    raw = res.raw or b""
    if a.save:
        with open(a.save, "wb") as fh:
            fh.write(raw)
    final = str(res.meta.get("final_url") or a.url)
    items = (res.data or {}).get("items") if isinstance(res.data, dict) else None
    out: dict[str, Any] = {
        "status": res.status.value,
        "route": res.route.label if res.route else None,
        "final_url": final,
        "bytes": len(raw),
        "attempts": [f"{x.route.label}:{x.outcome.value} {x.detail[:100]}" for x in res.attempts],
        "items": len(items or []),
        "first_items": (items or [])[:3],
        "next_page": find_next_page(raw, final) if raw else None,
        "total_pages": detect_total_pages(raw, final, len(items or []) or None) if raw else None,
        "groups": groups(raw, final) if raw else [],
    }
    if raw and a.html:
        from lxml import etree
        from lxml import html as lxml_html

        from carstat.extract.items import _best_group, decode_html

        doc = lxml_html.fromstring(decode_html(raw))
        for bad in doc.xpath("//script|//style|//noscript|//template|//svg"):
            bad.drop_tree()
        group = _best_group(doc)
        out["item_html"] = etree.tostring(group[0], encoding="unicode")[:6000] if group else None
        pagers = doc.xpath(
            "//*[contains(translate(@class,'PAGINATON','paginaton'),'pagina') or @role='navigation' "
            "or contains(@aria-label,'agination')]"
        )
        out["pager_html"] = [etree.tostring(p, encoding="unicode")[:2500] for p in pagers[:2]]
        out["item_urls"] = [i.get("url") for i in (items or []) if isinstance(i, dict)]
    if raw:
        forms = read_forms(raw, final)
        out["forms"] = [
            {"index": f.index, "method": f.method, "action": f.action, "encoding": f.encoding,
             "fields": [(x.name, x.kind, len(x.options), x.hint[:40]) for x in f.fields][:25]}
            for f in forms
        ]  # fmt: skip
        if a.query:
            filled = best_fill(forms, parse(a.query))
            out["fill"] = (
                {"index": filled.form.index, "params": filled.params, "placed": filled.placed, "left": filled.left}
                if filled
                else None
            )
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    asyncio.run(main())
