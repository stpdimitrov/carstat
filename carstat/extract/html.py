"""Generic, domain-agnostic extraction from a Scrapling page.

Phase 1 returns: page basics, JSON-LD objects (most sites publish Product/Offer/Event/... data there),
and any user-named CSS selectors. Selectors use Scrapling's adaptive mode, so when a site's layout
changes the saved element fingerprint is used to relocate them.
Domain schemas/normalization come in Phase 2.
"""

from __future__ import annotations

import json
from typing import Any


def _first_text(page: Any, css: str) -> str | None:
    el = page.css(css).first
    if el is None:
        return None
    text = el.get_all_text(strip=True) if hasattr(el, "get_all_text") else str(el)
    return str(text) or None


def _attr(page: Any, css: str, attr: str) -> str | None:
    el = page.css(css).first
    return str(el.attrib.get(attr)) if el is not None and el.attrib.get(attr) else None


def json_ld(page: Any) -> list[Any]:
    out: list[Any] = []
    for node in page.css('script[type="application/ld+json"]'):
        raw = node.text or node.get_all_text()
        try:
            doc = json.loads(str(raw))
        except (ValueError, TypeError):
            continue
        if isinstance(doc, dict) and "@graph" in doc and isinstance(doc["@graph"], list):
            out.extend(doc["@graph"])
        elif isinstance(doc, list):
            out.extend(doc)
        else:
            out.append(doc)
    return out


def select(page: Any, selectors: dict[str, str]) -> tuple[dict[str, list[str]], int]:
    """Run named selectors (adaptive). Returns values per name and total hits."""
    values: dict[str, list[str]] = {}
    hits = 0
    for name, css in selectors.items():
        try:
            found = page.css(css, identifier=name, adaptive=True, auto_save=True)
        except Exception:  # adaptive storage not configured -> plain css
            found = page.css(css)
        vals = []
        for el in found:
            v = el if isinstance(el, str) else (el.get_all_text(strip=True) if hasattr(el, "get_all_text") else el)
            vals.append(str(v).strip())
        values[name] = vals
        hits += len(vals)
    return values, hits


def extract_page(
    page: Any, selectors: dict[str, str] | None = None, find_items: bool = True
) -> tuple[dict[str, Any], int | None]:
    data: dict[str, Any] = {
        "title": _first_text(page, "title"),
        "description": _attr(page, 'meta[name="description"]', "content")
        or _attr(page, 'meta[property="og:description"]', "content"),
        "canonical": _attr(page, 'link[rel="canonical"]', "href"),
        "h1": _first_text(page, "h1"),
        "json_ld": json_ld(page),
        "links": len(page.css("a[href]")),
    }
    hits: int | None = None
    if selectors:
        data["fields"], hits = select(page, selectors)
    elif find_items:  # no selectors: find the repeated cards/rows of a listing page on our own (engine v1)
        from carstat.extract.items import extract_items

        body = getattr(page, "body", None) or b""
        items = extract_items(body, str(getattr(page, "url", "") or "")) if body else []
        if items:
            data["items"] = items
    return data, hits
