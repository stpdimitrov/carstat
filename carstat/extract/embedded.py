"""Entries a page carries as data for its script (Next.js __NEXT_DATA__ and other JSON scripts).

Script-built listing pages often render a few entries in HTML and keep all of them in a JSON blob the page
hydrates from. The blob is the better source then: every entry, with its fields named.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

_JSON_SCRIPT = re.compile(
    r"<script\b[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>", re.I | re.S
)  # includes id="__NEXT_DATA__"
_TITLE_KEYS = ("title", "heading", "name", "headline", "subject", "label", "description")
_URL_KEYS = ("url", "href", "link", "seo_url", "seourl", "permalink", "canonical_url", "detail_url", "path", "slug")
_ID_KEYS = ("id", "adid", "advertid", "listingid", "uuid", "itemid")
MIN_ENTRIES = 3
MIN_FIELDS = 5  # an entry of a listing carries many fields (title, price, place, date, ...); a menu entry 2-3
_MAX_DEPTH = 12


def _flat(d: dict[str, Any]) -> dict[str, Any]:
    """One entry's fields, one level deep: {"attributes": {"attribute": [{"name": "PRICE", "values": ["9"]}]}}
    and {"price": {"amount": 9}} become PRICE / price.amount."""
    out: dict[str, Any] = {}

    def put(k: str, v: Any) -> None:
        if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip():
            out.setdefault(k, v)

    def walk(o: Any, prefix: str, depth: int) -> None:
        if depth > 3:
            return
        if isinstance(o, dict):
            name, values = o.get("name"), o.get("values", o.get("value"))
            if isinstance(name, str) and values is not None:  # a name/value(s) pair
                vals = values if isinstance(values, list) else [values]
                if vals:
                    put(name, vals[0] if len(vals) == 1 else ", ".join(map(str, vals)))
                return
            for k, v in o.items():
                key = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, (dict, list)):
                    walk(v, key, depth + 1)
                else:
                    put(key, v)
        elif isinstance(o, list):
            for x in o[:50]:
                walk(x, prefix, depth + 1)

    walk(d, "", 0)
    return out


def _pick(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    low = {k.lower().rsplit(".", 1)[-1]: v for k, v in row.items()}
    for k in keys:
        if k in low:
            return low[k]
    return None


def _entry_lists(o: Any, depth: int = 0) -> list[list[dict[str, Any]]]:
    if depth > _MAX_DEPTH:
        return []
    found: list[list[dict[str, Any]]] = []
    if isinstance(o, list):
        dicts = [x for x in o if isinstance(x, dict)]
        if len(dicts) >= MIN_ENTRIES and len(dicts) * 2 >= len(o):
            found.append(dicts)
        for x in o[:200]:
            found += _entry_lists(x, depth + 1)
    elif isinstance(o, dict):
        for v in o.values():
            found += _entry_lists(v, depth + 1)
    return found


def _resolve(path: str, base_url: str, page_html: str) -> str:
    """A relative address as the page itself writes it: "cars/d/x-1" -> the page's own "/shop/cars/d/x-1"
    when a link on the page ends that way."""
    if path.startswith(("http://", "https://", "/")):
        return urljoin(base_url, path)
    head = "/".join(path.split("/")[:2])
    m = re.search(r"[\"'](/[^\"'\s<>]*?/)" + re.escape(head) + r"/", page_html)
    prefix: str = m.group(1) if m else "/"
    return urljoin(base_url, prefix + path)


def rows_to_items(entries: list[dict[str, Any]], base_url: str, page_html: str = "") -> list[dict[str, Any]]:
    """Entries of a JSON answer as items (title, url, id, price, a short text of the other fields).
    An entry with few fields or no title is left out: menus and facets are not entries."""
    items: list[dict[str, Any]] = []
    for e in entries[:200]:
        row = _flat(e)
        if len(row) < MIN_FIELDS:
            continue
        title = _pick(row, _TITLE_KEYS)
        if not isinstance(title, str) or len(title) < 3:
            continue
        link = _pick(row, _URL_KEYS)
        item: dict[str, Any] = {"title": title[:300]}
        if isinstance(link, str) and len(link) > 1:
            url = _resolve(link, base_url, page_html)
            if urlsplit(url).scheme in ("http", "https"):
                item["url"] = url
        ident = _pick(row, _ID_KEYS)
        if ident is not None:
            item["id"] = str(ident)
        price = next((v for k, v in row.items() if "price" in k.lower()), None)
        if price is not None:
            item["price"] = str(price)
        rest = [
            f"{k.rsplit('.', 1)[-1]}: {v}"
            for k, v in row.items()
            if isinstance(v, str) and 0 < len(v) <= 80 and v != title and not v.startswith(("http", "/"))
        ]
        if rest:
            item["text"] = " | ".join(rest[:25])
        items.append(item)
    return items


def json_items(data: Any, base_url: str, page_html: str = "") -> list[dict[str, Any]]:
    """The largest list of entries anywhere in a JSON value, as items ([] if none)."""
    best: list[dict[str, Any]] = []
    for entries in _entry_lists(data):
        items = rows_to_items(entries, base_url, page_html)
        if len(items) >= MIN_ENTRIES and len(items) > len(best):
            best = items
    return best


def embedded_items(page_html: str, base_url: str) -> list[dict[str, Any]]:
    """The largest list of entries in the page's JSON scripts that have a title, as items ([] if none)."""
    best: list[dict[str, Any]] = []
    for block in _JSON_SCRIPT.findall(page_html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        items = json_items(data, base_url, page_html)
        if len(items) > len(best):
            best = items
    return best
